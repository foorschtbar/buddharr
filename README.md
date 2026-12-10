<p align="center"><img src=".github/buddharr.png" alt="Buddharr" width="420"></p>

# Buddharr — Automated media enlightenment

*Formerly known as TrailerBuddharr.*

Buddharr is a companion for Radarr, Sonarr and Jellyfin with two features:

**Housekeeper** cleans up after you. When you finish a movie in Jellyfin, a
Telegram bot asks for a star rating (logged to your Letterboxd diary) and
whether the movie should be deleted. A confirmed delete removes it from
Radarr, with its files and an import exclusion, and tells Jellyfin. See
[Housekeeper](#housekeeper).

![Buddharr Housekeeper](.github/screenshot-housekeeper.png)

**Trailer** finds a language-specific YouTube trailer for each movie or
series via TMDB, downloads it next to the film (`<movie>-trailer.mkv`) or
into the series root folder (`<Series Title>-trailer.mkv`), and refreshes
Jellyfin so it plays. It is driven by Radarr/Sonarr webhooks or an
on-demand library sync.

![Buddharr Trailer](.github/screenshot-trailer.png)

Both run in one container with a small web UI (tabs *Housekeeper*,
*Trailer* and a shared *Logbook*) and keep their state in SQLite.

## Features

- **Housekeeper:** watched in Jellyfin → Telegram asks for a rating and
  whether to delete → rating goes to Letterboxd, delete goes to Radarr
  (files + import exclusion) → Jellyfin is told
- Web UI with three tabs: **Housekeeper**, **Trailer** and a shared
  **Logbook** of everything that happened
- Radarr webhook (import, movie delete, file delete)
- Sonarr webhook (episode import, series delete) — one series-level trailer
- Automatic trailer download on import
- Downloads the trailer as a local `<movie>-trailer.mp4` (yt-dlp + ffmpeg);
  series get `<Series Title>-trailer.mkv` in the series root folder
- Radarr/Sonarr API sync: import existing movies/series, prune removed ones
  (manual button + automatic every `SYNC_INTERVAL_HOURS`, default 24 h)
- Optional Jellyfin metadata refresh so the local trailer is picked up
- Language-aware TMDB lookup (configurable, e.g. `de-DE` then `de`)
- Prefer official trailers
- YouTube-search fallback when TMDB lists no trailer
- SQLite state/history
- WebUI with live filter (title / TMDB id / status / date range) and
  multi-select; the date filter matches on the Radarr import date or the
  movie release date, with 24h / 7d / 30d presets or a custom range
- Reset a movie (delete its trailer file + result, back to "New")
- Downloads run in the background with a live progress bar and cancel
- Download per movie, or in bulk for the selected / all new movies
- Optional WebUI login (login form + logout, cookie session)
- No Python installation required on the Docker host

> The NFO `<trailer>` writer still exists in the code but is commented
> out: a local trailer file is what Jellyfin/Kodi/Plex actually play, and
> the NFO tag only ever added a second (usually English) entry to the
> player's trailer picker.

## Setup

1. Get a TMDB **API Read Access Token**: create a free account at
   [themoviedb.org](https://www.themoviedb.org/), then open
   [Settings → API](https://www.themoviedb.org/settings/api) and copy the
   *API Read Access Token* (the long `eyJ…` string — **not** the short
   v3 "API Key").
2. Put it into your `.env`:

   `TMDB_TOKEN=...`

3. Add the `buddharr` service from `docker-compose.example.yml`
   to your existing compose file. Adapt the external network/volume names
   if necessary. It pulls the prebuilt multi-arch image
   `ghcr.io/foorschtbar/buddharr:latest` (linux/amd64 + linux/arm64) —
   to build locally instead, drop the `image:` line and add
   `build: ./buddharr`.
4. Start:

   `docker compose pull buddharr`
   `docker compose up -d buddharr`

5. Check:

   `docker logs buddharr`
   `curl http://localhost:8080/health` (from a suitable network context)

## Radarr

In Radarr:

Settings -> Connect -> + -> Webhook

- **URL:** `http://buddharr:8080/webhook/YOUR_BUDDHARR_API_KEY`
  (the API key is the last path segment)
- **Method:** `POST`
- **Triggers:** enable **On Import** (labelled "On File Import" /
  "On Import Complete" in some Radarr versions), **On Movie Delete**, and
  **On Movie File Delete**

Radarr's *Test* button sends an `eventType: "Test"` payload; the service
replies `200 {"ok": true}`.

Handled events (Radarr sends `eventType` at the top level of the JSON):

| `eventType`       | Effect |
|-------------------|--------|
| `Download`        | Import/upgrade — adds or updates the movie, then downloads its trailer. Payload carries `movie` (`id`, `tmdbId`, `title`, `year`), optional `remoteMovie` (`tmdbId` fallback) and `movieFile.path` (absolute path as Radarr sees it). |
| `MovieDelete`     | Movie removed from Radarr — deletes it from Buddharr. |
| `MovieFileDelete` | File removed but movie kept — resets the movie to `pending` and forgets the previous trailer result. |
| `Test`            | Replies `200 {"ok": true}`. |
| everything else (`Grab`, `Rename`, `MovieAdded`, `Health`, …) | `200 {"ignored": true}`. |

## Radarr API sync

The webhook only covers movies imported *after* Buddharr is running.
To backfill everything already in Radarr, configure the Radarr API:

```env
RADARR_URL=http://radarr:7878        # include Radarr's URL base if set, e.g. http://radarr:7878/radarr
RADARR_API_KEY=your_radarr_api_key   # Radarr -> Settings -> General -> API Key
```

Then use the **Fetch from Radarr** button in the WebUI, or call
`POST /api/sync`. It:

- adds every Radarr movie that has a file (status `pending`, shown as *New*),
- refreshes title / year / tmdbId / file path / import date / release
  date on movies already known,
- deletes local movies Radarr no longer has,
- does **not** download trailers — run *Download all new*
  (`POST /api/download-all`) afterwards.

Response: `{"added": N, "updated": N, "pruned": N, "radarr_total": N}`.

It also runs automatically every `SYNC_INTERVAL_HOURS` hours (default `24`,
set `0` to disable) once the Radarr API is configured — a safety net for
when the webhook is missing or was added late. The scheduled run fetches
the list only; it does not download trailers.

## Sonarr

Sonarr (TV series) works the same way as Radarr, sharing the same webhook
URL, API key and TMDB language settings. Buddharr downloads **one
series-level trailer** and writes it into the series root folder as
`<Series Title>-trailer.mkv`, which Jellyfin/Kodi/Plex play for the show.

In Sonarr:

Settings -> Connect -> + -> Webhook

- **URL:** `http://buddharr:8080/webhook/YOUR_BUDDHARR_API_KEY`
  (the same URL as Radarr — the payload tells the two apart)
- **Method:** `POST`
- **Triggers:** enable **On Import** (a.k.a. "On File Import") and
  **On Series Delete**

Handled events (Sonarr sends `eventType` at the top level of the JSON):

| `eventType`     | Effect |
|-----------------|--------|
| `Download`      | Episode imported — adds/updates the series (`id`, `tmdbId`, `title`, `year`, `path`) and downloads its trailer once. Sonarr fires this per episode; once the trailer exists further imports are a no-op. |
| `SeriesDelete`  | Series removed from Sonarr — deletes it from Buddharr. |
| `Test`          | Replies `200 {"ok": true}`. |
| everything else (`EpisodeFileDelete`, `Grab`, `Rename`, `Health`, …) | `200 {"ignored": true}`. A single episode file delete leaves the series-level trailer alone. |

To backfill series already in Sonarr, configure the Sonarr API:

```env
SONARR_URL=http://sonarr:8989        # include Sonarr's URL base if set
SONARR_API_KEY=your_sonarr_api_key   # Sonarr -> Settings -> General -> API Key
```

Then use the **Fetch from Sonarr** button in the WebUI, or call
`POST /api/sync/sonarr`. It adds every series that has episode files
(status *New*), refreshes known series, and prunes series Sonarr no
longer has — never touching movies. Like Radarr it also runs
automatically every `SYNC_INTERVAL_HOURS` hours.

Response: `{"added": N, "updated": N, "pruned": N, "sonarr_total": N}`.

> The series trailer is matched on TMDB's **TV** id (`series.tmdbId` from
> Sonarr) against TMDB's `/tv/{id}/videos`, so Sonarr must have a TMDB id
> for the show. The series folder must be visible **and writable** inside
> this container (same `/media` mount as for movies).

## Trailer download

After a trailer is found, Buddharr downloads it with `yt-dlp` as
`<movie file stem>-trailer.mp4` in the movie's folder (H.264/AAC mp4 when
available, otherwise best up to `TRAILER_MAX_HEIGHT`, default 1080p). The
image ships `ffmpeg` for the muxing.

Jellyfin, Kodi and Plex all play a **local** trailer file before any
online URL, so this is what makes the trailer in your language actually
play instead of whatever the metadata provider picked. The download is
best-effort. Set `DOWNLOAD_TRAILERS=false` to disable it.

A movie is `downloaded` only once the local trailer file exists;
otherwise it ends as `not_found` (no trailer found at all) or `error`. The
failure reason is stored in `movies.download_error` and shown in the
WebUI (e.g. the yt-dlp message, "No movie file path known", or
"Download disabled"); re-running the download clears it on success.

### YouTube search fallback

When TMDB lists no trailer **or its trailer will not download** (private,
region-locked, removed…), Buddharr runs a plain YouTube search for
`"<title> <language> trailer"` (e.g. *"Dune deutsch trailer"*). Hits are
ranked — titles containing "trailer" and a trailer-ish length first, then
YouTube's own order — and tried in turn until one downloads. Such
trailers show a **· YouTube search** marker in the WebUI (never marked
`official`). If the pick is wrong, **Reset** the movie to retry it. Set
`YOUTUBE_SEARCH_FALLBACK=false` to disable and keep TMDB-only behaviour.

## Jellyfin refresh

Configure the Jellyfin API and Buddharr triggers a targeted metadata
refresh for the movie right after the download, so Jellyfin notices the
new local trailer without waiting for its next library scan:

```env
JELLYFIN_URL=http://jellyfin:8096   # base URL, no trailing /
JELLYFIN_API_KEY=...                # Jellyfin -> Dashboard -> API Keys -> +
```

The movie is matched by TMDB id (`ProviderIds.Tmdb`), falling back to the
file path. Buddharr then calls `POST /Items/{id}/Refresh` (no image
refresh, nothing replaced). It is best-effort: failures are logged as a
`WARNING` and never fail the download. If `JELLYFIN_URL` /
`JELLYFIN_API_KEY` are unset, this step is skipped.

## Housekeeper

For a single Jellyfin user and movies only. It needs the Jellyfin API
(above), a user, a Telegram bot and, optionally, Letterboxd and Radarr.

**Flow**

1. Buddharr reads the user's play state from Jellyfin every
   `WATCHED_POLL_SECONDS` (default 300). An optional Jellyfin webhook makes
   it react immediately (see below). The first time a movie is seen only its
   state is recorded, so your existing history never triggers anything.
2. A movie that turns *watched* (or is played again) opens a cycle with a
   grace period of `WATCHED_GRACE_SECONDS` (default 30). Marking it unwatched
   again inside that window cancels the cycle. While the movie is still
   playing (or paused) the question waits, because Jellyfin marks it watched
   at 90 %.
3. Afterwards the Telegram bot asks what to do. Every step has **Back**.
   - **★ Rate:** date, stars (½ to 5), then optional **♥ Like** and a review
     text (any normal message to the bot), then "Delete movie?".
   - **👁 Just watched:** date, then "Delete movie?".
   - **🗑 Only delete:** one confirmation, nothing goes to Letterboxd.

   The date is the detected day, another day (yesterday, a week ago or
   `DD.MM.YYYY`) or no date. Deleting always needs a confirmation. **Rate /
   Watched** in the web UI has the same steps and also marks an unwatched
   movie as watched in Jellyfin.
4. The Letterboxd entry is queued when you finish with **Keep** or the
   confirmed delete. If the like/review or delete question stays open for 15
   minutes it is queued as it is. With a date it is a diary entry (a rewatch if
   the film is already logged), without one the film is only marked as watched.
5. Delete = Radarr `DELETE /movie/{id}?deleteFiles=true&addImportExclusion=true`.
   Buddharr checks the TMDB id first, verifies the movie is on the exclusion
   list afterwards and then tells Jellyfin to drop the item.

**Setup**

```env
JELLYFIN_URL=http://jellyfin:8096
JELLYFIN_API_KEY=...
JELLYFIN_USERNAME=your_jellyfin_username   # or JELLYFIN_USER_ID
RADARR_URL=http://radarr:7878              # needed for deleting
RADARR_API_KEY=...

TELEGRAM_BOT_TOKEN=...   # create a bot with @BotFather
TELEGRAM_CHAT_ID=...     # your own chat id; taps from other chats are ignored

LETTERBOXD_API_KEY=...        # optional, see the warning below
LETTERBOXD_API_SECRET=...
LETTERBOXD_USERNAME=...
LETTERBOXD_PASSWORD=...
```

Telegram uses long polling, so the bot must not have a webhook set and no
port needs to be exposed. Without the Telegram variables the Housekeeper
still tracks watched movies and the UI works; it just asks nothing.

Optional, for instant detection: install Jellyfin's *Webhook* plugin, add a
*Generic Destination* for the event **User Data Saved** (user: yours) and
send `{"ItemId": "{{ItemId}}", "UserId": "{{UserId}}"}` to
`http://buddharr:8080/webhook/jellyfin` with the request headers
`Content-Type: application/json` and `X-API-Key: YOUR_BUDDHARR_API_KEY`
(alternatively put the key into the URL: `/webhook/jellyfin/YOUR_BUDDHARR_API_KEY`).

**Letterboxd**

> Letterboxd's official API is closed to hobby projects. Buddharr uses the
> API of the Letterboxd mobile app with that app's key and secret, which you
> have to obtain yourself. It is unofficial and can stop working at any time.

Requests are signed and spaced out, and Letterboxd's rate limit (a ~5 minute
block after a burst) is respected. If Letterboxd is unreachable or throttling,
ratings wait in a queue and are retried (after 1 min, 5 min, 30 min, 2 h, then
every 6 h). Rejected credentials are retried three times, an unacceptable
request (e.g. film not found on Letterboxd) fails at once. In both cases the
bot sends you a note and the Housekeeper tab offers *Retry*.

A diary entry can carry the rating, the watched date, a rewatch flag, a review
text, tags and a ♥ like (verified against the live API). Note that rating, "watched"
and ♥ also live on the *film* in your Letterboxd account, not only in the diary
entry: deleting an entry on Letterboxd (or via the API) does **not** take them back.
To undo a like after a test, switch it off on the film page.

**Web UI**

- **Housekeeper tab:** all movies with their Jellyfin and Letterboxd state,
  filters, checkboxes. *Transfer to Letterboxd* queues the selection with a
  rating and a date (Jellyfin's last played date, today or a custom day), which
  also backfills movies you watched earlier. Optional: ♥ like, tags and, for a
  single movie, a review text. The confirmation lists every film with its
  rating and diary date; the queue sends one film about
  every 30 seconds. *Delete from Radarr* asks for confirmation and deletes
  like the Telegram flow does (files and import exclusion).
- **Logbook tab:** one list for Trailer and Housekeeper events (what was sent
  to Letterboxd, what you tapped in Telegram, what Jellyfin and Radarr did),
  filterable by area, source and problems. Entries are kept for 90 days;
  tokens, keys and passwords are never written to it.

**Safety**

- Only the configured chat can answer; a button only works while its
  question is still the current step, so old messages cannot trigger anything.
- Cycles are stored in SQLite, so a restart loses nothing; a delete that was
  interrupted is resolved on the next start.
- Deleting in Radarr is irreversible. The exclusion list stops it from being
  re-imported by a list sync.

## Important path mapping

Radarr (webhook and API) reports the movie file path as *it* sees it, and
Buddharr writes `<movie>-trailer.mp4` next to that file — so the
Buddharr container must see the same path **and have write access**.

In this setup both containers mount the same `media_storage` volume at
`/media`, so paths such as `/media/movies/...` are valid and writable.

If Radarr uses a different internal path, align the mounts. Without a
matching, writable path the lookup still succeeds but the download is
logged as a `WARNING` and skipped.

## TMDB

TMDB API documentation:
https://developer.themoviedb.org/reference/movie-videos

The application should include TMDB attribution according to TMDB's
terms/requirements when deployed as a user-facing application.

## Current limitation

The primary source is what TMDB lists for the movie, ranked by language and
"official" flag. Only when TMDB has nothing does the plain
[YouTube search fallback](#youtube-search-fallback) kick in; if that also
finds nothing the movie is marked `not_found`.

## Environment

`TRAILER_LANGUAGE` picks the language Buddharr asks TMDB for. It
tries the specific locale first, then the base language (e.g. `de-DE`
then `de`), and prefers official trailers. Any TMDB language works;
accepted spellings include:

- friendly names: `german`, `english`, `french`, `spanish`, `italian`,
  `dutch`, `polish`
- locale / language codes: `de-DE`, `en-US`, `fr-FR`, `pt-BR`, `ja`, …

Unmapped values are passed straight to TMDB as `<value>` then
`<value before "-">`. Default: `en-US` (set it in your compose / `.env`).

`DOWNLOAD_TRAILERS` (default `true`) — download the trailer as a local
`<movie>-trailer.mp4`. `TRAILER_MAX_HEIGHT` (default `1080`) caps the
resolution.

`YOUTUBE_SEARCH_FALLBACK` (default `true`) — when TMDB lists no trailer,
search YouTube for `"<title> <language> trailer"` and download the best
hit. `false` = TMDB only.

`SYNC_INTERVAL_HOURS` (default `24`) — how often the movie list is
auto-fetched from Radarr. `0` disables the scheduler (the manual
*Fetch from Radarr* button still works). No effect without the Radarr API.

`WATCHED_GRACE_SECONDS` (default `30`) and `WATCHED_POLL_SECONDS` (default
`300`, minimum 30) tune the [Housekeeper](#housekeeper).

`LOG_LEVEL` (default `INFO`) controls log verbosity. Trailer downloads,
Radarr syncs and webhook events are logged to stdout; failures are logged
at `ERROR`/`WARNING` and also stored on the movie (shown in the WebUI).

## Container user / data volume

The image runs as a non-root user (`uid:gid` `1000:1000`), matching the
`media_storage` CIFS mount options. If you bind-mount a host directory at
`/data` (the SQLite DB), make sure it is writable by `1000:1000`, e.g.
`chown -R 1000:1000 ./data/buddharr` once.

## Container image

A GitHub Actions workflow (`.github/workflows/docker-publish.yml`) builds a
multi-arch image (`linux/amd64`, `linux/arm64`) and pushes it to the GitHub
Container Registry:

```
ghcr.io/foorschtbar/buddharr:latest
ghcr.io/foorschtbar/buddharr:sha-<commit>   # pin a specific build
```

- **on every push to `master`** — rolling `latest`, reusing the layer cache
- **nightly (03:00 UTC)** — a full rebuild with the cache disabled, so the
  unpinned dependencies (see `requirements.txt`) actually move forward and
  a stale `yt-dlp` can't quietly break trailer downloads
- **on pull requests** — builds both architectures but does not push

It authenticates with the built-in `GITHUB_TOKEN` (no secrets to configure).
Pair it with [Watchtower](https://containrrr.dev/watchtower/) or similar to
pull the nightly image automatically.

## API

Health:

`GET /health`

Compact status:

`GET /api/status`

Statistics for dashboards/Homepage:

`GET /api/stats`

Example response:

```json
{
  "service": "Buddharr",
  "language": "de-DE",
  "total_movies": 1247,
  "downloaded": 902,
  "downloading": 0,
  "no_trailer": 345,
  "pending": 300,
  "not_found": 287,
  "errors": 8,
  "running": false,
  "last_download": "2026-08-29T14:03:11",
  "last_sync": "2026-08-29T13:55:02"
}
```

`downloaded` = movies with a local trailer file, `no_trailer` =
`total_movies - downloaded` (the "still to do" number for a dashboard),
`downloading` = movies in the current job. `last_download` is the most
recent download attempt, `last_sync` the last successful Radarr sync
(both `null` if never run).

The bundled `homepage-services.yaml` maps `total_movies` / `downloaded` /
`no_trailer` / `downloading` for a Homepage `customapi` widget.

### Trailer downloads

`POST /api/movies/{id}/download`, `POST /api/movies/download`
(`{"ids": [...]}`) and `POST /api/download-all` do not block: they queue
the work on a single background worker and return
`{"started": true, "total": N}` (or `409` if a download is already
running).

Poll `GET /api/progress` for
`{running, kind, total, done, downloaded, current, cancelled}`; the WebUI
shows a progress bar with a cancel button, marks only the clicked button
as busy, and reconnects to a running job on reload. `POST /api/download/cancel`
stops the job after the current movie finishes.

Trigger a Radarr import/prune sync:

`POST /api/sync`

### Reset a movie

`POST /api/movies/{id}/reset` deletes the movie's trailer — the local
`<name>-trailer.*` file and the stored YouTube result — and sets the
movie back to `pending` so it is picked up by the next search /
"download all new". Returns `{"reset": true, "file_removed": <bool>}`. In the
WebUI this is the **Reset** button, shown on movies that are
`Downloaded`, `Not found` or `Error`.

## Homepage

`homepage-services.yaml` is a ready-made [Homepage](https://gethomepage.dev)
entry — a `customapi` widget on `/api/stats` (send the API key as the
`X-API-Key` header) showing Trailers / Missing / Not Found / Errors. The icon is
served by Buddharr itself at `GET /icon.png` (no auth), so `icon:`
just points at that URL. (`GET /logo.svg` still redirects there for older
configs.)

`/api/stats` needs a valid `X-API-Key` (or session); if you expose it
publicly without a key, protect it with your reverse-proxy middleware.


## API key

Set `BUDDHARR_API_KEY` in `.env`.

The following endpoints require the `X-API-Key` header when an API key is
configured:

- `GET /api/stats`
- `GET /api/status`
- `GET /api/progress`
- `POST /api/movies/{id}/download`
- `POST /api/movies/{id}/reset`
- `POST /api/movies/download` (body: `{"ids": [1, 2, 3]}` — download selected)
- `POST /api/download-all`
- `POST /api/download/cancel`
- `POST /api/sync`
- `GET /api/log`, `GET /api/housekeeper/movies`, `GET /api/housekeeper/queue`,
  `POST /api/housekeeper/transfer`, `POST /api/housekeeper/retry-failed`,
  `POST /api/housekeeper/delete` (the Housekeeper tab's endpoints)

The webhooks (Radarr, Sonarr, Jellyfin) take the key either in the
`X-API-Key` header or as the last path segment, whichever your tool supports:

- `POST /webhook` and `POST /webhook/{apikey}` (Radarr and Sonarr)
- `POST /webhook/jellyfin` and `POST /webhook/jellyfin/{apikey}` (Jellyfin)

Radarr and Sonarr (v4+) have a *Headers* list in their webhook settings, so
the key does not have to appear in the URL (and in proxy logs).

Example:

```bash
curl \
  -H "X-API-Key: your-secret-key" \
  https://media.example.com/buddharr/api/stats
```

The WebUI uses its own login form (see below); its in-page buttons call
the API through that same browser session (cookie).

## Reverse proxy / subdirectory

The service is configured with:

`ROOT_PATH=/buddharr`

This is important when it is exposed as:

`https://media.example.com/buddharr`

FastAPI then generates/uses the correct `/buddharr/...` paths instead of
trying to access `/api/...` at the domain root.

Traefik should forward `/buddharr` to the container without stripping the
prefix. Do not add a `StripPrefix` middleware with this configuration.


## WebUI login

Set a username and password to put a login form in front of the WebUI:

```env
WEBUI_USERNAME=admin
WEBUI_PASSWORD=change-this-to-a-long-random-password
# signs the session cookie; set a fixed random value so logins survive
# restarts (a random one is generated per process otherwise)
SESSION_SECRET=$(openssl rand -hex 32)
```

If both username and password are empty **and no API key is set**, the UI
is open (no login). If an API key is set without a login, `GET /` returns
`403` — configure a login alongside any API key.

- `GET /login` — the form; `POST /login` sets a signed, HTTP-only session
  cookie (`buddharr_session`, 30-day lifetime) and redirects to the app.
- `POST /logout` — the **Log out** button in the header; clears the cookie.
- Unauthenticated requests to `/` redirect to `/login`; unauthenticated
  `/api/*` requests get `401`.

Machine clients (Homepage, scripts) keep using the `X-API-Key` header and
never touch the login flow. HTTPS is strongly recommended for a
public deployment — the cookie is marked `Secure` when the request
arrives over HTTPS (directly or via `X-Forwarded-Proto`).


## Radarr webhook authentication

The Radarr webhook is a `POST` endpoint that carries the shared
`BUDDHARR_API_KEY` as the last path segment:

`POST /webhook/{apikey}`

Configure Radarr's Webhook Connect entry as:

```text
URL:
http://buddharr:8080/webhook/YOUR_BUDDHARR_API_KEY

Method:
POST

Triggers:
On Import, On Movie Delete, On Movie File Delete
```

If `BUDDHARR_API_KEY` is not configured, the webhook accepts any
path segment and performs no authentication.

## Homepage API authentication

Homepage uses the API key as an HTTP header:

```yaml
headers:
  X-API-Key: "YOUR_BUDDHARR_API_KEY"
```

Endpoint:

`GET /buddharr/api/stats`

The same key authenticates the Radarr webhook (passed in the URL path).


## Shared API key

Buddharr uses **one shared API key** for both Homepage and Radarr:

```env
BUDDHARR_API_KEY=your-long-random-secret
```

Homepage sends it as:

```yaml
headers:
  X-API-Key: "YOUR_BUDDHARR_API_KEY"
```

Radarr sends the same key as the last segment of the webhook URL:

```text
http://buddharr:8080/webhook/YOUR_BUDDHARR_API_KEY
```

The Radarr webhook is a `POST` request.

The optional WebUI login is independent of the API key:

```env
WEBUI_USERNAME=admin
WEBUI_PASSWORD=your-password
SESSION_SECRET=your-long-random-hex
```

If username/password are empty, the WebUI login is disabled. In that
case the UI is open **only if no API key is configured either** — if an
API key is set but no login, `GET /` returns `403` (the browser has no
way to authenticate), so set a login whenever you set an API key.
