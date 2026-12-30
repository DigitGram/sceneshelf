<p align="center">
  <img src="src/sceneshelf/web/static/logo.svg" width="96" height="96" alt="SceneShelf logo">
</p>

<h1 align="center">SceneShelf</h1>

<p align="center">
  Keep a music scene library <b>complete, verified and sorted</b>, with every release exactly as it was released.<br>
  A self-hosted web app in one Docker container.
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-GPL--3.0-blue" alt="License: GPL-3.0"></a>
  <img src="https://img.shields.io/badge/status-pre--release-orange" alt="Status: pre-release">
</p>

> [!WARNING]
> **Pre-release.** SceneShelf is in daily use on one library, but settings, the database and the API can still change without notice. Torrent clients, and requests through Usenet and slskd, have not been tried against a real setup yet. The `0.8.0` image stays as released; `edge` is rebuilt from every change on `main`.
>
> Back up your library before you let SceneShelf move or repair anything. To start safely, mount your music read-only (`:ro`): checks, the PreDB, watch rules, autobrr and the sorting preview all work, and anything that would change a file simply fails.

<p align="center">
  <a href="#install"><b>Install</b></a> |
  <a href="#your-files-are-safe">Safety</a> |
  <a href="docs/details.md">All features</a> |
  <a href="docs/setup.md">Setup</a> |
  <a href="docs/predb.md">Pre data</a> |
  <a href="docs/api.md">autobrr and API</a>
</p>

## What you get

**Check and repair**

- Compares every release with [srrdb](https://www.srrdb.com): missing tracks, bad CRCs, broken NFOs and covers.
- Repairs small files and restores changed MP3 and FLAC tags, bit for bit, when you say so.
- Finds duplicates and misnamed folders.

**Import and sort**

- Sorts by genre and by pre date or release date, into any folder layout, with a preview and an undo.
- Checks finished downloads and sorts them into the library. Torrents keep seeding through hardlinks.
- Swaps a damaged release for a new download once every track matches its checksum.

**Find what you miss**

- Your own PreDB: search, filters, NFOs, nukes and statistics.
- Watch rules such as “all MP3 Hard Rock since 2014” list what you lack and can send it to SABnzbd, NZBGet or Soulseek (slskd).
- Requests fetch an album as soon as it is out.
- Discover shows upcoming albums, charts and band info.
- Works as a filter for [autobrr](docs/api.md#autobrr).

In English and German. SceneShelf does not search public torrent sites.

More on each point: [all features in detail](docs/details.md).

## Install

1. Put your music and your downloads below **one** common folder. Hardlinks do not work across two mounts.
2. Save this as `compose.yaml` and adjust the IDs, the time zone and the folder:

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

3. Start it with `docker compose up -d` and open `http://<host>:7979`. The first visit asks for a username and password.
4. Set your folders under **Settings → Library & Inbox**, as seen inside the container (`/data/music`), and press **Scan folders**. A scan only reads.

Existing libraries, torrent clients, reverse proxies, a forgotten password: see [Setup](docs/setup.md).

## Your files are safe

- **Nothing is ever deleted.** What SceneShelf takes away goes to a `.sceneshelf-trash` folder.
- **Preview first, undo later.** Sorting shows every move beforehand; sorting runs and repairs have an **Undo** button.
- **Audio is replaced only when checksums prove the new file right.** The old copy goes to the trash folder.
- **A missing NAS is not an empty library.** If the library folder is empty or not mounted, SceneShelf moves nothing.
- **Guarded by tests.** One module does all file changes, and a test fails if any other code contains a delete call.

Still keep backups. [How it works in detail](docs/details.md#your-files-are-safe).

## Pre data

Sorting by date and finding missing releases need pre times and genres. SceneShelf works without an account ([predb.net](https://predb.net), [m2v.ru](https://m2v.ru), [nfodb.ru](https://nfodb.ru)), better with a free key for [NGP.re](https://ngp.re), and best with [predataba.se](https://predataba.se).

predataba.se is run by volunteers. For a small donation you get an API key and dumps of its whole database, and SceneShelf uses both. [Sources, dumps and live updates](docs/predb.md).

## Development

Issues and pull requests are welcome: [CONTRIBUTING.md](CONTRIBUTING.md). How to run SceneShelf from source: [docs/development.md](docs/development.md).

## License

[GPL-3.0-or-later](LICENSE).

The pages use the [Inter](https://github.com/rsms/inter) font, shipped with SceneShelf under the SIL Open Font License 1.1 ([its license](src/sceneshelf/web/static/Inter-LICENSE.txt)).

The SRS format for music comes from [pyReScene](https://github.com/srrDB/pyrescene) (MIT license); SceneShelf writes and reads it with its own code.
