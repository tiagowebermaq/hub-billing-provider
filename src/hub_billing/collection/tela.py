"""Tela do portal dentro do painel: o navegador do login roda no servidor e a pessoa o usa pelo painel.

O hub tira fotos (JPEG) da página aberta e repassa cliques, rolagem e teclas digitadas no painel. Assim ninguém
precisa instalar nada na máquina local. O que é digitado passa pelo hub só a caminho do portal: não é guardado nem
vai para os logs.

O Playwright (modo síncrono) só pode ser usado pela thread que abriu o navegador, então as requisições do painel só
deixam ações numa fila e guardam a última foto; quem mexe na página é `pump`, chamado pelo laço do login.
"""
from __future__ import annotations

import queue
import threading
import time
from dataclasses import dataclass
from typing import Any

LARGURA, ALTURA = 1280, 800
TECLAS = {"Enter", "Backspace", "Tab", "Shift+Tab", "Escape", "Delete", "ArrowUp", "ArrowDown", "ArrowLeft",
          "ArrowRight", "Home", "End", "PageUp", "PageDown", "Space"}
INTERVALO_FOTO_S = 0.25
VISTA_ATIVA_S = 5.0  # sem ninguém olhando, o hub para de tirar fotos
MAX_TEXTO = 500


class AcaoInvalida(ValueError):
    pass


@dataclass(frozen=True)
class Acao:
    tipo: str  # clique | texto | tecla | rolar | voltar
    x: float = 0
    y: float = 0
    texto: str = ""
    dy: float = 0

    @classmethod
    def de(cls, dados: dict[str, Any]) -> Acao:
        tipo = str(dados.get("tipo", ""))
        if tipo == "clique":
            x, y = float(dados.get("x", -1)), float(dados.get("y", -1))
            if not (0 <= x <= LARGURA and 0 <= y <= ALTURA):
                raise AcaoInvalida("clique fora da tela")
            return cls(tipo, x=x, y=y)
        if tipo == "texto":
            texto = str(dados.get("texto", ""))
            if not texto or len(texto) > MAX_TEXTO:
                raise AcaoInvalida("texto vazio ou longo demais")
            return cls(tipo, texto=texto)
        if tipo == "tecla":
            tecla = str(dados.get("texto", ""))
            if tecla not in TECLAS:
                raise AcaoInvalida(f"tecla não permitida: {tecla}")
            return cls(tipo, texto=tecla)
        if tipo == "rolar":
            return cls(tipo, dy=max(-3000.0, min(3000.0, float(dados.get("dy", 0)))))
        if tipo == "voltar":
            return cls(tipo)
        raise AcaoInvalida(f"ação desconhecida: {tipo}")


class TelaRemota:
    def __init__(self, relogio: Any = time.monotonic) -> None:
        self._relogio = relogio
        self._acoes: queue.Queue[Acao] = queue.Queue(maxsize=200)
        self._lock = threading.Lock()
        self._foto: bytes | None = None
        self._foto_em = -1e9
        self._vista_em = relogio()  # começa "vista": o painel abre a tela logo depois do Conectar
        self.encerrada = False

    # --- lado do painel (threads da API) ---
    def enviar(self, dados: dict[str, Any]) -> None:
        if self.encerrada:
            raise AcaoInvalida("o login já terminou")
        try:
            self._acoes.put_nowait(Acao.de(dados))
        except queue.Full as exc:
            raise AcaoInvalida("muitas ações seguidas; espere a tela atualizar") from exc

    def foto(self) -> bytes | None:
        with self._lock:
            self._vista_em = self._relogio()
            return self._foto

    # --- lado do navegador (thread do login) ---
    def pump(self, page: Any) -> None:
        """Aplica as ações pendentes na página e, se alguém está olhando, atualiza a foto."""
        mexeu = False
        while True:
            try:
                acao = self._acoes.get_nowait()
            except queue.Empty:
                break
            try:
                _aplicar(page, acao)
            except Exception:  # página navegando no meio da ação: a próxima foto mostra onde ficou
                pass
            mexeu = True
        agora = self._relogio()
        with self._lock:
            olhando = agora - self._vista_em < VISTA_ATIVA_S
            vencida = agora - self._foto_em >= INTERVALO_FOTO_S
        if olhando and (mexeu or vencida):
            try:
                foto = page.screenshot(type="jpeg", quality=60)
            except Exception:  # página trocando: fica a foto anterior
                return
            with self._lock:
                self._foto, self._foto_em = foto, agora

    def encerrar(self) -> None:
        self.encerrada = True


def _aplicar(page: Any, acao: Acao) -> None:
    if acao.tipo == "clique":
        page.mouse.click(acao.x, acao.y)
    elif acao.tipo == "texto":
        page.keyboard.type(acao.texto)
    elif acao.tipo == "tecla":
        page.keyboard.press(acao.texto)
    elif acao.tipo == "rolar":
        page.mouse.wheel(0, acao.dy)
    elif acao.tipo == "voltar":
        page.go_back()
