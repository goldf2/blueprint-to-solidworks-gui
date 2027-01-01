FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONUTF8=1

WORKDIR /app

COPY sw_relay/ /app/sw_relay/

RUN useradd --system --create-home --home-dir /home/relay --shell /usr/sbin/nologin relay \
    && mkdir -p /data \
    && chown -R relay:relay /app /data

USER relay

EXPOSE 8788
VOLUME ["/data"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD python -c "import os, urllib.request; p = os.environ.get('RELAY_PORT', '8788'); r = urllib.request.urlopen(f'http://127.0.0.1:{p}/healthz', timeout=3); assert r.status == 200"

CMD ["python", "-m", "sw_relay"]
