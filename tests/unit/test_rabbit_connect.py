import pytest
from aio_pika.exceptions import AMQPConnectionError
from fastapi.testclient import TestClient

from hub_billing.api.app import create_app
from hub_billing.core.config import Settings
from hub_billing.messaging import rabbit
from hub_billing.messaging.envelope import Envelope
from tests.conftest import login


class Recusa:
    """Simula o RabbitMQ subindo: recusa as primeiras `n` conexões."""

    def __init__(self, n: int) -> None:
        self.n = n
        self.calls = 0

    async def __call__(self, url: str) -> object:
        self.calls += 1
        if self.calls <= self.n:
            raise AMQPConnectionError(22, "O computador remoto recusou a conexão de rede")
        return "conexao"


async def test_worker_espera_o_rabbitmq_subir_em_vez_de_morrer() -> None:
    waits: list[float] = []

    async def sleep(s: float) -> None:
        waits.append(s)

    connector = Recusa(3)
    assert await rabbit.connect("amqp://x", 300, connector, sleep) == "conexao"  # type: ignore[arg-type]
    assert connector.calls == 4 and waits == [2, 4, 8]


async def test_desiste_depois_do_prazo_com_erro_claro() -> None:
    async def sleep(s: float) -> None:
        return None

    with pytest.raises(rabbit.QueueUnavailable, match="não respondeu"):
        await rabbit.connect("amqp://x", 0, Recusa(99), sleep)  # type: ignore[arg-type]


def test_api_devolve_503_explicando_quando_a_fila_esta_fora(settings: Settings) -> None:
    async def fora(exchange: str, key: str, env: Envelope) -> None:
        raise rabbit.QueueUnavailable("RabbitMQ não respondeu")

    client = TestClient(create_app(settings, publisher=fora))
    headers = login(client, "admin@hub.local", "admin-pass")
    resp = client.post("/api/v1/collections", json={"provider": "cpfl"}, headers=headers)
    assert resp.status_code == 503 and "Docker Desktop" in resp.json()["detail"]
