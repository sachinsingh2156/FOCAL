# FOCAL chat dashboard. The models stay outside: Ollama on the host (FOCAL_OLLAMA) and the cloud
# tier through OpenRouter (OPENROUTER_API_KEY, passed at run time, never baked into the image).
FROM python:3.13-slim

# node: syntax check for 3D-model answers (focal/visual.py); falls back to the browser without it
RUN apt-get update \
 && apt-get install -y --no-install-recommends nodejs \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY deploy/requirements-dashboard.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

COPY focal ./focal
COPY configs ./configs
COPY data/workload ./data/workload

RUN useradd --create-home --uid 10001 focal \
 && mkdir -p /app/runs/dashboard \
 && chown -R focal:focal /app/runs
USER focal

ENV PYTHONUNBUFFERED=1 \
    FOCAL_OLLAMA=http://host.docker.internal:11434
EXPOSE 8765
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/api/health', timeout=4)"

# FOCAL_ARGS: extra server flags, e.g. --local-cloud-only
ENTRYPOINT ["sh", "-c", "exec python -m focal.dashboard.server --host 0.0.0.0 --port 8765 --db /app/runs/dashboard/chats.db $FOCAL_ARGS"]
