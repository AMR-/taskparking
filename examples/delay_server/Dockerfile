# Local delay-server image. Build from the repository root:
#   docker build -f examples/delay_server/Dockerfile -t delay-server .
#   docker run --network host -v delay-data:/data delay-server  # Linux
FROM python:3.12-slim

RUN pip install --no-cache-dir uv
WORKDIR /app

# Only the helper package is needed; the TaskParking core is not installed here.
COPY packages/taskparking-server /app/packages/taskparking-server
COPY examples/delay_server/server.py /app/server.py
RUN uv pip install --system --no-cache /app/packages/taskparking-server

ENV HOST=127.0.0.1 PORT=8080 DELAY_DB=/data/delay-tickets.sqlite MAX_DELAY_S=86400 MAX_PENDING=1000 \
    DELAY_CALLBACKS=strict
VOLUME ["/data"]
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=3).status==200 else 1)"

CMD ["python", "/app/server.py"]
