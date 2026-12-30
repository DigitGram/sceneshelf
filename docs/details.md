# What SceneShelf does, in detail

[Back to the README](../README.md)

## Features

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

## Your files are safe

A music library takes years to build. SceneShelf is written so that a bug cannot wipe it:

- **Nothing is ever deleted.** No code path deletes a file of your library or downloads; the only folders SceneShelf removes are ones a move has left empty. Whatever SceneShelf takes away (unknown files, a changed track after a tag repair, a failed copy) is moved into a `.sceneshelf-trash` folder at the top of the same library or download folder. SceneShelf never empties it; the dashboard shows how much is in it.
- **Moves are renames.** Within one volume a rename is instant and atomic. SceneShelf's own moves never overwrite an existing file or folder, never copy and delete across volumes, and never move a folder into itself. A torrent that is still seeding is moved by your torrent client (with rTorrent, through `mv`), which does copy and delete when the target is on another volume.
- **Repairs are small and proven.** Only small files (NFO, SFV, M3U, JPG) are replaced, each after a verified backup. Audio is never replaced, with two exceptions. Restoring changed tags from the SRS writes a new file next to the track, checks it against the original CRC, and only then swaps it in; the changed track goes to the trash folder. And a release with damaged audio, or one you asked for a new copy of, is swapped as a whole for a download whose every track matches its checksum; the old copy goes to the trash folder.
- **A missing NAS is not an empty library.** If a library folder is not mounted or empty, SceneShelf drops nothing from its database, moves nothing, and shows a warning. If a large part of the releases (over a fifth) vanishes at once, the scan keeps them and waits for you.
- **Every run can be undone.** Each sorting run and each repair is recorded and has an **Undo** button.
- **Guarded by tests.** One module does all file changes, and a test fails the build if any other code even contains a delete call.

Still keep backups. On a Synology NAS, Btrfs snapshots of the music share (Snapshot Replication) cost almost no space and protect against everything, including mistakes outside SceneShelf.

## Missing releases

A watch rule describes what you collect: one or several genres, sections, and a date range. Type the genres or tick them in a list. SceneShelf compares it with the pre database and shows:

- a coverage map, one cell per month, with the number of releases you are still missing,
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

## srrdb

srrdb is a free service with a daily download limit. SceneShelf reads file lists through its API, downloads an SRR only to repair a file, and keeps downloading until srrdb reports its daily limit; the remaining repairs follow the next day. If you want to keep some downloads for yourself, set your own daily limit. SceneShelf never scrapes srrdb's web pages.

With an srrdb account (**Settings → Health & Repair**) you can upload SRR files and add files that srrdb lacks. SceneShelf only offers this for intact releases, and only files that belong to the release: with the PreDB file list imported, a file must match a released file in name and size. **Library → For srrdb** lists every release that has something to share.
