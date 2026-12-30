FROM python:3.12-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    UV_PYTHON_DOWNLOADS=never

COPY pyproject.toml uv.lock ./
RUN --mount=from=ghcr.io/astral-sh/uv:0.14.0,source=/uv,target=/bin/uv \
    uv sync --frozen --no-cache --no-dev --no-install-project --extra engine

# CLI entrypoints (watchfiles, uvicorn, etc.) live in the venv; compose uses `watchfiles` / `python`.
ENV PATH="/app/.venv/bin:${PATH}"

COPY ./common ./common
COPY ./engine ./engine
COPY ./config/prompts /app/prompts

RUN useradd --uid 1000 --create-home warden
# Numeric, so that Kubernetes can check runAsNonRoot.
USER 1000

CMD ["python", "-m", "engine.main"]
