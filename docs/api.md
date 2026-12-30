# autobrr and the API

[Back to the README](../README.md)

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
