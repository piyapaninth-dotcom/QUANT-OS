# Base image pinned by version AND digest (D-013): update both together, deliberately.
FROM python:3.14.10-slim-trixie@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app

# Runtime dependencies only, at the exact versions in the lock file (used as constraints).
COPY pyproject.toml requirements-lock.txt ./
COPY tradeplat ./tradeplat
RUN pip install -c requirements-lock.txt ".[postgres]"

COPY config ./config
COPY alembic.ini ./
COPY migrations ./migrations

# The one folder the app may write to: deployment identity and clock note, kept in a volume by Compose.
RUN useradd --create-home app && install -d -o app /app/state
ENV STATE_DIR=/app/state
USER app
EXPOSE 8000

# Migrations are NOT run on startup (D-010); the app refuses an outdated schema. Run them first:
#   docker compose run --rm api alembic upgrade head
# 0.0.0.0 is inside the container only; docker-compose.yml publishes the port on 127.0.0.1.
# --no-proxy-headers: there is no reverse proxy, so X-Forwarded-For must not be able to fake the audited source IP.
CMD ["uvicorn", "tradeplat.api.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-proxy-headers"]
