# Migration: TrailerBuddharr → Buddharr

Das Repo ist umbenannt (Code, README, Beispiel-Dateien). Was **außerhalb** des Repos
angepasst werden muss, steht hier. Die Reihenfolge ist wichtig: erst stoppen und
sichern, dann umbenennen, dann starten.

## Stand

| Schritt | Stand |
|---|---|
| `/docker/privatkopie/compose.yml` (Service, Container, Image, Build-Kontext, `ROOT_PATH`, Datenpfad, Traefik-Labels) | **erledigt** |
| Projektordner `trailerbuddharr` → `buddharr` | **erledigt** |
| Alten Container stoppen, Datenordner umbenennen, neu bauen und starten | **erledigt** (`/docker/privatkopie/migrate-buddharr.sh`) |
| Radarr-Webhook-URL | **erledigt** (Test liefert 200 auf `/buddharr/webhook/…`) |
| Sonarr-Webhook | **erledigt** (neu angelegt, Test liefert 200) |
| Homepage-Eintrag | **offen**, nicht geprüft (Abschnitt 7) |
| GitHub-Repo umbenennen, `origin` anpassen | **erledigt** (`origin` ist `git@github.com:foorschtbar/buddharr.git`, `master` gepusht) |

Aufräumen steht noch aus (Abschnitt 9): altes Image und `data/trailerbuddharr.bak`.

Das Skript `/docker/privatkopie/migrate-buddharr.sh` (schon ausgeführt) hat zuerst
geprüft, ob alles passt, den alten Container gestoppt, `data/trailerbuddharr.bak`
angelegt, den Datenordner umbenannt, `buddharr` gebaut und gestartet und den alten
Container entfernt. Damit sind die Abschnitte 1, 2, 3, 4, 5 und 6 unten erledigt.
Offen bleibt nur die Homepage (7), danach die Kontrolle (8) und das Aufräumen (9).

Namen im Überblick:

| Was | Alt | Neu |
|---|---|---|
| Projekt / UI-Titel | TrailerBuddharr | Buddharr |
| GitHub-Repo | `foorschtbar/trailerbuddharr` | `foorschtbar/buddharr` |
| Compose-Service | `trailerbuddharr` | `buddharr` |
| Container (live) | `privatkopie-trailerbuddharr` | `privatkopie-buddharr` |
| Build-Kontext (live) | `./trailerbuddharr` | `./buddharr` |
| Datenordner (live) | `./data/trailerbuddharr` | `./data/buddharr` |
| URL-Pfad (`ROOT_PATH`) | `/trailerbuddharr` | `/buddharr` |
| Image (nur Beispiel-Compose) | `ghcr.io/foorschtbar/trailerbuddharr` | `ghcr.io/foorschtbar/buddharr` |
| `.env`-Variable (nur Beispiel) | `TRAILERBUDDHARR_API_KEY` | `BUDDHARR_API_KEY` |
| Session-Cookie | `tb_session` | `buddharr_session` |

**Bewusst unverändert:** die Datenbankdatei `/data/trailers.db` (rein intern, eine
Umbenennung brächte nur Risiko), die Container-Variable `API_KEY` und alle
Trailer-Dateien neben den Filmen (`<film>-trailer.mkv`).

## Ablauf

### 0. Voraussetzungen

- Alle Befehle unten laufen in `/docker/privatkopie`, wenn nichts anderes steht.
- Es gibt einen kurzen Ausfall, in dem Radarr- und Sonarr-Webhooks ins Leere laufen.
  Das ist unkritisch: Der nächste Sync (alle `SYNC_INTERVAL_HOURS`) holt Verpasstes nach.

### 1. Stoppen und sichern

```bash
docker compose stop trailerbuddharr
docker compose rm -f trailerbuddharr
cp -a data/trailerbuddharr data/trailerbuddharr.bak
```

Die SQLite-Datei liegt in `data/trailerbuddharr/`. Erst nach dem Stoppen kopieren,
damit die Sicherung konsistent ist.

### 2. Ordner umbenennen

```bash
mv trailerbuddharr buddharr
mv data/trailerbuddharr data/buddharr
```

`data/trailerbuddharr.bak` bleibt als Sicherung liegen.

### 3. GitHub-Repo umbenennen

```bash
cd /docker/privatkopie/buddharr
gh repo rename buddharr
git remote set-url origin git@github.com:foorschtbar/buddharr.git
git remote -v
```

GitHub leitet Web und Git vom alten Namen weiter. Die Workflow-Datei braucht keine
Änderung: Der Image-Name kommt aus `github.repository`. Der nächste Push nach `master`
baut `ghcr.io/foorschtbar/buddharr`.

> Das ist für deine Live-Instanz nur relevant, wenn du später das GHCR-Image statt
> des lokalen Builds nutzen willst. Dann im GitHub-Paket `buddharr` die Sichtbarkeit
> auf *public* stellen, falls du ohne Login ziehst. Das alte Paket `trailerbuddharr`
> kannst du unter Packages löschen.

### 4. `compose.yml` anpassen

Datei: `/docker/privatkopie/compose.yml`, Abschnitt `trailerbuddharr:`.

```yaml
  buddharr:                                   # war: trailerbuddharr
    build:
      context: ./buddharr                     # war: ./trailerbuddharr
    image: privatkopie-buddharr:latest        # war: privatkopie-trailerbuddharr:latest
    container_name: privatkopie-buddharr      # war: privatkopie-trailerbuddharr
    environment:
      # ...
      - ROOT_PATH=/buddharr                   # war: /trailerbuddharr
    volumes:
      - ./data/buddharr:/data                 # war: ./data/trailerbuddharr
    labels:
      - com.centurylinklabs.watchtower.enable=true
      - traefik.enable=true
      - traefik.http.routers.buddharr.rule=Host(`privatkopie.netzzzwerk.de`) && PathPrefix(`/buddharr`)
      - traefik.http.routers.buddharr.entrypoints=https
      - traefik.http.routers.buddharr.tls.certresolver=hetzner
      - traefik.http.routers.buddharr.tls.domains[0].main=netzzzwerk.de
      - traefik.http.routers.buddharr.tls.domains[0].sans=*.netzzzwerk.de
      - traefik.http.services.buddharr.loadbalancer.server.port=8080
```

Router- und Service-Namen müssen in **allen** Labels gleich umbenannt werden.
Die Werte (Keys, Passwörter, Radarr-/Sonarr-/Jellyfin-URLs) bleiben wie sie sind.
`API_KEY` heißt im Container weiter so.

Kommentare in der Datei, die "TrailerBuddharr" nennen, kannst du mit anpassen
(rein kosmetisch).

### 5. Neu bauen und starten

```bash
docker compose up -d --build buddharr
docker logs -f privatkopie-buddharr
```

Beim Start sollte kein Fehler zur Datenbank kommen. Falls doch: Datenordner prüfen
(`ls data/buddharr`), Rechte müssen zu `1000:1000` passen.

### 6. Radarr und Sonarr: Webhook-URL

Der Container-Name ist der Hostname, die alte URL läuft ins Leere.

- Radarr: *Settings → Connect →* dein Webhook-Eintrag
- Sonarr: *Settings → Connect →* dein Webhook-Eintrag

Neue URL, Key und Pfad bleiben gleich:

```text
http://privatkopie-buddharr:8080/webhook/<DEIN_API_KEY>
```

Statt des Keys im Pfad geht auch der Header `X-API-Key` (URL
`http://privatkopie-buddharr:8080/webhook`, unter *Headers* den Key eintragen), dann
steht er nicht in den Proxy-Logs.

Mit **Test** prüfen: Antwort ist `200 {"ok": true}`. Die Verbindung selbst kannst du
bei Gelegenheit in "Buddharr" umbenennen, das ist kosmetisch.

### 7. Homepage

Datei: `/docker/homepage/data/config/services.yaml`, Eintrag `TrailerBuddharr`.

```yaml
    - Buddharr:                                              # war: TrailerBuddharr
        icon: https://privatkopie.netzzzwerk.de/buddharr/icon.png
        href: https://privatkopie.netzzzwerk.de/buddharr
        siteMonitor: https://privatkopie.netzzzwerk.de/buddharr/health
        container: privatkopie-buddharr                      # war: privatkopie-trailerbuddharr
        server: my-docker
        widget:
          type: customapi
          url: https://privatkopie.netzzzwerk.de/buddharr/api/stats
          # headers / mappings unverändert
```

Der `X-API-Key` bleibt derselbe.

### 8. Prüfen

- `https://privatkopie.netzzzwerk.de/buddharr/health` → `{"status":"ok"}`
- WebUI öffnen, **einmal neu einloggen** (der Cookie heißt jetzt anders).
- Im UI: Titel "Buddharr", Filmliste vorhanden (Daten aus der DB).
- Radarr-Webhook *Test* → ok, Sonarr-Webhook *Test* → ok.
- Homepage-Kachel zeigt wieder Zahlen.
- Logs ohne `WARNING`/`ERROR` zur Datenbank oder zum Pfad.

### 9. Aufräumen (nach ein paar Tagen)

```bash
docker image rm privatkopie-trailerbuddharr:latest
rm -rf data/trailerbuddharr.bak
```

## Alte Lesezeichen und weitere Stellen

- Lesezeichen und Verknüpfungen auf `…/trailerbuddharr` funktionieren nicht mehr,
  der neue Pfad ist `…/buddharr`.
- `homepage-services.yaml` im Repo ist nur ein Beispiel und wurde schon angepasst.
- Die README-Screenshots (`.github/screenshot-housekeeper.png`, `.github/screenshot-trailer.png`)
  zeigen die neue Oberfläche mit Demo-Daten, der alte `screenshot.png` ist entfernt.
- Das README zeigt das neue Banner `.github/buddharr.png` (mit Schriftzug
  "Buddharr"), das alte `.github/trailerbuddharr.png` ist entfernt.
- Das runde App-Icon `app/icon.png` (UI-Kopf, Favicon, Homepage-Kachel) ist noch das
  alte 128×128-Abzeichen. Es enthält keinen Namen, muss also nicht ersetzt werden.

## Zurückrollen

Solange `data/trailerbuddharr.bak` und der alte Compose-Stand vorhanden sind:

```bash
docker compose stop buddharr && docker compose rm -f buddharr
mv buddharr trailerbuddharr
mv data/buddharr data/trailerbuddharr
# compose.yml auf den alten Stand zurück, dann:
docker compose up -d --build trailerbuddharr
```

Dazu Radarr-/Sonarr-Webhook und Homepage zurückstellen. Das alte Verhalten
(Pfad `/trailerbuddharr`) kommt dann komplett wieder.
