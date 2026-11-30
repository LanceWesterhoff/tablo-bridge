FROM python:3.13-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

RUN useradd --system --no-create-home bridge
WORKDIR /app
# The code isn't built in: mount the tablo_bridge folder at /app/tablo_bridge (see docker-compose.yml).

ENV PYTHONUNBUFFERED=1 \
    BRIDGE_PORT=5004
# Required at run time: TABLO_HOST. Usually also BRIDGE_ADVERTISE_HOST (see README).

USER bridge
EXPOSE 5004 65001/udp 1900/udp

HEALTHCHECK --interval=60s --timeout=10s --start-period=30s \
    CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/discover.json' % os.environ.get('BRIDGE_PORT','5004'), timeout=5)"

ENTRYPOINT ["python", "-m", "tablo_bridge"]
