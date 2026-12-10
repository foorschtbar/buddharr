# Plan: Housekeeper (Jellyfin → Telegram → Letterboxd → Radarr-Löschen)

**Housekeeper** ist das neue Feature in Buddharr. Der bisherige Trailer-Teil
(Trailer suchen und laden) bleibt unverändert und heißt in der UI "Trailer".

Status: Konzept abgestimmt. Phase 0 (Letterboxd-Spike) ist erledigt, der Rest ist
noch nicht implementiert. UI-Mock: siehe Artifact "Buddharr – Housekeeper (Mock)".

## Ziel

Markierst du in Jellyfin einen Film als gesehen und ist er nach einer
Karenzzeit noch gesehen, fragt Buddharr per Telegram:

1. Bewertung (½–5 Sterne oder Überspringen) → Log-Eintrag bei Letterboxd
2. Film löschen? → "Wirklich löschen?" → Radarr löscht Datei + Film und setzt
   ihn auf die Import-Exclusion-Liste → Jellyfin wird informiert.

## Festgelegte Entscheidungen

| Thema | Entscheidung |
|---|---|
| Umfang | nur Filme, nur ein Jellyfin-User, ein Telegram-Chat |
| Erkennung | Jellyfin-Webhook **und** Polling |
| Karenzzeit | `WATCHED_GRACE_SECONDS`, Default 30 |
| Ablauf | erst Rating, dann Löschfrage, Löschen zweistufig bestätigt |
| Unbeantwortet | Nachricht bleibt offen, keine Erinnerung |
| Letterboxd | inoffizielle API (Client-ID/Secret aus der Android-App), eigenes Modul |
| Letterboxd down | Löschfrage kommt trotzdem, Rating wartet in einer Retry-Queue |
| Watched-Date | Zeitpunkt des Gesehen-Markierens |
| Rewatch | jeder neue Gesehen-Zyklus fragt erneut, Log-Eintrag mit `rewatch=true` |
| Telegram | Bot + Chat-ID vorhanden, Long-Polling (`getUpdates`), kein öffentlicher Endpoint |
| Name | Feature heißt **Housekeeper** |
| UI | drei Tabs in dieser Reihenfolge: **Housekeeper**, **Trailer**, **Logbuch** |
| Logbuch | gemeinsam für Trailer und Housekeeper, filterbar nach Quelle |

## Architektur

Neue Module (main.py ist mit 1100 Zeilen schon groß, daher alles Neue separat):

| Datei | Inhalt |
|---|---|
| `app/housekeeper.py` | Zustandsmaschine, Tick-Loop, Handler für Telegram-Callbacks, Übertragen/Löschen |
| `app/eventlog.py` | `log_event()` und Abfrage für das gemeinsame Logbuch |
| `app/telegram.py` | dünner Bot-Client (`requests`, keine neue Dependency) |
| `app/letterboxd.py` | Signierung, Token-Verwaltung, Film-Lookup, Log-Eintrag |
| `app/jellyfin.py` | + User-Status abfragen, Library-Update nach Löschen |
| `app/radarr.py` | + `delete_movie()`, `find_by_tmdb()` |
| `app/models.py` | + Tabellen `WatchEvent` und `EventLog`, + Spalten auf `movies` (siehe unten) |
| `app/main.py` | + Route `POST /webhook/jellyfin/{apikey}`, Threads starten, `/api/housekeeper/*`, `/api/log` |
| `app/trailer.py` | + Aufrufe von `log_event()` bei Download-Ergebnis, YouTube-Fallback und Fehlern |
| `app/templates/index.html` | Tabs Housekeeper / Trailer / Logbuch |

Es läuft ein einzelner uvicorn-Worker (Dockerfile), die bestehenden
Scheduler-Threads sind schon so gebaut. Zwei neue Daemon-Threads im selben
Stil: `housekeeper-ticker` und `telegram-poller`.

### Datenmodell: `watch_events` (ein Eintrag pro Gesehen-Zyklus)

Neue Tabelle, wird von `create_all()` angelegt, keine `ALTER`-Migration nötig.

- `id`, `created_at`, `updated_at`
- Film-Kopie, **ohne Foreign Key** auf `movies`: `movie_id` (nullable),
  `arr_id`, `tmdb_id`, `title`, `year`, `jellyfin_item_id`, `jellyfin_path`
- `watched_at` (Zeitpunkt des Gesehen-Markierens), `due_at` (= `watched_at` + Karenz)
- `state`: `grace` → `due` → `asked_rating` → `asked_delete` → `confirm_delete` →
  `deleting` → final (`kept`, `deleted`, `cancelled`)
- `rating` (Integer 1–10 = Halbsterne, NULL = übersprungen)
- `tg_chat_id`, `tg_message_id`
- `lb_status`: `none` | `pending` | `sent` | `failed` | `skipped`
- `lb_attempts`, `lb_next_try`, `lb_error`, `lb_film_id`, `lb_rewatch`

Warum die Film-Kopie: Radarr feuert nach dem Löschen `MovieDelete`, der
bestehende Handler löscht dann die `movies`-Zeile. Ein Rating, das noch auf
einen Letterboxd-Retry wartet, darf dadurch nicht verloren gehen.

Zusätzlich in `meta`: `tg_update_offset`, `lb_token` (Access/Refresh/Ablauf).

Zusätzliche Spalten auf `movies` (additive `ALTER`-Migration im Stil von
`_ensure_schema()`), vom Jellyfin-Polling gepflegt, damit die Housekeeper-Liste
auch Filme ohne Zyklus zeigen und filtern kann: `jf_item_id`, `jf_played`,
`jf_last_played`.

### Datenmodell: `event_log` (gemeinsames Logbuch)

- `id`, `ts`
- `feature`: `trailer` | `housekeeper`
- `source`: `letterboxd` | `telegram` | `jellyfin` | `radarr` | `trailer`
- `status`: `ok` | `warn` | `err`
- `tmdb_id`, `title` (Kopie, kein Foreign Key, überlebt das Löschen des Films)
- `text` (Klartext für die Liste), `detail` (technische Zeile, z. B.
  `POST /log-entries → 429 · Retry-After 300 s`)

`log_event()` fängt eigene Fehler ab und darf nie den Hauptablauf stören.
**In `detail` stehen niemals Tokens, Passwörter oder API-Keys.** Aufbewahrung:
die letzten 90 Tage, der Tick-Loop löscht ältere Zeilen.

### Erkennung (Jellyfin)

Beides führt in dieselbe Funktion `observe(item_id)`, die den **autoritativen
Zustand per API holt** (`GET /Users/{uid}/Items/{id}` → `UserData.Played`,
`LastPlayedDate`). Der Webhook liefert also nur den Anstoß, die Reihenfolge
der Events ist egal.

- **Webhook** `POST /webhook/jellyfin/{apikey}`: Jellyfin-Webhook-Plugin,
  Event `UserDataSaved`, Template mit Item-ID und User-ID. Prüft den Key wie der
  Arr-Webhook (`secrets.compare_digest`), ignoriert andere User.
- **Polling** alle `WATCHED_POLL_SECONDS` (Default 300):
  `GET /Users/{uid}/Items?Filters=IsPlayed&IncludeItemTypes=Movie&Fields=ProviderIds,Path`.
  Vergleich mit der DB fängt verpasste Webhooks ab.
- Zyklus-Logik pro Film:
  - gesehen und kein offener Zyklus und (letzter Zyklus final und
    `LastPlayedDate` neuer oder Film zwischenzeitlich ungesehen) → neuer
    Zyklus in `grace`
  - ungesehen und Zyklus in `grace` → Zyklus löschen (dein
    Gesehen/Ungesehen-Reset)
- Film-Zuordnung: Jellyfin `ProviderIds.Tmdb` → `movies.tmdb_id`
  (`kind='movie'`), sonst `radarr.find_by_tmdb()`. Unbekannte Filme: loggen, ignorieren.

### Tick-Loop (alle 30 s)

1. `grace`-Zyklen mit `due_at <= now`: Status in Jellyfin **nochmal** prüfen.
   Noch gesehen → Telegram-Nachricht senden, `asked_rating`. Sonst verwerfen.
2. `lb_status in (pending, failed)` mit `lb_next_try <= now` → an Letterboxd senden.

### Telegram

- `getUpdates` mit `timeout=50`, `allowed_updates=["callback_query"]`, Offset in `meta`.
- **Nur Updates vom konfigurierten `TELEGRAM_CHAT_ID` werden verarbeitet.**
  Alles andere wird ignoriert, denn hinter einem Button steckt ein Löschbefehl.
- `callback_data` (max. 64 Byte): `r:<id>:<1-10>`, `s:<id>`, `x:<id>`, `d:<id>:y|n`, `c:<id>:y|n`.
- Jeder Handler prüft, dass der Zyklus im erwarteten `state` ist. Alte oder doppelte
  Klicks bekommen "bereits erledigt". Der Zustand steht in der DB, Buttons
  funktionieren nach einem Neustart weiter.
- Die Nachricht wird pro Schritt editiert (Buttons verschwinden, kein Spam).

Ablauf:

```
🎬 Dune (2021) – gesehen. Bewertung?
[½][1][1½][2][2½]
[3][3½][4][4½][5]
[Überspringen] [Nur löschen]      (Nur löschen: kein Tagebucheintrag, direkt "Wirklich löschen?")
        ↓ Tap (Rating gespeichert, lb_status=pending)
Dune (2021) · ★★★★ – Film löschen?
[Löschen] [Behalten]
        ↓ Löschen
Wirklich löschen? Datei (12,3 GB) wird entfernt, Exclusion-Liste.
[Ja, endgültig] [Abbrechen]
        ↓ Ja
✅ gelöscht (Radarr) · Letterboxd: ★★★★ gesendet / wartet
```

Bei "Abbrechen" geht es zurück zur Frage "Löschen?". "Behalten" ist final (`kept`).
Schlägt der Radarr-Aufruf fehl, zeigt die Nachricht den Fehler, der Zustand
bleibt `confirm_delete`, ein erneuter Klick versucht es nochmal.

### Löschen

1. `DELETE {RADARR_URL}/api/v3/movie/{arr_id}?deleteFiles=true&addImportExclusion=true`
2. Danach Jellyfin informieren: `POST /Library/Media/Updated`
   (`{"Updates":[{"Path": <jellyfin_path>, "UpdateType":"Deleted"}]}`), derselbe
   Endpoint, den Radarr bei der Jellyfin-Connection nutzt. Fallback:
   `POST /Library/Refresh`. Der Pfad kommt aus Jellyfin selbst (vor dem
   Löschen in `jellyfin_path` gemerkt), also ohne Path-Mapping-Probleme.
3. `MovieDelete`-Webhook räumt `movies` auf, `watch_events` bleibt bestehen.

Die Exclusion-Liste wirkt nur auf Radarr (Listen-Sync und Re-Add). Radarr kann
den Film nicht mehr automatisch neu holen, ohne die Exclusion zu entfernen.

### Letterboxd (`app/letterboxd.py`)

- Config: `LETTERBOXD_API_KEY`, `LETTERBOXD_API_SECRET`, `LETTERBOXD_USERNAME`,
  `LETTERBOXD_PASSWORD`.
- Auth: Password-Grant gegen `/auth/token`, Token + Ablauf in `meta` (1 h gültig).
  Refresh per `refresh_token`-Grant bei Ablauf oder 401 (einmal), **ohne**
  Bearer-Header (sonst 401), sonst Fehler.
- Requests mit HMAC-SHA256 signiert (Secret): Query `apikey`, `nonce` (UUID),
  `timestamp`, `signature` = HMAC über `METHOD \0 URL \0 Body`, Hex.
- Eigener, ehrlicher User-Agent (`Buddharr/<version>`).
- **Rate-Limit:** Cloudflare sperrt nach etwa 5 bis 6 Anfragen in kurzer Zeit für
  245 bis 300 s (HTTP 429, Fehler 1015). Deshalb: mindestens 2 bis 3 s Abstand,
  `Retry-After` immer beachten, Token und Film-ID cachen, Logins vermeiden.
- Film-ID: `GET /film/tmdb:<id>` (im Spike bestätigt), Ergebnis in `lb_film_id` cachen.
- Log: `POST /log-entries` mit Film-ID, `rating` (0.5–5.0), `diaryDate` =
  `watched_at`, `rewatch` = es existiert schon ein gesendeter Zyklus für dieselbe `tmdb_id`.
  Vorher `GET /film/{id}/me`: Hat der Film schon ein Rating oder Diary-Einträge,
  wird nichts überschrieben, `rewatch=true` gesetzt.
- Fehlerklassen:
  - Netzwerk/5xx/429 → Retry mit Backoff 1 min, 5 min, 30 min, 2 h, danach alle 6 h
  - Auth/Signatur abgelehnt (401/403 nach Refresh) → `failed` + **eine** Telegram-Meldung,
    kein Dauer-Retry (Hinweis auf gesperrten Key / geänderte API)
  - Rating übersprungen → `lb_status=skipped`, nichts gesendet (optional später
    `LETTERBOXD_LOG_UNRATED`)

## UI-Integration

Keine neue Seite, sondern Tabs in der bestehenden `index.html`, hinter dem
vorhandenen Login/API-Key: **Housekeeper | Trailer | Logbuch**. Der Trailer-Tab
ist die heutige Ansicht, unverändert.

**Tab Housekeeper**
- Filmliste mit Suche und Filter-Chips: Alle, Gesehen, Nicht gesehen, Rating offen,
  Nicht in Letterboxd, Retry/Fehler. Jeder Chip zeigt seine Anzahl.
- Spalten: Film (Jahr, Größe), Jellyfin (gesehen, Datum), Telegram (z. B. "In Karenz",
  "Wartet auf Rating"), Bewertung, Letterboxd-Status.
- Checkbox je Zeile und für alle sichtbaren. Aktionsleiste:
  - **In Letterboxd übertragen**, mit Wahl für Bewertung (vorhandene übernehmen oder
    ohne Bewertung) und Datum (aus Jellyfin, heute, eigenes). Gedacht auch fürs
    Nachtragen alter Filme. Läuft als Hintergrund-Job mit Drosselung (siehe Rate-Limit)
    und Fortschrittsanzeige wie die Trailer-Downloads.
  - **Aus Radarr löschen …**, mit Bestätigungsdialog (Titel, Gesamtgröße,
    Hinweis auf Exclusion-Liste und Jellyfin-Update).

**Tab Logbuch**
- Ein Eintrag pro Ereignis aus `event_log`, nach Tagen gruppiert, filterbar nach
  Quelle (Letterboxd, Telegram, Jellyfin, Radarr, Trailer).
- Zeigt Trailer-Ereignisse (heruntergeladen, YouTube-Fallback, Fehler) und alle
  Housekeeper-Ereignisse (Jellyfin-Erkennung, Telegram-Antworten, Letterboxd-Aufrufe
  mit HTTP-Status, Radarr-Löschungen).

**Endpunkte** (alle wie die bestehenden `/api/*` hinter Login oder `X-API-Key`):

| Endpunkt | Zweck |
|---|---|
| `GET /api/housekeeper/movies?filter=&q=` | Liste inkl. Zähler pro Filter |
| `POST /api/housekeeper/transfer` | `{ids, rating_mode, date_mode, date}`, startet den Übertragen-Job |
| `POST /api/housekeeper/delete` | `{ids}`, löscht über Radarr, Exclusion, Jellyfin-Update |
| `GET /api/log?source=&limit=&before=` | Logbuch |

Der Mock liegt als Artifact "Buddharr – Housekeeper (Mock)" vor. Er ist nur ein
Entwurf mit Beispieldaten.

## Spike-Ergebnis Letterboxd (Phase 0)

Mit den Client-Daten aus der Android-App geprüft:

| Test | Ergebnis |
|---|---|
| Signierter Aufruf ohne Login | 200, Key, Secret und Signatur gültig |
| Login (Password-Grant) | OK, Token 1 h gültig, Refresh-Token vorhanden |
| Refresh | 200, nur ohne Bearer-Header |
| Film-Lookup `GET /film/tmdb:<id>` | 200, liefert die Letterboxd-ID (`2a1m` für Matrix) |
| `GET /film/{id}/me` | liefert `relationship` (rating, watched, diaryEntries, …) |
| `POST /log-entries` mit Rating und `diaryDate` in der Vergangenheit | 200, Eintrag angelegt |
| `DELETE /log-entry/{id}` | 204 |

Noch ungetestet: Rating **ohne** `diaryDetails`, `rewatch: true` bei einem zweiten
Eintrag, das Verhalten von `/film/{id}/me` nach dem Löschen eines Eintrags.

## Konfiguration (neu)

```env
JELLYFIN_USER_ID=                 # oder JELLYFIN_USERNAME (wird aufgelöst)
WATCHED_GRACE_SECONDS=30
WATCHED_POLL_SECONDS=300
TELEGRAM_BOT_TOKEN=
TELEGRAM_CHAT_ID=
LETTERBOXD_API_KEY=
LETTERBOXD_API_SECRET=
LETTERBOXD_USERNAME=
LETTERBOXD_PASSWORD=
```

In `.env.example` und `docker-compose.example.yml` ergänzen. Der Housekeeper ist
fester Bestandteil und hat keinen Schalter: Er läuft, sobald Jellyfin und ein
Benutzer konfiguriert sind (`JELLYFIN_URL`, `JELLYFIN_API_KEY`,
`JELLYFIN_USERNAME` oder `JELLYFIN_USER_ID`), sonst bleibt er still und loggt den
Grund. Telegram und Letterboxd schalten ihre Schritte entsprechend zu, sobald ihre
Variablen gesetzt sind.
Fehlt nur Letterboxd, läuft der Rest ohne Rating-Upload (Rating wird lokal gespeichert).

## Phasen

Jede Phase ist für sich lauffähig. Kein Container-Neustart ohne vorherige Rückfrage,
nichts wird committet ohne Aufforderung.

**Phase 0: Spike Letterboxd. Erledigt.**
Wegwerf-Skripte im Scratchpad. Ergebnis siehe "Spike-Ergebnis Letterboxd". Der Key
funktioniert, Rating mit Datum in der Vergangenheit geht. Offen sind die drei dort
genannten Kleinigkeiten, die in Phase 4 mitgeprüft werden.

**Phase 1: Datenmodell, Logbuch-Grundlage, Jellyfin-Erkennung. Umgesetzt.**
`WatchEvent`, `EventLog` mit `log_event()`, die neuen `movies`-Spalten, `jellyfin.py`
(User-Status, Played-Liste), `housekeeper.observe()`, Polling-Loop, Webhook-Route.
Noch ohne Telegram: Zyklen erscheinen in der DB und im Logbuch-Table.
Tests: `tests/test_housekeeper.py` (Wegwerf-Container, siehe unten). Zusätzlich
`GET /api/housekeeper/cycles` und `GET /api/log` zum Nachsehen.
Das Jellyfin-Webhook-Plugin ist optional (Generic Destination, Event "User Data
Saved", URL `…/webhook/jellyfin/<API_KEY>`, Template
`{"ItemId": "{{ItemId}}", "UserId": "{{UserId}}"}`); Variablennamen vor dem
Einrichten im Plugin prüfen.
Prüfen mit echtem Jellyfin: Verhalten von `LastPlayedDate`/`PlayCount` beim manuellen
Gesehen-Markieren, Reset-Innerhalb-der-Karenz.

**Phase 2: Telegram. Umgesetzt (Löschen ist noch ein Dry-Run).**
`telegram.py`, Long-Polling, Rating-Nachricht mit Buttons, Callback-Handler
mit State-Checks, Chat-ID-Filter. Löschfrage vorerst ohne echte Löschung (Dry-Run-Text).

**Phase 3: Löschen. Umgesetzt.**
`radarr.delete_movie()`, Zwei-Stufen-Bestätigung, Jellyfin-Library-Update,
Fehlerpfade. Erst gegen einen Testfilm.
Zusätzliche Sicherungen: Vor dem Löschen muss die TMDB-ID des Radarr-Films zu der des
gesehenen Films passen (sonst Abbruch); ein Film, den Radarr nicht mehr kennt, gilt als
gelöscht. Das Löschen läuft außerhalb des gemeinsamen Locks (Zwischenzustand
`deleting` gegen Doppelklick, Aufräumen nach einem Absturz durch
`recover_stuck_deletes`). Nach dem Löschen wird die Exclusion-Liste
(`GET /api/v3/exclusions`) geprüft, weil der Parametername zwischen Radarr-Versionen
variiert; fehlt der Eintrag, meldet Buddharr das in Telegram und im Logbuch. Radarr
7.0.3 (deine Version) hat den Endpunkt; der Parameter `addImportExclusion` selbst ist
dort noch ungeprüft.

**Phase 4: Letterboxd-Client + Retry-Queue. (erledigt)**
`app/letterboxd.py` (Signatur, Token, Drosselung, Fehlerklassen) und `app/lbsync.py`
(Queue im Tick-Loop: 1 Eintrag pro Tick, Backoff 60 s / 5 min / 30 min / 2 h / 6 h,
429 wartet `Retry-After` ohne Versuchszähler, Zugangsfehler nach 3 Versuchen und
unzulässige Anfragen sofort `failed` mit Telegram-Hinweis). Tests: 80 grün.
Offen: ein Live-Lauf gegen Letterboxd mit echtem Rating (Rewatch-Flag, Rating ohne
Tagebuchdatum), der Spike-Lauf dazu hat kein Log geliefert.

**Phase 5: UI. (erledigt)** Umsetzung: `app/hkapi.py` (`/api/housekeeper/movies|queue|transfer|retry-failed|delete`), Tabs in `index.html`, Trailer-Ereignisse im Logbuch. Die Übertragung stellt nur in die Warteschlange (1 Film je Tick), der Fortschritt kommt aus `/queue`. Der ursprüngliche Plan:
Tabs Housekeeper / Trailer / Logbuch, die `/api/housekeeper/*`- und `/api/log`-Endpunkte,
Übertragen-Job mit Fortschritt, Bestätigungsdialog. `trailer.py` schreibt seine
Ereignisse ins Logbuch. Der Housekeeper-Tab darf auch früher entstehen, sobald
Phase 1 Daten liefert.

**Phase 6: Doku. (erledigt)**
README-Abschnitt (nur Text, keine neuen Screenshots), `.env.example`,
Compose-Beispiel.

## Tests

Es gibt noch keine Tests. Für die Teile mit Logik kleine pytest-Tests mit Fakes für
`requests`: Zustandsübergänge inkl. alter Callbacks, Zyklus-Erkennung
(Reset in der Karenz, Rewatch), Letterboxd-Signatur und Backoff, Callback-Parsing.
Ausführen per `docker run --rm` (Wegwerf-Container), nicht im laufenden Dienst:

```bash
docker run --rm -e PYTHONDONTWRITEBYTECODE=1 -v "$PWD":/src:ro -w /src python:3.13-slim \
  sh -c "pip install -q sqlalchemy requests pytest && python -m pytest -q -p no:cacheprovider tests"
```

## Risiken

- **Letterboxd inoffiziell:** kann jederzeit brechen oder den Key sperren. Deshalb
  eigenes Modul, kein Blockieren des restlichen Flows, Meldung bei Dauerfehler.
- **Unwiderrufliches Löschen:** Chat-ID-Filter, State-Checks, zweistufige
  Bestätigung. Titel, Jahr und Dateigröße stehen in der Bestätigung.
- **Jellyfin-Semantik:** ob "als gesehen markieren" `LastPlayedDate` setzt und wie
  `UserDataSaved` aussieht, wird in Phase 1 an der echten Instanz geprüft. Die
  Zyklus-Erkennung darf nicht allein davon abhängen (Fallback: Übergang
  ungesehen → gesehen im Polling).
- **Passwort in `.env`:** Letterboxd-Passwort liegt im Klartext in der Umgebung,
  wie die anderen Keys. Token landet in der SQLite-DB unter `/data`.
- **Webhook-Plugin:** Wenn nicht installiert, läuft der Flow nur mit Polling
  (bis zu `WATCHED_POLL_SECONDS` Verzögerung zusätzlich zur Karenz).

## Offene Kleinigkeiten (mit Default)

- Rating übersprungen: kein Letterboxd-Eintrag (Default).
- Logbuch-Aufbewahrung: 90 Tage (Default).
- Die Telegram-Nachricht nennt die Dateigröße aus Radarr (`movieFile.size`).
