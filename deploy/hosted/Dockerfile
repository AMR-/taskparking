# Hosted TaskParking in a container. Build from the repo root:
#   docker build -f deploy/hosted/Dockerfile -t taskparking .
# Run (state in a volume; config mounted read-only; TLS terminated by your proxy):
#   docker run -d --name taskparking -p 127.0.0.1:8000:8000 \
#     -v taskparking-data:/data -v $PWD/deploy/hosted/config.toml:/data/config.toml:ro \
#     --env-file deploy/hosted/taskparking.env taskparking
FROM python:3.12-slim

RUN pip install --no-cache-dir uv
WORKDIR /app
COPY . /app
# Postgres support is optional; drop "--extra postgres" if you stay on SQLite.
RUN uv sync --frozen --no-dev --package taskparking --extra postgres 2>/dev/null \
    || uv sync --no-dev --package taskparking --extra postgres

ENV TASKPARKING_HOME=/data \
    TASKPARKING_SERVICE=1 \
    PATH="/app/.venv/bin:$PATH"
VOLUME ["/data"]
EXPOSE 8000
# The daemon runs the watcher and, with [hosted] enabled, the HTTPS-facing endpoint.
CMD ["taskparking", "daemon", "--foreground"]
