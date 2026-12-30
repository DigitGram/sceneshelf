# Setup

[Back to the README](../README.md)

## Folders and mounts

SceneShelf runs as one container. Hardlinks only work inside **one mount**, so put your downloads and your music below a common folder and mount that folder:

```
/volume1/data
├── downloads   ← torrent client and Usenet downloads (the inbox)
└── music       ← your library
```

`compose.yaml`:

```yaml
services:
  sceneshelf:
    image: ghcr.io/digitgram/sceneshelf:0.8.0
    container_name: sceneshelf
    restart: unless-stopped
    ports:
      - "7979:7979"
    environment:
      PUID: "1026"        # id -u of the user that owns your music
      PGID: "100"         # id -g
      TZ: Europe/Berlin
    volumes:
      - ./config:/config
      - /volume1/data:/data
```

Start it with `docker compose up -d` and open `http://<host>:7979`. The first visit asks for a username and password. Then set the folders in **Settings → Library & Inbox** (as seen inside the container, e.g. `/data/music` and `/data/downloads`) and press **Scan folders**.

Two separate mounts such as `/volume1/data/music:/music` and `/volume1/data/downloads:/downloads` look the same but cannot share hardlinks, even on the same disk. **Check folders** on the same settings page tells you whether hardlinks work.

The download folder is only needed for the automatic import. Without one, SceneShelf checks, repairs and sorts the library alone.

**Forgot the password?** Create an empty folder named `reset-password` in the config folder (`./config` with the compose file above) and restart the container. SceneShelf removes the old account and asks for a new user name and password; settings, library and PreDB stay. Restoring a backup made before the reset also brings back its old login. Until you have entered them, anyone who can reach SceneShelf could, as on the first start.

## An existing library

If your music is already sorted, for example as `Genre/YYYY/MM/Release` by pre date, the default template `{genre}/{year}/{month}/{release}` matches it, and **Library → Sorting** shows nothing to move. A first **Scan folders** only reads: it moves nothing. Try any other template there first; it shows every planned move before anything happens.

If the download folder is on a network share where file events do not arrive, set `SCENESHELF_FORCE_POLLING=1`.

## Torrent clients

Moving a release that is still seeding would break the torrent. With qBittorrent, Transmission, Deluge or rTorrent set up, SceneShelf asks the client to move the data instead, so seeding goes on from the new place. rTorrent cannot move data on its own, so SceneShelf stops the torrent, has rTorrent move the folder and starts it again. The client must see the same paths as SceneShelf (`/data/...`).

The transfer mode is a setting:

| Mode | What happens |
|------|--------------|
| `auto` (default) | Hardlink from the inbox when possible, otherwise move through the torrent client, otherwise copy. Inside the library: plain rename, or through the client if the folder is seeding. |
| `hardlink` | Always hardlink. |
| `client` | Always let the torrent client move it. |
| `copy`, `move` | Plain file operations. |

## Configuration

Everything is set in the web interface and stored in `config/sceneshelf.db`. Environment variables:

| Variable | Default | |
|----------|---------|---|
| `PUID`, `PGID` | `1000` | User and group the app runs as. |
| `TZ` | `UTC` | Time zone for dates in folder names. |
| `UMASK` | `002` | Permission mask for new files and folders. |
| `SCENESHELF_PORT` | `7979` | Port of the web interface. |
| `SCENESHELF_BASE_URL` | | Path prefix behind a reverse proxy, e.g. `/sceneshelf`. The proxy has to remove the prefix before it passes a request on (in Traefik a `StripPrefix` middleware, in nginx a `proxy_pass` address that ends in `/`). With it set, open SceneShelf through the proxy, not on its own port. |
| `SCENESHELF_TRUSTED_PROXIES` | | IP addresses or ranges (`172.18.0.0/16`) of your reverse proxies, comma-separated (`*` is ignored). Only their `X-Forwarded-For` is believed; without it, a request through a proxy never counts as local for **No login from the local network**. Neither does a request from the proxy itself that has no `X-Forwarded-For`. |
| `SCENESHELF_FORCE_POLLING` | | `1` to watch the inbox by polling. |
| `SCENESHELF_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR`. |
