# Estágio base: dependências de runtime
FROM python:3.12-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src

# Estágio de testes: docker build --target test  (ou docker compose run --rm tests)
FROM base AS test
RUN pip install -e ".[dev]"
COPY tests ./tests
COPY tools ./tools
COPY iniciar.bat aplicacao.bat parar.bat resetar-senha.bat exportar-dados.bat ./
CMD ["sh", "-c", "ruff check src tests tools && mypy src && pytest --cov --cov-report=term-missing --cov-fail-under=80"]

# Estágio final: imagem de produção
FROM base AS runtime
RUN pip install . && useradd --create-home hub
USER hub
EXPOSE 8000
CMD ["uvicorn", "hub_billing.api.app:create_production_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]

# Estágio do servidor (API na VM): inclui o navegador do login dos portais, que roda numa tela virtual (Xvfb) e
# aparece dentro do painel (HUB_PORTAL_LOGIN=painel). Os workers continuam na imagem runtime, mais leve.
FROM runtime AS servidor
USER root
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
RUN apt-get update && apt-get install -y --no-install-recommends xvfb xauth fonts-liberation \
    && pip install ".[portal]" && playwright install --with-deps chromium \
    && chmod -R a+rX /ms-playwright && rm -rf /var/lib/apt/lists/*
USER hub
CMD ["xvfb-run", "-a", "-s", "-screen 0 1280x800x24", "uvicorn", "hub_billing.api.app:create_production_app", \
     "--factory", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*"]
