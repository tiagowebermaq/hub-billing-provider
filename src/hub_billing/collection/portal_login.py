"""Login assistido nos portais das concessionárias.

Abre o portal num navegador na máquina onde o hub roda; o usuário entra com usuário, senha e código de verificação,
e aqui capturamos só a sessão (token ou cookies). Usado pelo botão "Conectar" do painel e pelo tools/login_portal.py.

Dois modos (HUB_PORTAL_LOGIN): "janela" abre uma janela do navegador no PC do hub e a senha nunca passa pelo hub;
"painel" (servidor) roda o navegador no servidor e mostra a tela dentro do painel (ver tela.py), e o que a pessoa
digita passa pelo hub só a caminho do portal, sem ser guardado.
"""
from __future__ import annotations

import json
import threading
import time
import unicodedata
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from hub_billing.collection.tela import ALTURA, LARGURA, TelaRemota

PORTALS = {
    "cpfl": "https://servicosonline.cpfl.com.br/agencia-webapp/",
    "aegea": "https://cliente.corsan.com.br/entrar",
}
CPFL_COOKIE_DOMAIN = "cpfl.com.br"
LOGIN_TIMEOUT_S = 600
DIAG_DIR = Path("logs")
# Site novo da CPFL (cpfl.com.br/agencia-virtual): Drupal com a sessão no servidor, guardada em cookies.
AGENCIA_VIRTUAL = "/agencia-virtual/"
AEGEA_API_HOST = "aegea.com.br"
SNAPSHOT_DIR = DIAG_DIR / "cpfl-paginas"
SNAPSHOT_JS = """() => {
  const chaves = ["conta completa", "unidades consumidoras", "outra instalação"];
  const vistos = new Set();
  return [...document.querySelectorAll("a[href]")].map(a => [a.textContent.trim().replace(/\\s+/g, " "), a.href])
    .filter(([t, h]) => h.startsWith(location.origin + "/agencia") && chaves.some(c => t.toLowerCase().includes(c))
      && !vistos.has(h) && vistos.add(h));
}"""
# "2ª via da conta" do site novo leva ao app antigo (servicosonline) já logado, que devolve o token com todas as UCs.
# Todas as chaves do sessionStorage e do localStorage, para achar a sessão mesmo se o portal mudar o nome da chave.
STORAGE_JS = """() => [["session", sessionStorage], ["local", localStorage]].flatMap(
  ([onde, s]) => Object.keys(s).map(k => [onde, k, s.getItem(k)]))"""
# Faixa no topo da janela do portal, para não confundir com o Chrome do dia a dia.
FAIXA_JS = """
(() => {
  const pintar = () => {
    if (!document.body || document.getElementById("hub-faixa")) return;
    const d = document.createElement("div");
    d.id = "hub-faixa";
    d.textContent = "Janela do Hub Billing: entre no portal normalmente. Quando o login terminar, esta janela fecha sozinha.";
    d.style.cssText = "position:fixed;top:0;left:0;right:0;z-index:2147483647;background:#4f8579;color:#fff;" +
      "font:600 14px system-ui,sans-serif;padding:8px 14px;text-align:center;pointer-events:none";
    document.body.appendChild(d);
  };
  document.addEventListener("DOMContentLoaded", pintar);
  setInterval(pintar, 1500);
})();
"""


class LoginTimeout(RuntimeError):
    pass


@dataclass
class Seen:
    """O que a janela do portal trafegou: respostas com token e um resumo das chamadas (sem valores) para diagnóstico."""

    tokens: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    calls: list[str] = field(default_factory=list)
    apim_key: str | None = None
    api_base: str | None = None
    key_wait: int = 0

    def waited_key(self, rounds: int = 15) -> bool:
        """Dá ~30 s para o portal chamar a API depois do login; se não chamar, segue com a chave do .env."""
        self.key_wait += 1
        return self.key_wait > rounds

    def request(self, url: str, headers: dict[str, str]) -> None:
        """Corsan: a chave pública do APIM e o endereço da API vão em toda chamada do portal; o hub usa as mesmas."""
        parts = urlsplit(url)
        key = {k.lower(): v for k, v in headers.items()}.get("ocp-apim-subscription-key")
        if not key or not parts.netloc.endswith(AEGEA_API_HOST):
            return
        self.apim_key = key
        marker = "/agencia-virtual/app/"
        if marker in parts.path:
            head, tail = parts.path.split(marker, 1)
            self.api_base = f"{parts.scheme}://{parts.netloc}{head}{marker}{tail.split('/', 1)[0]}"

    def response(self, url: str, method: str, status: int, has_auth: bool, body: Callable[[], Any],
                 kind: str = "fetch") -> None:
        """Só chamadas de API (fetch/xhr), de qualquer endereço: o site novo pode usar uma API fora do domínio."""
        if kind not in ("fetch", "xhr"):
            return
        data = None
        if status == 200:
            try:
                data = body()
            except Exception:  # resposta sem JSON
                data = None
        parts = urlsplit(url)
        line = f"{method} {parts.netloc}{parts.path} {status}{' (com token)' if has_auth else ''}{_shape(data)}"
        if not self.calls or self.calls[-1] != line:
            self.calls.append(line)
        if isinstance(data, dict) and (data.get("access_token") or data.get("accessToken")):
            self.tokens.append((url, {**data, "access_token": data.get("access_token") or data.get("accessToken")}))


def _shape(value: Any) -> str:
    """Só os nomes dos campos de um JSON, para o diagnóstico mostrar a estrutura sem nenhum valor."""
    if isinstance(value, dict):
        return " {" + ", ".join(sorted(map(str, value))[:30]) + "}"
    if isinstance(value, list):
        return f" [{len(value)}]" + (_shape(value[0]) if value else "")
    return ""


def _storage(page: Any) -> list[tuple[str, str, Any]]:
    entries = []
    for where, key, raw in page.evaluate(STORAGE_JS) or []:
        try:
            value = json.loads(raw)
        except (TypeError, ValueError):
            value = None
        entries.append((where, key, value))
    return entries


def cpfl_capture(page: Any, context: Any, seen: Seen | None = None) -> dict[str, Any] | None:
    """Sessão da Agência Virtual CPFL, depois que a unidade consumidora foi escolhida.

    O site antigo (servicosonline) devolvia um token no /api/token, guardado em sessionStorage['userSessionStorage'].
    O novo (cpfl.com.br/agencia-virtual) não usa token: a sessão fica no servidor e o navegador só tem cookies, então
    ali a captura conclui quando a página da UC abre e guarda os cookies do domínio.
    """
    data: dict[str, Any] = {}
    if seen and seen.tokens:
        url, token = seen.tokens[-1]
        data.update(token)
        data["api_base"] = url.rstrip("/").rsplit("/", 1)[0]
        parts = urlsplit(page.url if isinstance(getattr(page, "url", None), str) else "")
        if parts.netloc:
            data["origin"], data["referer"] = f"{parts.scheme}://{parts.netloc}", page.url
    stored = sorted((v for _, k, v in _storage(page) if isinstance(v, dict) and v.get("access_token")),
                    key=lambda v: not v.get("Instalacao"))
    if stored:
        data.update(stored[0])
    url = page.url if isinstance(getattr(page, "url", None), str) else ""
    if not data.get("access_token") or not (data.get("Instalacao") or data.get("ListaInstalacoes")):
        if AGENCIA_VIRTUAL not in urlsplit(url).path:
            return None
        data = {"site": "agencia-virtual", "home": url}
    data["user_agent"] = page.evaluate("() => navigator.userAgent")
    data["cookies"] = {c["name"]: c["value"] for c in context.cookies() if CPFL_COOKIE_DOMAIN in c["domain"]}
    if data.get("site") and not data["cookies"]:
        return None
    return data


def snapshot_pages(page: Any, folder: Path = SNAPSHOT_DIR, limit: int = 6) -> list[Path]:
    """Guarda o HTML da página da UC e das páginas de débito e segunda via, para montar a coleta do site novo.

    Só abre links (GET) do próprio portal. Os arquivos ficam no PC, na pasta logs (fora do Git), porque têm os dados
    da conta.
    """
    folder.mkdir(parents=True, exist_ok=True)
    saved: list[Path] = []

    def save(name: str) -> None:
        plain = unicodedata.normalize("NFKD", name.lower()).encode("ascii", "ignore").decode()
        slug = "".join(c if c.isalnum() else "-" for c in plain).strip("-")[:40] or "pagina"
        path = folder / f"{len(saved):02d}-{slug}.html"
        path.write_text(page.content(), encoding="utf-8")
        saved.append(path)

    save("pagina-inicial")
    for text, href in (page.evaluate(SNAPSHOT_JS) or [])[:limit]:
        try:
            page.goto(href)
            save(text)
        except Exception:  # link que não abre: segue para o próximo
            continue
    return saved


def aegea_capture(page: Any, context: Any, seen: Seen | None = None) -> dict[str, Any] | None:
    """O portal da Corsan usa MSAL com cache no localStorage: pega o access token da API e o refresh token."""
    access: dict[str, Any] | None = None
    refresh: dict[str, Any] | None = None
    for _, _, item in _storage(page):
        if not isinstance(item, dict):
            continue
        kind = str(item.get("credentialType", ""))
        if kind == "AccessToken" and "AguasAPI" in str(item.get("target", "")):
            access = item
        elif kind == "RefreshToken":
            refresh = item
    if access is None:
        return None
    expires = datetime.fromtimestamp(int(access.get("expiresOn") or access.get("expires_on") or 0), UTC)
    data = {"access_token": access["secret"], "refresh_token": (refresh or {}).get("secret"),
            "expires_at": expires.isoformat()}
    if access.get("clientId"):
        data["client_id"] = access["clientId"]
    if access.get("target"):
        data["scope"] = f"{access['target']} offline_access openid"
    if seen and seen.apim_key:  # sem a chave a API recusa tudo com 401: espera o portal fazer a primeira chamada
        data["apim_key"] = seen.apim_key
        if seen.api_base:
            data["api_base"] = seen.api_base
    elif seen is not None and not seen.waited_key():
        return None
    return data


CAPTURE = {"cpfl": cpfl_capture, "aegea": aegea_capture}


def write_diagnostic(provider: str, seen: Seen, storage_keys: list[str], folder: Path = DIAG_DIR) -> Path:
    """Arquivo para quando o login não é reconhecido: nomes das chaves e caminhos chamados, nunca tokens ou senhas."""
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"login-{provider}.txt"
    lines = [f"Login assistido {provider} em {datetime.now(UTC).isoformat()}", "",
             "Chaves no navegador:", *sorted(set(storage_keys)), "", "Chamadas de API:", *seen.calls[-400:]]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def storage_keys(page: Any) -> list[str]:
    return [f"{where}:{key}{_shape(value)}" for where, key, value in _storage(page)]


def capture(provider: str, timeout_s: int = LOGIN_TIMEOUT_S,
            tela: TelaRemota | None = None) -> dict[str, Any]:  # pragma: no cover - abre navegador
    from playwright.sync_api import sync_playwright

    seen = Seen()
    pending: list[Any] = []
    keys: set[str] = set()
    closed = "a janela do portal foi fechada antes de concluir o login. "
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=False)
        try:
            context = (browser.new_context(locale="pt-BR", viewport={"width": LARGURA, "height": ALTURA})
                       if tela else browser.new_context(locale="pt-BR"))
            context.add_init_script(FAIXA_JS)
            context.on("response", lambda r: pending.append(r))  # lidas no laço abaixo, fora do evento
            context.new_page().goto(PORTALS[provider])
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                if not browser.is_connected() or not context.pages:
                    raise LoginTimeout(closed + _diag_hint(provider, seen, keys))
                while pending:
                    r = pending.pop(0)
                    try:
                        seen.request(r.url, r.request.headers)
                        seen.response(r.url, r.request.method, r.status, "authorization" in r.request.headers,
                                      r.json, r.request.resource_type)
                    except Exception:  # resposta de página que já fechou
                        continue
                for p in list(context.pages):
                    try:
                        keys.update(storage_keys(p))
                        data = CAPTURE[provider](p, context, seen)
                    except Exception:  # página navegando entre o portal e o login da Microsoft
                        data = None
                    if data and data.get("site") == "agencia-virtual" and not data.get("access_token"):
                        try:  # site novo: guarda as páginas para ajustar a leitura; a sessão já basta
                            snapshot_pages(p)
                        except Exception:
                            pass
                    if data:
                        _diag_hint(provider, seen, keys)
                        return data
                _diag_hint(provider, seen, keys)  # sempre atualizado, mesmo se a janela for fechada à força
                try:
                    if tela is None:
                        context.pages[0].wait_for_timeout(2000)
                    else:  # tela no painel: repassa cliques e teclas e atualiza a foto várias vezes por segundo
                        for _ in range(20):
                            tela.pump(context.pages[-1])
                            context.pages[-1].wait_for_timeout(100)
                except Exception:  # janela fechada durante a espera
                    if not browser.is_connected() or not context.pages:
                        raise LoginTimeout(closed + _diag_hint(provider, seen, keys)) from None
        finally:
            if tela is not None:
                tela.encerrar()
            if browser.is_connected():
                browser.close()
    raise LoginTimeout(f"o login não foi concluído em {timeout_s // 60} minutos. " + _diag_hint(provider, seen, keys))


def _diag_hint(provider: str, seen: Seen, keys: set[str]) -> str:
    try:
        path = write_diagnostic(provider, seen, sorted(keys))
    except OSError:
        return ""
    return f"Se você já tinha entrado e escolhido a unidade, envie o arquivo {path.resolve()} para análise."


@dataclass
class LoginJob:
    id: str
    provider: str
    distributor: str | None
    status: str = "aguardando"  # aguardando -> conectado | erro
    error: str | None = None
    tela: TelaRemota | None = field(default=None, repr=False)

    @property
    def painel(self) -> bool:
        """O login aparece dentro do painel (servidor) em vez de numa janela no PC do hub."""
        return self.tela is not None


Capture = Callable[..., dict[str, Any]]  # (provider, timeout_s) ou, no modo painel, (provider, timeout_s, tela)
OnSuccess = Callable[[str, str | None, dict[str, Any]], None]


class PortalLogins:
    """Logins disparados pelo painel. Cada um roda numa thread, porque o usuário leva minutos para entrar."""

    def __init__(self, on_success: OnSuccess, capture_fn: Capture | None = None,
                 timeout_s: int = LOGIN_TIMEOUT_S, painel: bool = False) -> None:
        self.on_success = on_success
        self.painel = painel
        self.capture_fn = capture_fn or capture
        self.timeout_s = timeout_s
        self._jobs: dict[str, LoginJob] = {}
        self._lock = threading.Lock()

    def start(self, provider: str, distributor: str | None) -> LoginJob:
        if provider not in PORTALS:
            raise ValueError(f"portal sem login assistido: {provider}")
        with self._lock:
            if any(j.provider == provider and j.status == "aguardando" for j in self._jobs.values()):
                raise RuntimeError("já existe uma janela de login aberta para este portal")
            job = LoginJob(str(uuid.uuid4()), provider, distributor, tela=TelaRemota() if self.painel else None)
            self._jobs[job.id] = job
        threading.Thread(target=self._run, args=(job,), daemon=True, name=f"login-{provider}").start()
        return job

    def get(self, job_id: str) -> LoginJob | None:
        return self._jobs.get(job_id)

    def _run(self, job: LoginJob) -> None:
        try:
            if job.tela is None:
                data = self.capture_fn(job.provider, self.timeout_s)
            else:
                data = self.capture_fn(job.provider, self.timeout_s, job.tela)
            self.on_success(job.provider, job.distributor, data)
            job.status = "conectado"
        except ImportError:
            job.status, job.error = "erro", "navegador não instalado: rode o iniciar.bat"
        except Exception as exc:  # o painel mostra o motivo ao usuário
            job.status, job.error = "erro", str(exc) or exc.__class__.__name__
        finally:
            if job.tela is not None:
                job.tela.encerrar()
