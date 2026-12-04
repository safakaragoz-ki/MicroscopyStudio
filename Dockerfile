FROM python:3.12-slim
RUN useradd --create-home --uid 1000 studio
WORKDIR /home/studio/app
COPY --chown=1000:1000 web/serve_web.py ./
COPY --chown=1000:1000 --chmod=755 web/start.sh ./start-script.sh
COPY --chown=1000:1000 app/ui/index.html ./ui/index.html
COPY --chown=1000:1000 web/gateway.crt ./gateway.crt
ENV PORT=8410 \
    STUDIO_GATEWAY_URL=https://130.237.251.219:8400 \
    STUDIO_APP_NAME="Microscopy Studio" \
    PYTHONUNBUFFERED=1
USER 1000
EXPOSE 8410
CMD ["./start-script.sh"]
