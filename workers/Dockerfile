FROM python:3.12-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    UV_PYTHON_DOWNLOADS=never

# For stdio MCP servers that a worker starts with `docker run` or `uvx`.
RUN apt-get update \
    && apt-get install -y --no-install-recommends docker-cli \
    && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:0.14.0 /uv /uvx /usr/local/bin/

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-cache --no-dev --no-install-project --extra worker

ENV PATH="/app/.venv/bin:${PATH}"

COPY ./common ./common
COPY ./workers ./workers

# The home directory is where `uvx` keeps its cache.
RUN useradd --uid 1000 --create-home warden
# Numeric, so that Kubernetes can check runAsNonRoot.
USER 1000

CMD ["python", "-m", "workers.main"]
