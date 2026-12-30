#!/bin/bash
# Build the demo setup and serve it on http://127.0.0.1:7986 (login demo / demo-password-123).
#   marketing/screenshots/run_demo.sh [image]      stop it with: podman stop sceneshelf-demo
# The container has no DNS, so it cannot ask any service about the invented releases.
set -euo pipefail
repo=$(cd "$(dirname "$0")/../.." && pwd)
image=${1:-ghcr.io/digitgram/sceneshelf:0.8.0}
demo=${XDG_CACHE_HOME:-$HOME/.cache}/sceneshelf-demo
podman unshare rm -rf "$demo"
mkdir -p "$demo"/{audio,config,data/music,data/downloads}
for i in 1 2 3 4 5 6 7 8; do
  ffmpeg -loglevel error -f lavfi -i "sine=frequency=$((180 + i * 40)):duration=$((150 + i * 17))" \
    -b:a 320k -map_metadata -1 -id3v2_version 0 "$demo/audio/$i.mp3" &
done
wait
podman run --rm --network=none --entrypoint python -e PYTHONDONTWRITEBYTECODE=1 -v "$repo":/w:ro -v "$demo":/demo -v "$demo/data":/data \
  -v /usr/share/fonts/truetype/lato:/usr/share/fonts/truetype/lato:ro "$image" /w/marketing/screenshots/demo.py
podman run -d --rm --name sceneshelf-demo --memory=700m --dns=127.0.0.1 -e PUID=0 -e PGID=0 -e TZ=Europe/Berlin \
  -p 127.0.0.1:7986:7979 -v "$demo/config":/config -v "$demo/data":/data "$image" >/dev/null
for _ in $(seq 30); do curl -sf http://127.0.0.1:7986/api/v1/health && exit 0; sleep 1; done
podman logs sceneshelf-demo; exit 1
