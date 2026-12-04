#!/bin/sh
# Runs Bookarr as PUID:PGID (like linuxserver.io images) so imported books get the same owner as the rest of your media.
set -e
PUID="${PUID:-1000}"
PGID="${PGID:-1000}"
umask "${UMASK:-002}"

if [ "$(id -u)" = "0" ]; then
  mkdir -p "${CONFIG_DIR:-/config}"
  chown -R "$PUID:$PGID" "${CONFIG_DIR:-/config}"
  exec setpriv --reuid="$PUID" --regid="$PGID" --clear-groups python /app/server.py
fi
# Already started as a non-root user (e.g. docker run --user): just run.
exec python /app/server.py
