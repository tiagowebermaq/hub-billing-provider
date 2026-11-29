"""Login dos portais dentro do painel (hub no servidor)."""
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient

from hub_billing.api.app import create_app
from hub_billing.collection.portal_login import PortalLogins
from hub_billing.collection.tela import AcaoInvalida, TelaRemota
from hub_billing.core.config import Settings
from tests.conftest import login


class PaginaFalsa:
    def __init__(self) -> None:
        self.feito: list[tuple[Any, ...]] = []
        self.mouse = self
        self.keyboard = self
        self.fotos = 0

    def click(self, x: float, y: float) -> None: self.feito.append(("clique", x, y))
    def wheel(self, dx: float, dy: float) -> None: self.feito.append(("rolar", dy))
    def type(self, texto: str) -> None: self.feito.append(("texto", texto))
    def press(self, tecla: str) -> None: self.feito.append(("tecla", tecla))
    def go_back(self) -> None: self.feito.append(("voltar",))

    def screenshot(self, **_: Any) -> bytes:
        self.fotos += 1
        return b"\xff\xd8jpeg%d" % self.fotos


def test_tela_repassa_acoes_na_thread_do_navegador_e_tira_foto() -> None:
    agora = [100.0]
    tela, pagina = TelaRemota(lambda: agora[0]), PaginaFalsa()
    assert tela.foto() is None
    for acao in ({"tipo": "clique", "x": 10, "y": 20}, {"tipo": "texto", "texto": "usuario@x"},
                 {"tipo": "tecla", "texto": "Enter"}, {"tipo": "rolar", "dy": 99999}, {"tipo": "voltar"}):
        tela.enviar(acao)
    assert pagina.feito == []  # nada roda na thread da API
    tela.pump(pagina)
    assert pagina.feito == [("clique", 10, 20), ("texto", "usuario@x"), ("tecla", "Enter"), ("rolar", 3000), ("voltar",)]
    assert tela.foto() == b"\xff\xd8jpeg1"
    tela.pump(pagina)
    assert pagina.fotos == 1  # foto recente: não tira outra
    agora[0] += 1
    tela.pump(pagina)
    assert pagina.fotos == 2
    agora[0] += 60  # ninguém olhando: para de tirar fotos
    tela.pump(pagina)
    assert pagina.fotos == 2


@pytest.mark.parametrize("acao", [{"tipo": "clique", "x": 5000, "y": 1}, {"tipo": "tecla", "texto": "Control+W"},
                                  {"tipo": "texto", "texto": ""}, {"tipo": "abrir", "texto": "file:///"}])
def test_tela_recusa_acao_invalida(acao: dict[str, Any]) -> None:
    with pytest.raises(AcaoInvalida):
        TelaRemota().enviar(acao)


def test_tela_encerrada_recusa_acoes() -> None:
    tela = TelaRemota()
    tela.encerrar()
    with pytest.raises(AcaoInvalida):
        tela.enviar({"tipo": "voltar"})


def esperar(logins: PortalLogins, job_id: str) -> str:
    for _ in range(300):
        job = logins.get(job_id)
        assert job is not None
        if job.status != "aguardando":
            return job.status
        time.sleep(0.01)
    raise AssertionError("login não terminou")


def test_api_mostra_o_portal_dentro_do_painel(settings: Settings) -> None:
    pagina = PaginaFalsa()

    def capture(provider: str, timeout: int, tela: TelaRemota) -> dict[str, Any]:
        while ("tecla", "Enter") not in pagina.feito:
            tela.pump(pagina)
            time.sleep(0.01)
        return {"access_token": "at"}

    settings.portal_login = "painel"
    client = TestClient(create_app(settings, portal_capture=capture))
    admin = login(client, "admin@hub.local", "admin-pass")
    job = client.post("/api/v1/providers/cpfl/connect", json={"distributor": "rge"}, headers=admin).json()
    assert job["painel"] is True and job["status"] == "aguardando"
    base = f"/api/v1/providers/connect/{job['id']}"
    for _ in range(100):
        foto = client.get(f"{base}/tela", headers=admin)
        if foto.status_code == 200:
            break
        time.sleep(0.01)
    assert foto.headers["content-type"] == "image/jpeg" and foto.content.startswith(b"\xff\xd8")
    assert client.post(f"{base}/acao", json={"tipo": "tecla", "texto": "F12"}, headers=admin).status_code == 422
    assert client.post(f"{base}/acao", json={"tipo": "texto", "texto": "senha"}, headers=admin).status_code == 204
    assert client.post(f"{base}/acao", json={"tipo": "tecla", "texto": "Enter"}, headers=admin).status_code == 204
    assert esperar(client.app.state.portal_logins, job["id"]) == "conectado"  # type: ignore[attr-defined]
    assert ("texto", "senha") in pagina.feito
    assert client.post(f"{base}/acao", json={"tipo": "voltar"}, headers=admin).status_code == 422  # já terminou
    assert client.get("/api/v1/providers/connect/xyz/tela", headers=admin).status_code == 404
    assert client.get(f"{base}/tela").status_code == 401


def test_no_pc_o_login_continua_numa_janela(settings: Settings) -> None:
    client = TestClient(create_app(settings, portal_capture=lambda provider, timeout: {"access_token": "at"}))
    admin = login(client, "admin@hub.local", "admin-pass")
    job = client.post("/api/v1/providers/cpfl/connect", json={"distributor": "rge"}, headers=admin).json()
    assert job["painel"] is False
    assert client.get(f"/api/v1/providers/connect/{job['id']}/tela", headers=admin).status_code == 404


def test_servidor_usa_o_login_no_painel() -> None:
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    compose = root / "deploy" / "docker-compose.servidor.yml"
    if compose.exists():
        text = compose.read_text(encoding="utf-8")
        assert "HUB_PORTAL_LOGIN: painel" in text and "target: servidor" in text and "xvfb-run" in text
    dockerfile = root / "docker" / "Dockerfile"
    if dockerfile.exists():
        assert "AS servidor" in dockerfile.read_text(encoding="utf-8")
