#!/bin/sh
# Container entrypoint. Hosted volumes (e.g. Fly.io) are mounted owned by root, so as root we
# make the data directory writable for the unprivileged "fba" user, then drop privileges.
set -eu
DATA="${DATA_DIR:-/data}"
if [ "$(id -u)" = "0" ]; then
    mkdir -p "$DATA"
    chown -R fba:fba "$DATA"
    exec setpriv --reuid=fba --regid=fba --init-groups "$@"
fi
exec "$@"
