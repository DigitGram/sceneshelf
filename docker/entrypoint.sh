#!/bin/sh
# Run SceneShelf as PUID:PGID (like linuxserver.io images), so files it moves or
# creates on the NAS belong to the right user.
set -e

PUID="${PUID:-1000}"
PGID="${PGID:-1000}"
umask "${UMASK:-002}"

if [ "$(id -u)" = "0" ]; then
    chown "$PUID:$PGID" /config 2>/dev/null || true
    # Only fix ownership of SceneShelf's own files, never of the music folders.
    find /config -maxdepth 1 \( -name 'sceneshelf.db*' -o -name srr -o -name backups -o -name exports \) \
        -exec chown -R "$PUID:$PGID" {} + 2>/dev/null || true
    exec setpriv --reuid="$PUID" --regid="$PGID" --clear-groups -- "$@"
fi
exec "$@"
