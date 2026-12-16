# Hosted TaskParking in a container. Build from the repo root:
#   docker build -f deploy/hosted/Dockerfile -t taskparking .
# See docs/HOSTED.md for the config, state volume, and HTTPS proxy setup.
FROM python:3.12-slim

RUN pip install --no-cache-dir uv
WORKDIR /app
COPY pyproject.toml uv.lock LICENSE ./
COPY packages/taskparking/pyproject.toml packages/taskparking/README.md packages/taskparking/
COPY packages/taskparking/src/ packages/taskparking/src/
COPY packages/taskparking-server/pyproject.toml packages/taskparking-server/README.md packages/taskparking-server/
COPY packages/taskparking-server/src/ packages/taskparking-server/src/
# Postgres support is optional; drop "--extra postgres" if you stay on SQLite.
RUN uv sync --locked --no-dev --package taskparking --extra postgres

ENV TASKPARKING_HOME=/data \
    TASKPARKING_SERVICE=1 \
    PATH="/app/.venv/bin:$PATH"
VOLUME ["/data"]
EXPOSE 8000
# With [hosted] enabled, the daemon serves HTTP behind the TLS proxy.
CMD ["taskparking", "daemon", "--foreground"]
