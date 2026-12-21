"""Integração aio-pika: declara topologia, publica e consome com ack manual, retry e DLQ."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

import aio_pika
from aio_pika.abc import AbstractChannel, AbstractIncomingMessage, AbstractRobustConnection
from aio_pika.exceptions import AMQPError

from hub_billing.core import correlation
from hub_billing.messaging import topology
from hub_billing.messaging.envelope import Envelope

log = logging.getLogger(__name__)
Handler = Callable[[Envelope], Awaitable[None]]
Connect = Callable[[str], Awaitable[AbstractRobustConnection]]

CONNECT_WAIT_SECONDS = 300.0  # quanto tempo esperar o RabbitMQ subir (Docker recém-aberto demora)
CONNECT_RETRY_BASE = 2.0
CONNECT_RETRY_MAX = 30.0


class QueueUnavailable(ConnectionError):
    """O RabbitMQ não respondeu: a API devolve 503 com uma mensagem clara, em vez de Erro 500."""


async def connect(url: str, wait_seconds: float = CONNECT_WAIT_SECONDS, connector: Connect | None = None,
                  sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> AbstractRobustConnection:
    """Conecta no RabbitMQ, tentando de novo (2 s, 4 s, 8 s... até 30 s) enquanto ele sobe, por até `wait_seconds`.

    Sem isso, um worker aberto junto com o Docker morre com "conexão recusada" e não volta mais.
    """
    open_connection = connector or aio_pika.connect_robust
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait_seconds
    attempt = 0
    while True:
        attempt += 1
        try:
            return await open_connection(url)
        except (OSError, AMQPError) as exc:
            delay = min(CONNECT_RETRY_MAX, CONNECT_RETRY_BASE * 2 ** (attempt - 1))
            if loop.time() + delay > deadline:
                raise QueueUnavailable(f"RabbitMQ não respondeu depois de {attempt} tentativas: {exc}") from exc
            log.warning("RabbitMQ ainda não respondeu (%s); nova tentativa em %.0f s", exc, delay)
            await sleep(delay)


async def declare(channel: AbstractChannel) -> None:
    for name, kind in topology.EXCHANGES.items():
        await channel.declare_exchange(name, aio_pika.ExchangeType(kind), durable=True)
    for spec in [*topology.MAIN_QUEUES, *topology.retry_queues(), *topology.dlq_queues()]:
        queue = await channel.declare_queue(spec.name, durable=True, arguments=dict(spec.arguments))  # type: ignore[arg-type]
        await queue.bind(spec.exchange, routing_key=spec.routing_key)


async def publish(channel: AbstractChannel, exchange: str, routing_key: str, env: Envelope) -> None:
    ex = await channel.get_exchange(exchange) if exchange else channel.default_exchange
    await ex.publish(
        aio_pika.Message(
            body=env.model_dump_json().encode(),
            content_type="application/json",
            delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
            message_id=env.message_id,
            correlation_id=env.correlation_id,
            type=env.type,
        ),
        routing_key=routing_key,
    )


async def consume(channel: AbstractChannel, queue_name: str, handler: Handler, prefetch: int = 10) -> None:
    await channel.set_qos(prefetch_count=prefetch)
    queue = await channel.get_queue(queue_name)

    async def on_message(msg: AbstractIncomingMessage) -> None:
        env = Envelope.model_validate_json(msg.body)
        token = correlation.set(env.correlation_id)
        try:
            await handler(env)
            await msg.ack()
        except Exception:
            log.exception("falha ao processar %s (tentativa %s)", env.type, env.attempt)
            target = topology.retry_target(queue_name, env.attempt)
            if target is None:
                await msg.reject(requeue=False)  # dead-letter -> DLQ
            else:
                await publish(channel, topology.EX_RETRY, target, env.next_attempt())
                await msg.ack()
        finally:
            correlation.reset(token)

    await queue.consume(on_message)


class RabbitPublisher:
    """Publisher da API: conecta no RabbitMQ na primeira mensagem e reaproveita a conexão (reconecta sozinha)."""

    def __init__(self, url: str, wait_seconds: float = 10.0) -> None:
        self.url = url
        self.wait_seconds = wait_seconds  # a API não segura o clique por minutos: tenta por alguns segundos
        self._channel: AbstractChannel | None = None
        self._lock = asyncio.Lock()

    async def _ready(self) -> AbstractChannel:
        async with self._lock:
            if self._channel is None or self._channel.is_closed:
                connection = await connect(self.url, self.wait_seconds)
                channel = await connection.channel()
                await declare(channel)
                self._channel = channel
            return self._channel

    async def __call__(self, exchange: str, routing_key: str, env: Envelope) -> None:
        await publish(await self._ready(), exchange, routing_key, env)
