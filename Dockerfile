FROM docker.io/library/python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.12 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

# Install dependencies first (cached layer while only the source code changes).
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev

COPY alembic.ini ./
COPY migrations ./migrations
COPY app ./app

# Run as an unprivileged user: the app only reads its files and listens on a port above
# 1024, so it needs no root. Files stay root-owned and read-only for it.
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin app
USER app

EXPOSE 8000

# Healthy = the API answers and can reach the database (/health runs SELECT 1).
# Python is already in the image, so there is no need to add curl. Note that Podman
# ignores HEALTHCHECK in OCI-format images; docker-compose.yml repeats it for that case.
HEALTHCHECK --interval=10s --timeout=3s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2)"]

# Apply migrations, then start the API. `exec` makes uvicorn replace the shell, so it is
# PID 1 and receives SIGTERM directly: `docker stop` shuts down gracefully, not after a
# 10 s timeout and a SIGKILL.
CMD ["sh", "-c", "alembic upgrade head && exec uvicorn app.main:create_app --factory --host 0.0.0.0 --port 8000 --no-access-log"]
