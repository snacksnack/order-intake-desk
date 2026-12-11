# Application image. Only runtime code and data are copied in: never eval/ (expected answers), scripts/,
# tests/ or fixtures/ (ADR 0008). scripts/check_image.py inspects the built image and fails if any appear.
# The review screen (ADR 0026): built here, and only its dist/ is copied into the application image.
FROM node:24-slim AS web
WORKDIR /web
COPY web/package.json web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY web/index.html web/vite.config.ts web/tsconfig.json ./
COPY web/src/ src/
RUN npx vite build

FROM python:3.12-slim AS base
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT=/app/.venv PYTHONUNBUFFERED=1
WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project

COPY harbor/ harbor/
COPY reference/ reference/
COPY config/ config/
COPY migrations/ migrations/
COPY --from=web /web/dist/ web/dist/

RUN useradd --system --uid 10001 harbor
USER harbor
EXPOSE 8080
CMD ["/app/.venv/bin/uvicorn", "--factory", "harbor.api.app:create_app", "--host", "0.0.0.0", "--port", "8080"]
