# Microscopy Studio, web version, for SciLifeLab Serve (custom app) or any container host.
# Holds no data and no accounts: everything comes from the NX1 gateway after sign-in.
# Build:  docker build --platform linux/amd64 -t ghcr.io/OWNER/microscopy-studio:v2.2.0 .
FROM python:3.12-slim

# Serve runs apps as a non-root user with UID 1000
RUN useradd --create-home --uid 1000 studio
WORKDIR /home/studio/app

# standard library only: nothing to install
COPY --chown=1000:1000 web/serve_web.py web/start.sh ./
COPY --chown=1000:1000 app/ui/index.html ./ui/index.html
# NX1's TLS certificate (public, not a secret): the app trusts exactly this server
COPY --chown=1000:1000 web/gateway.crt ./gateway.crt

ENV PORT=8410 \
    STUDIO_GATEWAY_URL=https://130.237.251.219:8400 \
    STUDIO_APP_NAME="Microscopy Studio" \
    PYTHONUNBUFFERED=1

USER 1000
EXPOSE 8410
HEALTHCHECK --interval=60s --timeout=5s CMD python3 -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8410/healthz',timeout=4)"
CMD ["./start.sh"]
