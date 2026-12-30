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

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/library-dark.webp">
    <img src="docs/screenshots/library-light.webp" width="900" alt="The library as a grid of covers, each marked as complete or in need of attention">
  </picture>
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

**Find what you're missing**

- Your own PreDB: search, filters, NFOs, nukes and statistics.
- Watch rules such as “all MP3 Hard Rock since 2014” list what you don't have yet and can send it to SABnzbd, NZBGet or Soulseek (slskd).
- Requests fetch an album as soon as it is out.
- Discover shows upcoming albums, charts and band info.
- Works as a filter for [autobrr](docs/api.md#autobrr).

In English and German. SceneShelf does not search public torrent sites.

More on each point: [all features in detail](docs/details.md).

## Screenshots

Click a picture to see it at full size.

<table>
  <tr>
    <td width="50%" valign="top">
      <a href="https://raw.githubusercontent.com/DigitGram/sceneshelf/main/docs/screenshots/release-dark.webp">
        <picture>
          <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/release-dark.webp">
          <img src="docs/screenshots/release-light.webp" alt="A release page with one missing track and a button to repair two files">
        </picture>
      </a>
      <br><b>A damaged release</b><br>One track is missing, and two small files can be repaired.
    </td>
    <td width="50%" valign="top">
      <a href="https://raw.githubusercontent.com/DigitGram/sceneshelf/main/docs/screenshots/missing-dark.webp">
        <picture>
          <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/missing-dark.webp">
          <img src="docs/screenshots/missing-light.webp" alt="Coverage by month for a Hard Rock rule, with the list of missing releases below">
        </picture>
      </a>
      <br><b>A watch rule</b><br>How much of a genre you own, month by month, and what is missing.
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <a href="https://raw.githubusercontent.com/DigitGram/sceneshelf/main/docs/screenshots/sorting-dark.webp">
        <picture>
          <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/sorting-dark.webp">
          <img src="docs/screenshots/sorting-light.webp" alt="The folder template and a preview of the new location of each release">
        </picture>
      </a>
      <br><b>Sorting</b><br>You see where every release would go before anything moves.
    </td>
    <td width="50%" valign="top">
      <a href="https://raw.githubusercontent.com/DigitGram/sceneshelf/main/docs/screenshots/predb-dark.webp">
        <picture>
          <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/predb-dark.webp">
          <img src="docs/screenshots/predb-light.webp" alt="The PreDB page with its search filters and the newest pres">
        </picture>
      </a>
      <br><b>Your own PreDB</b><br>Every pre with its time, genre and nukes, searchable and filtered.
    </td>
  </tr>
</table>

All artists and releases in these pictures are made up.

## Install

1. Put your music and your downloads inside **one** common folder. Hardlinks do not work across two mounts.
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
