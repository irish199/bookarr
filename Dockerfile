FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

LABEL org.opencontainers.image.title="Bookarr" \
      org.opencontainers.image.description="Request audiobooks and ebooks, download them from MyAnonamouse with qBittorrent and file them into Audiobookshelf." \
      org.opencontainers.image.source="https://github.com/irish199/bookarr" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    CONFIG_DIR=/config DATA_DIR=/data PORT=8767 \
    PUID=1000 PGID=1000 UMASK=002

COPY app/ /app/
COPY entrypoint.sh /entrypoint.sh
RUN chmod 755 /entrypoint.sh && mkdir -p /config

EXPOSE 8767
VOLUME /config
HEALTHCHECK --interval=60s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import os,urllib.request;urllib.request.urlopen('http://127.0.0.1:%s/health'%os.environ.get('PORT','8767'),timeout=4)" || exit 1

ENTRYPOINT ["/entrypoint.sh"]
