# Hosted TaskParking in a container. Build from the repo root:
#   docker build -f deploy/hosted/Dockerfile -t taskparking .
# See docs/HOSTED.md for the config, state volume, and HTTPS proxy setup.
FROM python:3.12-slim AS runtime

RUN pip install --no-cache-dir uv==0.13.13
WORKDIR /app
COPY pyproject.toml uv.lock LICENSE ./
COPY packages/taskparking/pyproject.toml packages/taskparking/README.md packages/taskparking/LICENSE packages/taskparking/
COPY packages/taskparking/src/ packages/taskparking/src/
COPY packages/taskparking-server/pyproject.toml packages/taskparking-server/README.md packages/taskparking-server/LICENSE packages/taskparking-server/
COPY packages/taskparking-server/src/ packages/taskparking-server/src/
# Postgres support is optional; drop "--extra postgres" if you stay on SQLite.
RUN uv sync --locked --no-dev --package taskparking --extra postgres

ENV TASKPARKING_HOME=/data \
    TASKPARKING_SERVICE=1 \
    PATH="/app/.venv/bin:$PATH"
EXPOSE 8000
# With [hosted] enabled, the daemon serves HTTP behind the TLS proxy.
CMD ["taskparking", "daemon", "--foreground"]

# Opt in with --target nonroot. Existing/bind-mounted data must already be writable
# by 10001:10001; the image never chowns a mounted host directory.
FROM runtime AS nonroot
RUN groupadd --gid 10001 taskparking \
    && useradd --uid 10001 --gid 10001 --create-home taskparking \
    && install -d -o taskparking -g taskparking -m 0750 /data
USER 10001:10001
VOLUME ["/data"]

# Default preserves the existing runtime and mounted data ownership.
FROM runtime AS hosted
VOLUME ["/data"]
