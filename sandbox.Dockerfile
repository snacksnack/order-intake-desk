# Sandbox ERP image (sandbox.fly.toml). Its own allow-list: sandbox.Dockerfile.dockerignore.
FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT=/app/.venv PYTHONUNBUFFERED=1
WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project

COPY sandbox_erp/ sandbox_erp/
COPY reference/ reference/

RUN useradd --system --uid 10001 sandbox
USER sandbox
EXPOSE 8080
CMD ["/app/.venv/bin/uvicorn", "--factory", "sandbox_erp.app:create_app", "--host", "0.0.0.0", "--port", "8080"]
