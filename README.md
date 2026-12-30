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
  <a href="#pre-data-and-predatabase">Pre data</a> |
  <a href="#missing-releases">Missing releases</a> |
  <a href="#sorting">Sorting</a> |
  <a href="#autobrr">autobrr</a> |
  <a href="#api">API</a>
</p>

## What it does

- **Health checks against srrdb.** Every release is compared with its [srrdb](https://www.srrdb.com) file list: missing tracks, wrong sizes, bad CRCs, truncated NFOs, and JPGs that are cut off, zero-filled or grey at the bottom where the picture data ends early.
- **Finds misnamed folders.** A download that lost or changed brackets or separators is still compared with its release, and SceneShelf offers to rename the folder, once the audio files match by name and size.
- **Careful repairs, with your OK.** A file is only replaced when its *content* is wrong, never because of a different hash alone. An SFV written by another tool, an NFO with other line endings or an M3U with other comments stays as it is, so every release stays identical to the copies others share. Repairs wait for a click unless you switch on automatic repairs, never touch files in the download folder, and keep every replaced file.
- **Restore changed tags (MP3, MP2, FLAC).** When a player or tagger has rewritten the tags of a track, the audio is still intact. SceneShelf spots that through the track's SRS (stored in the SRR) and puts the original tags back, bit for bit, checked against the original CRC.
- **Works within the srrdb daily limit.** Checks use srrdb's file lists, which cost nothing. A download only happens when a file really needs repairing: a single file on its own, two or more as srrdb's SRR, which SceneShelf keeps and completes as srrdb adds files. For releases srrdb does not know, SceneShelf saves its own snapshot (`<release>.sceneshelf.srr`, built like [pyReScene](https://github.com/srrDB/pyrescene) builds music SRRs, with one SRS per MP3, MP2 or FLAC track), so later damage still shows up and can be repaired.
- **Checks without srrdb, too.** With predataba.se's `files.sql`, SceneShelf knows every file of a release with its exact size, so releases srrdb does not know are checked for missing and cut-off files as well.
- **Finds duplicates.** A release that is in your library twice is listed under **Library → Duplicates**. SceneShelf suggests the copy to keep (the healthier, more complete one) and moves the other to the trash folder on your click; it never touches the last copy, and **Library → Sorting** can put it back from its history.
- **Stays up to date with srrdb.** Covers, playlists and whole releases often reach srrdb months later. Once a day SceneShelf looks up releases again and re-checks those where srrdb has something new (can be switched off).
- **Upload what srrdb lacks.** With an srrdb account, files srrdb is missing can be uploaded with one click, and so can the SRR of an intact release srrdb does not know at all. No music is ever uploaded.
- **Inbox import.** Switch on **Watch the inbox** under **Settings → Library & Inbox**, and new folders in your download folder, from torrents, Usenet or Soulseek, are checked and sorted into the library, as are the folders already there. It is off at first. Until you switch it on, you import scene releases by hand, including those that requests and watch rules download. P2P albums from requests always go straight into the library. Torrents are hardlinked, so they keep seeding. A download with tracks SceneShelf cannot check (no SFV, not on srrdb) waits in the inbox until you press **Import anyway**. If a library release has damaged audio, or you asked for a new copy on its page (**Add to the wanted list**), a download replaces it once every track matches its checksum and none is missing; the old copy goes to the trash folder, and **Sorting → History** can undo it.
- **Sorting by pre date or release date, and genre.** Any folder layout, such as `{genre}/{year}/{month}/{release}`, with a preview before anything moves and an undo for every batch. The official release date (street date) is read from the NFO or the tags, separate from the pre date.
- **Exact genres and tidy folders.** Genres come from the NFO, so “Melodic Hard Rock” stays exactly that and can be searched for. For folders and filters each release also gets a main genre from the ID3 list (here “Hard Rock”), so a fanciful NFO genre never creates a folder of its own.
- **Your own PreDB.** Browse every music pre day by day, like a pre site: search by name in milliseconds, filter by one or several genres (“House, Hard Rock”), section, group, date, nukes and what you already own, and read the NFO of any release with one click. With predataba.se's `nukehistory.sql`, every nuke, unnuke and deleted pre shows up with its reason, network and date, and a release that was unnuked later no longer counts as nuked. Tags such as PROPER, DIRFIX or READ NFO get a chip of their own. When a genre filter is set, the page also says how many releases in that period have no genre yet, and shows them on a click.
- **Audiobooks, if you like.** Switch them on under **Settings → Pre Data → Sections to keep**. They get a section of their own with their topic as the genre (“Crime”, “Romance”), so they never mix with the music genres or the statistics.
- **PreDB statistics.** Pick a year, a month or any range, with a section or genre if you like: the biggest groups, the most nuked ones and why, the top genres and artists, releases per day, and how it compares with the year before.
- **Band info.** The release page shows the tracklist, the cover and a card about the band: photo, origin, genres, a short Wikipedia text and links to Metal Archives, Bandcamp, Discogs and more, from MusicBrainz, Wikipedia and Deezer.
- **Discover.** Covers of what is coming out in your genres over the next months, new albums by bands you already have, the latest pres your library lacks and the current charts. Upcoming albums come from MusicBrainz, charts from Deezer; a click puts a pre on the wanted list.
- **Backups of its own data.** Once a day SceneShelf backs up your settings, the library state, findings, rules, the wanted list and the history, one file per weekday. **Settings → Backup** makes one on request, downloads it and restores it from the list or from an uploaded file. A restore saves the current state first. A backup holds your passwords and API keys, so never share one. The PreDB has a backup of its own, once a week, with its genres, nukes, file lists and where each sync stopped; the last two are kept, and restoring one only adds what your PreDB lacks.
- **Find missing releases.** Watch rules such as “all MP3 Hard Rock since 2014” list every release you do not have yet, month by month, and can send them to SABnzbd, NZBGet or Soulseek (slskd).
- **Requests** (under **Wanted**). Ask for an album, or for an artist's next album before it has a title, and SceneShelf fetches it as soon as it is out: from the scene (the pre shows up in your PreDB and Usenet fetches it), from Soulseek through slskd, or from whichever comes first. A Soulseek folder is taken without asking only when artist, title, format and track count fit; otherwise you choose. Folders in other formats, such as OGG, WMA or M4A, are listed too, marked and below the MP3 and FLAC ones, but never taken on their own. P2P copies go into a folder of their own (`P2P/Artist/Artist - Album (Year)`), and when the scene release arrives, the P2P copy moves to the trash folder. A request can also name one exact scene release, such as `Michael_Jackson-Thriller_40-WEB-2022-GRP`. Then only that name counts: Usenet searches for it, Soulseek takes only a folder of exactly that name with its NFO and SFV, and the download comes in through the inbox, so it is checked like any scene release. **Discover** has a Request button on every upcoming album.
- **In English and German.** The language of every page, message and background task is one setting under **Settings → General**. The first start picks it from your browser.

SceneShelf does not search public torrent sites.

## Install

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

### An existing library

If your music is already sorted, for example as `Genre/YYYY/MM/Release` by pre date, the default template `{genre}/{year}/{month}/{release}` matches it, and **Library → Sorting** shows nothing to move. A first **Scan folders** only reads: it moves nothing. Try any other template there first; it shows every planned move before anything happens.

If the download folder is on a network share where file events do not arrive, set `SCENESHELF_FORCE_POLLING=1`.

### Torrent clients

Moving a release that is still seeding would break the torrent. With qBittorrent, Transmission, Deluge or rTorrent set up, SceneShelf asks the client to move the data instead, so seeding goes on from the new place. rTorrent cannot move data on its own, so SceneShelf stops the torrent, has rTorrent move the folder and starts it again. The client must see the same paths as SceneShelf (`/data/...`).

The transfer mode is a setting:

| Mode | What happens |
|------|--------------|
| `auto` (default) | Hardlink from the inbox when possible, otherwise move through the torrent client, otherwise copy. Inside the library: plain rename, or through the client if the folder is seeding. |
| `hardlink` | Always hardlink. |
| `client` | Always let the torrent client move it. |
| `copy`, `move` | Plain file operations. |

## Your files are safe

A music library takes years to build. SceneShelf is written so that a bug cannot wipe it:

- **Nothing is ever deleted.** No code path deletes a file of your library or downloads; the only folders SceneShelf removes are ones a move has left empty. Whatever SceneShelf takes away (unknown files, a changed track after a tag repair, a failed copy) is moved into a `.sceneshelf-trash` folder at the top of the same library or download folder. SceneShelf never empties it; the dashboard shows how much is in it.
- **Moves are renames.** Within one volume a rename is instant and atomic. SceneShelf's own moves never overwrite an existing file or folder, never copy and delete across volumes, and never move a folder into itself. A torrent that is still seeding is moved by your torrent client (with rTorrent, through `mv`), which does copy and delete when the target is on another volume.
- **Repairs are small and proven.** Only small files (NFO, SFV, M3U, JPG) are replaced, each after a verified backup. Audio is never replaced, with two exceptions. Restoring changed tags from the SRS writes a new file next to the track, checks it against the original CRC, and only then swaps it in; the changed track goes to the trash folder. And a release with damaged audio, or one you asked for a new copy of, is swapped as a whole for a download whose every track matches its checksum; the old copy goes to the trash folder.
- **A missing NAS is not an empty library.** If a library folder is not mounted or empty, SceneShelf drops nothing from its database, moves nothing, and shows a warning. If a large part of the releases (over a fifth) vanishes at once, the scan keeps them and waits for you.
- **Every run can be undone.** Each sorting run and each repair is recorded and has an **Undo** button.
- **Guarded by tests.** One module does all file changes, and a test fails the build if any other code even contains a delete call.

Still keep backups. On a Synology NAS, Btrfs snapshots of the music share (Snapshot Replication) cost almost no space and protect against everything, including mistakes outside SceneShelf.

## Pre data and predataba.se

Sorting by date and finding missing releases need pre data: when a release came out, and its genre.

> **Support [predataba.se](https://predataba.se).** It is run by volunteers, and for a small donation you get an API key and dumps of its whole database. SceneShelf makes full use of both:
>
> - **`predb.sql`**: every music pre in one file. Your watch rules see years of releases right after the import, instead of after thousands of API calls.
> - **`nfosdb.sql` and `nfodb.sql`**: the NFOs (nfodb holds the newer ones), so genres come straight from the release info, subgenres included.
> - **`files.sql`**: every file of a release with its exact size, so SceneShelf can check releases srrdb does not know. It adds about 700 MB to the database.
> - **API key**: keeps the list current, new pres within about a minute, with exact pre times and NFO genres for new releases, and fills in everything your watch rules cover.

To import the dumps, put them into `config/dumps/` (plain or `.gz`) and open **PreDB → Sources & import**. SceneShelf finds them there. Files up to 1 GB, such as the pre list, `files.sql` or `nukehistory.sql`, can also be uploaded on that page: SceneShelf recognises each one and starts its import. The NFO packs are larger and go through the folder. Import the pre list first, then the NFO packs, the file lists, the nuke history and nZEDb's lists. Each is read once, in the background, and an interrupted import continues where it stopped; everything else keeps working meanwhile. Over 500,000 music pres sit under a combined, missing or wrong section in the pre list; SceneShelf recognizes them by their names. It also corrects the known errors in the list's times, and a date that cannot be true shows as unknown.

**Exact times from nZEDb.** The [nZEDb pre lists](https://github.com/nZEDb/nZEDbPre_Dumps) hold what an IRC pre bot saw, one file per day from June 2014 to May 2024, with the time of each pre. Download the repository as a ZIP (about 230 MB, **Code → Download ZIP** on GitHub) and upload it on the same page or put it into `config/dumps/`. SceneShelf adds the music pres the pre list lacks, over 100,000 of them, and replaces the times that predataba.se's list only allows it to estimate. It reads only what the bot took from the pre channel, so the dates on which nZEDb got a release from other sites are left out. Import it after the pre list; running it again changes nothing.

Older pre lists from other databases fill gaps the pre list leaves: MySQL dumps such as the 2013 supertorrents `predb.sql`, whose columns SceneShelf reads from the dump itself, and CSV day lists with `date;name;section` per line, such as nZEDb's 2015 list. They only add the pres your PreDB lacks and never change a known one. A day list fills only days your PreDB has next to nothing for, such as January to June 2014, where the predataba.se dump has a gap: on other days, the names only such a list knows are mostly garbled copies of known ones. It gives the day of a pre, not its time, so its pres fill the PreDB and your watch rules but never decide where a release is sorted. Unpack `.tgz`, `.rar` and `.7z` archives first; plain and `.gz` files are read as they are.

Without a donation SceneShelf still works: [predb.net](https://predb.net) gives the pre time of single releases, and genres come from the NFOs in your own releases and from [nfodb.ru](https://nfodb.ru), a free NFO archive covering 2001 to July 2022. For each genre your watch rules ask for, SceneShelf reads nfodb.ru once, at the pace its robots.txt asks for. Some of its names lack the group; SceneShelf still finds their NFO.

[NGP.re](https://ngp.re) gives exact pre times for free: create an account and an API key there and add it under **Settings → Pre Data**. SceneShelf then reads the pres NGP.re got since the last time, with their time, size, file count and often a genre, and asks it for the time of a release in your library. NGP.re asks not to read its whole database, so a first run reaches back 30 days at most; older years come from a dump or m2v.ru.

**Live updates.** With a key for NGP.re or predataba.se, SceneShelf asks for the newest pres every minute, so your PreDB stays about a minute behind the scene without an IRC pre channel. Each round reads only what is new since the last one, so after a break, such as a router restart, the next round fetches what was missed. With a predataba.se key each round also reads the NFOs of fresh pres, so a genre is usually known a few minutes after the pre; an NFO that is not out yet is asked for again after 2, 5 and 15 minutes. Switch it off under **Settings → Pre Data** if you like.

[m2v.ru](https://m2v.ru) keeps the PreDB current without a key. Every few hours SceneShelf reads its day lists from where your PreDB ends, adds the pres it lacks and reads their genre from the NFO on each release page, slowly, one page every three seconds. **PreDB → Sources & import** also compares any stretch of days with m2v.ru, which finds the few pres a dump lacks and fills in missing genres. For days up to July 2022 nfodb.ru reads the NFOs of MP3 releases at the same time (it has no FLAC), each site at its own pace; a release that one site has no genre for is tried on the other.

The dates of nfodb.ru and m2v.ru are days, not pre times (m2v.ru's days do not even end at midnight UTC), so these pres fill the PreDB and your watch rules but never decide where a release is sorted. predataba.se stores the pre times of mid-2014 to 2023 in local time: US East Coast until April 2016, German time after that, with a few stretches in real UTC. SceneShelf turns them into UTC, both when it reads them and once in an existing PreDB, after comparing them with nZEDb's IRC captures of those years. NGP.re is exact from mid-2015 on, predb.net from mid-2016 on with a few months off by an hour or two. Before that predataba.se's times are real UTC; predb.net's are off from 2013 on and NGP.re's often, so those count as accurate to a few hours. Such a time sorts a release only when the folder would be the same anywhere within that margin, otherwise the release goes to the folder for unknown dates. When the correction changes a release's pre time, check the sorting preview: a release from the last or first hours of a month may now belong in the next or previous month's folder.

An NFO without a genre does not end the search: SceneShelf then asks predb.net, m2v.ru and nfodb.ru for their copy before it leaves the genre empty.

**NFOs offline.** SceneShelf keeps every NFO it reads from these sites, compressed to about 2 KB, so it opens at once the next time, even without a connection. They are in `config/nfos.db`, apart from the main database and its backups; if you delete that file, the NFOs are simply read again when they are needed. To switch this off, use **Settings → Pre Data**.

## Missing releases

A watch rule describes what you collect: one or several genres, sections, and a date range. Type the genres or tick them in a list. SceneShelf compares it with the pre database and shows:

- a coverage map, one cell per month, with the number of releases you still miss,
- the list of missing releases, as text or CSV export,
- buttons to search Usenet (through your indexers) or Soulseek.

Genre matching is word-based: the rule “Hard Rock” also finds “Melodic Hard Rock” and “Hard/Classic Rock”. Spelling does not matter: “Dancehall” and “Dance Hall” are the same genre. A release you already own in another version (another group, WEB instead of CD) counts as owned. Rules can grab missing releases from Usenet on their own, within a daily limit you set. The download lands in your inbox folder. With **Watch the inbox** on, SceneShelf checks it and sorts it into the library.

**Indexers.** Any Newznab indexer works (**Settings → Indexers**). If you use **NZBHydra2** or **Prowlarr**, add just that one: it searches all your indexers at once. Only releases whose name matches exactly are grabbed.

**Soulseek.** With [slskd](https://github.com/slskd/slskd), SceneShelf searches Soulseek and shows the results for you to pick; for requests it also downloads on its own when a folder fits. Make slskd's download folder one of SceneShelf's inbox folders, so it can pick up what slskd fetched. Nicotine+ cannot be controlled by other programs, but you can make its download folder an inbox folder: with **Watch the inbox** on, whatever you download there is checked and sorted in automatically.

## Sorting

The folder layout is a template. Available fields:

| Field | Example |
|-------|---------|
| `{release}` | `Artist-Album-WEB-2016-GRP` |
| `{artist}`, `{title}`, `{group}`, `{source}` | `Artist`, `Album`, `GRP`, `WEB` |
| `{genre}` | main genre, always one of the 192 [ID3 genres](https://en.wikipedia.org/wiki/List_of_ID3v1_genres): `Hard Rock` for “Melodic Hard Rock” |
| `{genre_full}` | the genre exactly as the NFO states it: `Melodic Hard Rock, Blues Rock` |
| `{family}` | broad family: `Rock` |
| `{initial}` | `A` |
| `{year}`, `{month}`, `{day}`, `{date}` | the **pre date**, in your time zone |
| `{rel_year}`, `{rel_month}`, `{rel_day}`, `{rel_date}` | the **official release date**, from the NFO (street date, release date) or the tags |

Examples: `{genre}/{year}/{month}/{release}`, `{genre}/{rel_year}/{rel_month}/{release}`, `{year}/{month}/{day}/{genre}/{release}`, `{family}/{initial}/{artist}/{release}`.

The pre date is when a release appeared in the scene; the release date is when the album came out. When a release lacks the date a template needs (or the release date is only known to the year), it goes to the “date unknown” template instead, `_Unsorted/No date/{release}` by default.

**Library → Sorting** shows every planned move before anything happens, and lists past runs, each with an **Undo** button.

## autobrr

SceneShelf can act as an external filter in [autobrr](https://autobrr.com), so you only grab what you are missing.

In the filter, under **External**, add a webhook:

- **Endpoint:** `http://sceneshelf:7979/api/v1/autobrr/check?apikey=<your API key>&unknown=wait`
- **Method:** `POST`
- **Data:** `{"release": "{{ .TorrentName }}"}`
- **Expected HTTP status:** `200`
- **Retry HTTP status:** `425`, **maximum retry attempts:** `6`, **retry delay:** `20` seconds

SceneShelf answers `403` for releases you already own (also in another version, or still waiting in the inbox) and for releases whose genre matches none of your watch rules. **Settings → General → API & autobrr** shows the address with your key, ready to copy.

Trackers often announce a release seconds after the pre, before its NFO and so its genre are known. `unknown` decides what happens then:

| `unknown=` | Answer while the genre is unknown |
|---|---|
| `wait` | `425`: autobrr asks again after the retry delay. Once the NFO is out, the genre decides. If it is still unknown after the last attempt, the release is skipped. |
| `accept` (default) | `200`: grabbed, whatever its genre turns out to be. |
| `reject` | `403`: skipped. |

A genre from a search result (NGP.re's tags, predataba.se's search) is only a guess until the NFO is out: it can get a release grabbed, but never skipped. An NFO lookup that takes longer than ten seconds counts as unknown, and a genre SceneShelf finds this way is kept in your PreDB, so the next attempt, or the same release on another tracker, is answered at once.

## API

Every endpoint except `health` needs the API key, as an `X-Api-Key` header or an `apikey` parameter.

| Endpoint | |
|----------|---|
| `GET /api/v1/health` | Liveness, no key needed. |
| `GET /api/v1/status` | Counts and running jobs. |
| `GET /api/v1/release/<name>` | Library state, pre time and genre of a release. |
| `POST /api/v1/autobrr/check` | See [autobrr](#autobrr). |

## srrdb

srrdb is a free service with a daily download limit. SceneShelf reads file lists through its API, downloads an SRR only to repair a file, and keeps downloading until srrdb reports its daily limit; the remaining repairs follow the next day. If you want to keep some downloads for yourself, set your own daily limit. SceneShelf never scrapes srrdb's web pages.

With an srrdb account (**Settings → Health & Repair**) you can upload SRR files and add files that srrdb lacks. SceneShelf only offers this for intact releases, and only files that belong to the release: with the PreDB file list imported, a file must match a released file in name and size. **Library → For srrdb** lists every release that has something to share.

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

## Development

```bash
python -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/python scripts/dev_seed.py      # a small fake library in ./dev
SCENESHELF_CONFIG=dev/config .venv/bin/python -m sceneshelf
.venv/bin/python -m pytest
```

## License

[GPL-3.0-or-later](LICENSE).

The pages use the [Inter](https://github.com/rsms/inter) font, shipped with SceneShelf under the SIL Open Font License 1.1 ([its license](src/sceneshelf/web/static/Inter-LICENSE.txt)).

The SRS format for music comes from [pyReScene](https://github.com/srrDB/pyrescene) (MIT license); SceneShelf writes and reads it with its own code.
