FROM ghcr.io/astral-sh/uv:0.13.14 AS uv
FROM python:3.12-slim

COPY --from=uv /uv /uvx /bin/

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=0

WORKDIR /app

COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src

RUN UV_CACHE_DIR=/tmp/uv-cache uv sync --locked --no-dev --no-editable \
    && rm -rf /tmp/uv-cache \
    && useradd --system --uid 10001 --create-home app \
    && mkdir -p /data \
    && chown app:app /data

USER app
ENV PATH="/app/.venv/bin:$PATH"

CMD ["python", "-m", "adsbot"]

