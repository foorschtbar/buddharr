import base64
import hashlib
import hmac
import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Optional

import secrets

import requests
from pydantic import BaseModel
from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
)
from sqlalchemy import func, select
from fastapi.templating import Jinja2Templates

from datetime import datetime

from . import download, eventlog, hkapi, housekeeper, jellyfin, radarr, sonarr, tgflow
from .database import Base, SessionLocal, engine
from .models import Meta, Movie, WatchEvent
from .trailer import configured_language, language_candidates, process_movie

# uvicorn only configures its own loggers, not the root logger, so our
# "app.*" loggers would be silent without this.
logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(levelname)s:%(name)s: %(message)s",
)
logger = logging.getLogger("app.main")

Base.metadata.create_all(bind=engine)


def _ensure_schema():
    """Tiny additive migration - create_all() does not add new columns."""
    with engine.begin() as conn:
        existing = {
            row[1]
            for row in conn.exec_driver_sql("PRAGMA table_info(movies)")
        }

        # radarr_movie_id -> arr_id: the column now holds either a Radarr
        # movie id or a Sonarr series id, told apart by the new "kind".
        if "radarr_movie_id" in existing and "arr_id" not in existing:
            conn.exec_driver_sql(
                "ALTER TABLE movies RENAME COLUMN radarr_movie_id TO arr_id"
            )
            logger.info("Renamed movies.radarr_movie_id -> arr_id")
            existing.discard("radarr_movie_id")
            existing.add("arr_id")

        if "kind" not in existing:
            conn.exec_driver_sql(
                "ALTER TABLE movies ADD COLUMN kind TEXT"
            )
            conn.exec_driver_sql(
                "UPDATE movies SET kind='movie' WHERE kind IS NULL"
            )
            logger.info("Added movies.kind column (defaulted to 'movie')")
            existing.add("kind")

        # The old global-unique index on the arr id must go: a Radarr movie
        # and a Sonarr series may share the same numeric id. Uniqueness is
        # now scoped to (kind, arr_id).
        indexes = {
            row[1]
            for row in conn.exec_driver_sql("PRAGMA index_list(movies)")
        }
        if "ix_movies_radarr_movie_id" in indexes:
            conn.exec_driver_sql("DROP INDEX ix_movies_radarr_movie_id")
            logger.info("Dropped legacy unique index ix_movies_radarr_movie_id")
        conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_movies_arr_id ON movies(arr_id)"
        )
        conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_movies_kind ON movies(kind)"
        )
        conn.exec_driver_sql(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_movies_kind_arr_id "
            "ON movies(kind, arr_id)"
        )

        for column in ("trailer_file", "download_error", "trailer_source"):
            if column not in existing:
                conn.exec_driver_sql(
                    f"ALTER TABLE movies ADD COLUMN {column} TEXT"
                )
                logger.info("Added movies.%s column", column)

        for column in ("radarr_file_added", "release_date"):
            if column not in existing:
                conn.exec_driver_sql(
                    f"ALTER TABLE movies ADD COLUMN {column} DATETIME"
                )
                logger.info("Added movies.%s column", column)

        if "tvdb_id" not in existing:
            conn.exec_driver_sql("ALTER TABLE movies ADD COLUMN tvdb_id INTEGER")
            conn.exec_driver_sql(
                "CREATE INDEX IF NOT EXISTS ix_movies_tvdb_id ON movies(tvdb_id)"
            )
            logger.info("Added movies.tvdb_id column")

        if "trailer_size" not in existing:
            conn.exec_driver_sql(
                "ALTER TABLE movies ADD COLUMN trailer_size INTEGER"
            )
            logger.info("Added movies.trailer_size column")

        # Housekeeper: Jellyfin watch state per movie.
        for column, ddl in (
            ("jf_item_id", "TEXT"),
            ("jf_played", "BOOLEAN"),
            ("jf_last_played", "DATETIME"),
        ):
            if column not in existing:
                conn.exec_driver_sql(f"ALTER TABLE movies ADD COLUMN {column} {ddl}")
                logger.info("Added movies.%s column", column)

        # Housekeeper: optional Letterboxd extras on a cycle.
        have = {
            row[1] for row in conn.exec_driver_sql("PRAGMA table_info(watch_events)")
        }
        for column, ddl in (
            ("lb_like", "BOOLEAN"), ("lb_review", "TEXT"), ("lb_tags", "TEXT"),
            ("tg_text", "TEXT"), ("lb_no_date", "BOOLEAN"),
            ("lb_date", "DATETIME"), ("tg_path", "TEXT"),
        ):
            if have and column not in have:
                conn.exec_driver_sql(f"ALTER TABLE watch_events ADD COLUMN {column} {ddl}")
                logger.info("Added watch_events.%s column", column)

        # search -> download vocabulary: old statuses become downloaded /
        # error, and any job left mid-run goes back to pending.
        conn.exec_driver_sql(
            "UPDATE movies SET status='downloaded' "
            "WHERE status='found' AND trailer_file IS NOT NULL"
        )
        conn.exec_driver_sql(
            "UPDATE movies SET status='error' "
            "WHERE status='found' AND trailer_file IS NULL"
        )
        conn.exec_driver_sql(
            "UPDATE movies SET status='pending' "
            "WHERE status IN ('searching', 'downloading')"
        )


_ensure_schema()

ROOT_PATH = os.environ.get("ROOT_PATH", "/buddharr").rstrip("/")
API_KEY = os.environ.get("API_KEY", "").strip()
LOGIN_USERNAME = os.environ.get("WEBUI_USERNAME", "").strip()
LOGIN_PASSWORD = os.environ.get("WEBUI_PASSWORD", "")
LOGIN_ENABLED = bool(LOGIN_USERNAME or LOGIN_PASSWORD)

# A fixed SESSION_SECRET keeps logins valid across restarts; without one a
# random per-process secret is used (everyone is logged out on restart).
SESSION_SECRET = (
    os.environ.get("SESSION_SECRET", "").strip() or secrets.token_hex(32)
)
SESSION_COOKIE = "buddharr_session"
SESSION_TTL = 30 * 24 * 3600  # 30 days

# Periodically pull the movie list from Radarr (a safety net on top of the
# webhook). Hours between runs; 0 disables the scheduler.
try:
    SYNC_INTERVAL_HOURS = float(os.environ.get("SYNC_INTERVAL_HOURS", "24"))
except ValueError:
    SYNC_INTERVAL_HOURS = 24.0

app = FastAPI(
    title="Buddharr",
    root_path=ROOT_PATH,
)

templates = Jinja2Templates(directory="/app/app/templates")


def _ui_version() -> str:
    """Fingerprint of the page template: an open browser tab compares it with
    the server's to notice that a new UI was deployed."""
    try:
        data = (Path(__file__).parent / "templates" / "index.html").read_bytes()
    except OSError:
        return ""
    return hashlib.sha1(data).hexdigest()[:10]


UI_VERSION = _ui_version()


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def make_session_token() -> str:
    payload = json.dumps({"exp": int(time.time()) + SESSION_TTL}).encode()
    sig = hmac.new(SESSION_SECRET.encode(), payload, hashlib.sha256).digest()
    return f"{_b64(payload)}.{_b64(sig)}"


def session_token_valid(token: str) -> bool:
    try:
        payload_b64, sig_b64 = token.split(".", 1)
        payload = _unb64(payload_b64)
        expected = hmac.new(
            SESSION_SECRET.encode(), payload, hashlib.sha256
        ).digest()
        if not hmac.compare_digest(_unb64(sig_b64), expected):
            return False
        return json.loads(payload).get("exp", 0) > time.time()
    except Exception:
        return False


def _valid_api_key(request: Request) -> bool:
    if not API_KEY:
        return False
    supplied = request.headers.get("X-API-Key", "")
    return bool(supplied) and secrets.compare_digest(supplied, API_KEY)


def _valid_session(request: Request) -> bool:
    token = request.cookies.get(SESSION_COOKIE, "")
    return bool(token) and session_token_valid(token)


def is_authenticated(request: Request) -> bool:
    """A request is allowed if login is not configured, or it carries a
    valid API key (machine clients) or a valid session cookie (browser)."""
    if not LOGIN_ENABLED and not API_KEY:
        return True
    return _valid_api_key(request) or _valid_session(request)


def _is_https(request: Request) -> bool:
    return (
        request.url.scheme == "https"
        or request.headers.get("x-forwarded-proto", "").split(",")[0].strip() == "https"
    )


def _set_session_cookie(response, request: Request):
    response.set_cookie(
        SESSION_COOKIE,
        make_session_token(),
        max_age=SESSION_TTL,
        httponly=True,
        samesite="lax",
        secure=_is_https(request),
        path=ROOT_PATH or "/",
    )


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    path = request.url.path

    # /api/* needs a valid API key or session; the Radarr webhook carries
    # its key in the URL path and /login, /logout, /health stay open.
    if path.startswith(f"{ROOT_PATH}/api/") and not is_authenticated(request):
        return JSONResponse({"detail": "Authentication required"}, status_code=401)

    return await call_next(request)


def movie_file_to_nfo(path: Optional[str]):
    if not path:
        return None
    return str(Path(path).with_suffix(".nfo"))


def _last_download(db):
    """Timestamp of the most recent download attempt, ISO string or None."""
    value = db.scalar(select(func.max(Movie.last_search)))
    return value.isoformat(timespec="seconds") if value else None


def _get_meta(db, key):
    return db.scalar(select(Meta.value).where(Meta.key == key))


def _set_meta(db, key, value):
    row = db.get(Meta, key)
    if row:
        row.value = value
    else:
        db.add(Meta(key=key, value=value))


# --- background trailer-download job --------------------------------------
# Downloads take a while, so they run on a single background worker; the
# WebUI polls /api/progress until the job is done.

_job_lock = threading.Lock()
_job_executor = ThreadPoolExecutor(max_workers=1)
_job = {
    "running": False,
    "kind": None,
    "total": 0,
    "done": 0,
    "downloaded": 0,
    "current": None,
    "cancelled": False,
}


def _run_download_job(movie_ids: list[int]):
    db = SessionLocal()
    try:
        movies = db.scalars(select(Movie).where(Movie.id.in_(movie_ids))).all()
        _job["total"] = len(movies)
        for movie in movies:
            if _job["cancelled"]:
                logger.info("Download job cancelled after %d/%d", _job["done"], _job["total"])
                break
            _job["current"] = movie.title
            if process_movie(db, movie):
                _job["downloaded"] += 1
            _job["done"] += 1
    except Exception:
        logger.exception("Download job crashed")
    finally:
        db.close()
        _job["current"] = None
        _job["running"] = False


def _start_download_job(kind: str, movie_ids: list[int]):
    movie_ids = list(movie_ids)
    with _job_lock:
        if _job["running"]:
            raise HTTPException(status_code=409, detail="A download is already running")
        _job.update(
            running=True, kind=kind, total=len(movie_ids),
            done=0, downloaded=0, current=None, cancelled=False,
        )
    if not movie_ids:
        _job["running"] = False
        return {"started": False, "total": 0}
    _job_executor.submit(_run_download_job, movie_ids)
    return {"started": True, "total": len(movie_ids)}


@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request):
    if not LOGIN_ENABLED or _valid_session(request):
        return RedirectResponse(f"{ROOT_PATH}/", status_code=303)
    return templates.TemplateResponse(
        request, "login.html", {"root_path": ROOT_PATH, "error": None}
    )


@app.post("/login")
def login_submit(
    request: Request,
    username: str = Form(""),
    password: str = Form(""),
):
    if not LOGIN_ENABLED:
        return RedirectResponse(f"{ROOT_PATH}/", status_code=303)

    ok = secrets.compare_digest(username, LOGIN_USERNAME) and secrets.compare_digest(
        password, LOGIN_PASSWORD
    )
    if not ok:
        logger.warning("Failed login for username=%r", username)
        resp = templates.TemplateResponse(
            request,
            "login.html",
            {"root_path": ROOT_PATH, "error": "Wrong username or password"},
            status_code=401,
        )
        return resp

    resp = RedirectResponse(f"{ROOT_PATH}/", status_code=303)
    _set_session_cookie(resp, request)
    return resp


@app.post("/logout")
def logout(request: Request):
    resp = RedirectResponse(f"{ROOT_PATH}/login", status_code=303)
    resp.delete_cookie(SESSION_COOKIE, path=ROOT_PATH or "/")
    return resp


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    if not is_authenticated(request):
        if LOGIN_ENABLED:
            return RedirectResponse(f"{ROOT_PATH}/login", status_code=303)
        # An API key is configured but no WebUI login is - the browser has
        # no way to authenticate, so refuse rather than serve the UI (and
        # the whole movie list) unprotected.
        return HTMLResponse(
            "<h1>403 Forbidden</h1><p>This instance has an API key set but "
            "no WebUI login. Set WEBUI_USERNAME / WEBUI_PASSWORD to use "
            "the web interface.</p>",
            status_code=403,
        )

    db = SessionLocal()
    movies = db.scalars(select(Movie).order_by(Movie.title)).all()
    last_sync = _get_meta(db, "last_sync")

    # Backfill trailer sizes for rows downloaded before the column existed.
    dirty = False
    for m in movies:
        if m.trailer_file and m.trailer_size is None:
            size = download.file_size(m.trailer_file)
            if size is not None:
                m.trailer_size = size
                dirty = True
    if dirty:
        db.commit()

    db.close()
    primary, fallback = language_candidates()
    lang_codes = primary if primary == fallback else f"{primary} / {fallback}"
    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "movies": movies,
            "last_sync": last_sync,
            "auth_configured": LOGIN_ENABLED,
            "radarr_configured": radarr.radarr_configured(),
            "sonarr_configured": sonarr.sonarr_configured(),
            "root_path": ROOT_PATH,
            "ui_version": UI_VERSION,
            "trailer_language": configured_language(),
            "trailer_language_codes": lang_codes,
        },
    )


def _status_count(db, value):
    return db.scalar(
        select(func.count(Movie.id)).where(Movie.status == value)
    ) or 0


@app.get("/api/stats")
def stats(request: Request):
    db = SessionLocal()

    total = db.scalar(select(func.count(Movie.id))) or 0
    downloaded = db.scalar(
        select(func.count(Movie.id)).where(Movie.trailer_file.is_not(None))
    ) or 0
    downloading = _status_count(db, "downloading")
    movies = db.scalar(
        select(func.count(Movie.id)).where(Movie.kind == "movie")
    ) or 0
    series = db.scalar(
        select(func.count(Movie.id)).where(Movie.kind == "series")
    ) or 0

    result = {
        "service": "Buddharr",
        "language": os.environ.get("TRAILER_LANGUAGE", "en-US"),
        "total_movies": total,
        "movies": movies,
        "series": series,
        "downloaded": downloaded,
        "downloading": downloading,
        "no_trailer": max(total - downloaded, 0),
        "pending": _status_count(db, "pending"),
        "not_found": _status_count(db, "not_found"),
        "errors": _status_count(db, "error"),
        "running": _job["running"] or downloading > 0,
        "last_download": _last_download(db),
        "last_sync": _get_meta(db, "last_sync"),
    }

    db.close()
    return result


@app.get("/api/status")
def status():
    db = SessionLocal()
    downloading = _status_count(db, "downloading")
    last_download = _last_download(db)
    db.close()

    return {
        "service": "Buddharr",
        "status": "running",
        "job_running": _job["running"] or downloading > 0,
        "language": os.environ.get("TRAILER_LANGUAGE", "en-US"),
        "last_download": last_download,
    }


@app.get("/api/progress")
def progress():
    return dict(_job)


@app.post("/api/download/cancel")
def cancel_download():
    """Stop the running job after the current movie finishes."""
    if _job["running"]:
        _job["cancelled"] = True
    return {"cancelled": _job["running"]}


@app.post("/api/movies/{movie_id}/download")
def download_movie(movie_id: int):
    db = SessionLocal()
    exists = db.scalar(select(Movie.id).where(Movie.id == movie_id))
    db.close()
    if not exists:
        raise HTTPException(status_code=404, detail="Movie not found")
    return _start_download_job("movie", [movie_id])


@app.post("/api/movies/{movie_id}/reset")
def reset_movie(movie_id: int):
    """Delete the movie's trailer (local file + recorded result) and set it
    back to ``pending`` so it can be searched again."""
    db = SessionLocal()
    movie = db.get(Movie, movie_id)
    if not movie:
        db.close()
        raise HTTPException(status_code=404, detail="Movie not found")

    file_removed = download.delete_trailer(
        movie.movie_path, movie.trailer_file, is_series=movie.kind == "series"
    )

    movie.status = "pending"
    movie.youtube_id = None
    movie.youtube_name = None
    movie.youtube_url = None
    movie.language = None
    movie.official = None
    movie.trailer_source = None
    movie.trailer_file = None
    movie.trailer_size = None
    movie.download_error = None
    movie.error = None
    movie.last_search = None
    db.commit()
    db.close()

    logger.info("Reset movie id=%s (file_removed=%s)", movie_id, file_removed)
    return {"reset": True, "file_removed": file_removed}


class BulkDownloadRequest(BaseModel):
    ids: list[int]


@app.post("/api/movies/download")
def download_selected(req: BulkDownloadRequest):
    return _start_download_job("selected", req.ids)


@app.post("/api/download-all")
def download_all():
    db = SessionLocal()
    ids = list(
        db.scalars(
            select(Movie.id).where(
                Movie.status.in_(["pending", "not_found", "error"])
            )
        )
    )
    db.close()
    return _start_download_job("all", ids)


_sync_lock = threading.Lock()


def _run_sync() -> dict:
    """Import every movie Radarr has a file for and drop movies Radarr no
    longer has. Does not download trailers - use "download all" after.
    Raises on Radarr transport errors; callers translate to HTTP status."""
    with _sync_lock:
        remote_movies = radarr.list_movies()
        remote_ids = {m["id"] for m in remote_movies if m.get("id")}

        db = SessionLocal()
        try:
            return _apply_sync(db, remote_movies, remote_ids)
        finally:
            db.close()


@app.post("/api/sync")
def sync_radarr():
    if not radarr.radarr_configured():
        raise HTTPException(
            status_code=503,
            detail="Radarr is not configured (RADARR_URL / RADARR_API_KEY)",
        )
    try:
        return _run_sync()
    except requests.RequestException as exc:
        logger.error("Radarr sync failed: %s", exc)
        raise HTTPException(status_code=502, detail=f"Radarr request failed: {exc}")


def _apply_sync(db, remote_movies, remote_ids) -> dict:
    pruned = 0
    known = db.scalars(
        select(Movie).where(Movie.kind == "movie")
    ).all()
    for movie in known:
        if movie.arr_id not in remote_ids:
            db.delete(movie)
            pruned += 1
    if pruned:
        db.commit()

    added = 0
    updated = 0
    for m in remote_movies:
        if not m.get("hasFile") or not m.get("id"):
            continue

        path = (m.get("movieFile") or {}).get("path")
        file_added = radarr.parse_radarr_date(
            (m.get("movieFile") or {}).get("dateAdded")
        )
        release = radarr.parse_radarr_date(
            m.get("digitalRelease")
            or m.get("physicalRelease")
            or m.get("inCinemas")
        )
        movie = db.scalar(
            select(Movie).where(
                Movie.kind == "movie", Movie.arr_id == m["id"]
            )
        )

        if not movie:
            db.add(
                Movie(
                    kind="movie",
                    arr_id=m["id"],
                    tmdb_id=m.get("tmdbId"),
                    title=m.get("title") or "Unknown",
                    year=m.get("year"),
                    status="pending",
                    movie_path=path,
                    nfo_path=movie_file_to_nfo(path),
                    radarr_file_added=file_added,
                    release_date=release,
                )
            )
            added += 1
            continue

        changed = False
        if m.get("title") and movie.title != m["title"]:
            movie.title = m["title"]
            changed = True
        if m.get("year") and movie.year != m["year"]:
            movie.year = m["year"]
            changed = True
        if m.get("tmdbId") and not movie.tmdb_id:
            movie.tmdb_id = m["tmdbId"]
            changed = True
        if path and movie.movie_path != path:
            movie.movie_path = path
            movie.nfo_path = movie_file_to_nfo(path)
            changed = True
        if file_added and movie.radarr_file_added != file_added:
            movie.radarr_file_added = file_added
            changed = True
        if release and movie.release_date != release:
            movie.release_date = release
            changed = True
        if changed:
            updated += 1

    _set_meta(db, "last_sync", datetime.utcnow().isoformat(timespec="seconds"))
    db.commit()

    logger.info(
        "Radarr sync: added=%d updated=%d pruned=%d (radarr_total=%d)",
        added, updated, pruned, len(remote_movies),
    )
    return {
        "added": added,
        "updated": updated,
        "pruned": pruned,
        "radarr_total": len(remote_movies),
    }


def _run_sync_sonarr() -> dict:
    """Import every series Sonarr has episode files for and drop series
    Sonarr no longer has. Does not download trailers - use "download all"
    after. Raises on Sonarr transport errors."""
    with _sync_lock:
        remote_series = sonarr.list_series()
        remote_ids = {s["id"] for s in remote_series if s.get("id")}

        db = SessionLocal()
        try:
            return _apply_sync_series(db, remote_series, remote_ids)
        finally:
            db.close()


@app.post("/api/sync/sonarr")
def sync_sonarr():
    if not sonarr.sonarr_configured():
        raise HTTPException(
            status_code=503,
            detail="Sonarr is not configured (SONARR_URL / SONARR_API_KEY)",
        )
    try:
        return _run_sync_sonarr()
    except requests.RequestException as exc:
        logger.error("Sonarr sync failed: %s", exc)
        raise HTTPException(status_code=502, detail=f"Sonarr request failed: {exc}")


def _series_has_files(s: dict) -> bool:
    stats = s.get("statistics") or {}
    return bool(stats.get("episodeFileCount"))


def _apply_sync_series(db, remote_series, remote_ids) -> dict:
    pruned = 0
    known = db.scalars(
        select(Movie).where(Movie.kind == "series")
    ).all()
    for series in known:
        if series.arr_id not in remote_ids:
            db.delete(series)
            pruned += 1
    if pruned:
        db.commit()

    added = 0
    updated = 0
    for s in remote_series:
        if not _series_has_files(s) or not s.get("id"):
            continue

        path = s.get("path")
        file_added = sonarr.parse_sonarr_date(s.get("added"))
        release = sonarr.parse_sonarr_date(
            s.get("firstAired") or s.get("added")
        )
        series = db.scalar(
            select(Movie).where(
                Movie.kind == "series", Movie.arr_id == s["id"]
            )
        )

        if not series:
            db.add(
                Movie(
                    kind="series",
                    arr_id=s["id"],
                    tmdb_id=s.get("tmdbId"),
                    tvdb_id=s.get("tvdbId"),
                    title=s.get("title") or "Unknown",
                    year=s.get("year"),
                    status="pending",
                    movie_path=path,
                    radarr_file_added=file_added,
                    release_date=release,
                )
            )
            added += 1
            continue

        changed = False
        if s.get("title") and series.title != s["title"]:
            series.title = s["title"]
            changed = True
        if s.get("year") and series.year != s["year"]:
            series.year = s["year"]
            changed = True
        if s.get("tmdbId") and not series.tmdb_id:
            series.tmdb_id = s["tmdbId"]
            changed = True
        if s.get("tvdbId") and series.tvdb_id != s["tvdbId"]:
            series.tvdb_id = s["tvdbId"]
            changed = True
        if path and series.movie_path != path:
            series.movie_path = path
            changed = True
        if file_added and series.radarr_file_added != file_added:
            series.radarr_file_added = file_added
            changed = True
        if release and series.release_date != release:
            series.release_date = release
            changed = True
        if changed:
            updated += 1

    _set_meta(db, "last_sync", datetime.utcnow().isoformat(timespec="seconds"))
    db.commit()

    logger.info(
        "Sonarr sync: added=%d updated=%d pruned=%d (sonarr_total=%d)",
        added, updated, pruned, len(remote_series),
    )
    return {
        "added": added,
        "updated": updated,
        "pruned": pruned,
        "sonarr_total": len(remote_series),
    }


def _webhook_key_ok(apikey, request: Request) -> bool:
    """Webhooks accept the API key as the last path segment or in the
    ``X-API-Key`` header (open when no API key is configured)."""
    if not API_KEY:
        return True
    supplied = apikey or request.headers.get("X-API-Key", "")
    return bool(supplied) and secrets.compare_digest(supplied, API_KEY)


def _norm_guid(value) -> str:
    return str(value or "").replace("-", "").strip().lower()


@app.post("/webhook/jellyfin")
@app.post("/webhook/jellyfin/{apikey}")
async def jellyfin_webhook(request: Request, apikey: Optional[str] = None):
    """Optional trigger from Jellyfin's Webhook plugin (event "User Data
    Saved"): checks that one item's play state right away instead of waiting
    for the next poll. Send a generic-destination JSON template containing at
    least ``ItemId`` and ``UserId``, e.g.
    ``{"ItemId": "{{ItemId}}", "UserId": "{{UserId}}"}``.
    """
    if not _webhook_key_ok(apikey, request):
        raise HTTPException(status_code=401, detail="Invalid or missing API key")

    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Body must be JSON")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Body must be a JSON object")

    fields = {str(k).replace("_", "").lower(): v for k, v in payload.items()}
    item_id = fields.get("itemid")
    user_id = fields.get("userid")
    if not item_id:
        return {"ignored": True, "reason": "no ItemId"}
    if not housekeeper.configured():
        return {"ignored": True, "reason": "housekeeper not configured"}

    try:
        mine = jellyfin.resolve_user_id()
    except Exception as exc:  # noqa: BLE001 - never fail the plugin's request
        logger.warning("Jellyfin webhook: could not resolve user: %s", exc)
        mine = None
    if user_id and mine and _norm_guid(user_id) != _norm_guid(mine):
        return {"ignored": True, "reason": "other user"}

    def _run():
        try:
            housekeeper.observe_item(str(item_id))
        except Exception as exc:  # noqa: BLE001
            logger.warning("Jellyfin webhook: observe failed: %s", exc)

    threading.Thread(target=_run, name="housekeeper-webhook", daemon=True).start()
    return {"ok": True}


app.include_router(hkapi.router)


@app.get("/api/log")
def api_log(source: Optional[str] = None, feature: Optional[str] = None,
            limit: int = 200, before: Optional[int] = None):
    """The shared logbook, newest first."""
    db = SessionLocal()
    try:
        rows = eventlog.list_events(
            db, source=source, feature=feature, limit=limit, before_id=before
        )
        return [
            {
                "id": r.id,
                "ts": r.ts.isoformat() if r.ts else None,
                "feature": r.feature,
                "source": r.source,
                "status": r.status,
                "tmdb_id": r.tmdb_id,
                "title": r.title,
                "text": r.text,
                "detail": r.detail,
            }
            for r in rows
        ]
    finally:
        db.close()


@app.get("/api/housekeeper/cycles")
def api_housekeeper_cycles(limit: int = 100):
    """Recent Housekeeper cycles (newest first), for checking detection."""
    db = SessionLocal()
    try:
        rows = db.scalars(
            select(WatchEvent).order_by(WatchEvent.id.desc())
            .limit(max(1, min(limit, 500)))
        )
        return [
            {
                "id": r.id,
                "tmdb_id": r.tmdb_id,
                "title": r.title,
                "year": r.year,
                "state": r.state,
                "watched_at": r.watched_at.isoformat() if r.watched_at else None,
                "due_at": r.due_at.isoformat() if r.due_at else None,
                "rating": r.rating,
                "lb_status": r.lb_status,
                "no_date": bool(r.lb_no_date),
            }
            for r in rows
        ]
    finally:
        db.close()


@app.post("/webhook")
@app.post("/webhook/{apikey}")
async def arr_webhook(request: Request, apikey: Optional[str] = None):
    # The API key is the last path segment (POST /webhook/<API_KEY>) or the
    # X-API-Key header (POST /webhook). Radarr and Sonarr use the same
    # endpoint; the payload's "series" vs "movie" tells them apart.
    if not _webhook_key_ok(apikey, request):
        raise HTTPException(status_code=401, detail="Invalid or missing API key")

    payload = await request.json()

    if "series" in payload:
        return _handle_sonarr_event(payload)
    if "movie" in payload:
        return _handle_radarr_event(payload)

    # Test payloads carry movie/series; anything else (Health, ...) is noise.
    if payload.get("eventType") == "Test":
        return {"ok": True}
    return {"ignored": True, "eventType": payload.get("eventType")}


def _handle_radarr_event(payload: dict):
    # Radarr sends "eventType" at the top level of the payload (camelCase).
    event_type = payload.get("eventType")
    logger.info(
        "Radarr webhook: eventType=%s movie.id=%s",
        event_type, (payload.get("movie") or {}).get("id"),
    )

    if event_type == "Test":
        return {"ok": True}

    if event_type in ("MovieDelete", "MovieFileDelete"):
        radarr_movie_id = (payload.get("movie") or {}).get("id")
        if not radarr_movie_id:
            raise HTTPException(status_code=400, detail="Missing movie.id")

        db = SessionLocal()
        movie = db.scalar(
            select(Movie).where(
                Movie.kind == "movie", Movie.arr_id == radarr_movie_id
            )
        )
        if not movie:
            db.close()
            return {"ok": True, "matched": False}

        if event_type == "MovieDelete":
            # Movie removed from Radarr -> remove it here too.
            db.delete(movie)
            db.commit()
            db.close()
            return {"deleted": True}

        # MovieFileDelete: the file is gone but the movie stays in Radarr.
        # Forget the trailer result so a later re-import is re-downloaded.
        movie.status = "pending"
        movie.youtube_id = None
        movie.youtube_name = None
        movie.youtube_url = None
        movie.language = None
        movie.official = None
        movie.trailer_source = None
        movie.movie_path = None
        movie.nfo_path = None
        movie.trailer_file = None
        movie.trailer_size = None
        movie.download_error = None
        movie.error = None
        movie.radarr_file_added = None
        db.commit()
        db.close()
        return {"reset": True}

    # "Download" is the event Radarr fires after a movie file is imported
    # (both automatic and manual imports, and upgrades).
    if event_type != "Download":
        return {"ignored": True, "eventType": event_type}

    movie_data = payload.get("movie") or {}
    remote_movie = payload.get("remoteMovie") or {}
    radarr_movie_id = movie_data.get("id")

    if not radarr_movie_id:
        raise HTTPException(status_code=400, detail="Missing movie.id")

    tmdb_id = movie_data.get("tmdbId") or remote_movie.get("tmdbId")

    db = SessionLocal()

    movie = db.scalar(
        select(Movie).where(
            Movie.kind == "movie", Movie.arr_id == radarr_movie_id
        )
    )

    if not movie:
        movie = Movie(
            kind="movie",
            arr_id=radarr_movie_id,
            tmdb_id=tmdb_id,
            title=movie_data.get("title", "Unknown"),
            year=movie_data.get("year"),
        )
        db.add(movie)
        db.commit()
        db.refresh(movie)
    elif tmdb_id and not movie.tmdb_id:
        movie.tmdb_id = tmdb_id
        db.commit()

    movie_file = payload.get("movieFile") or {}
    movie_file_path = movie_file.get("path")

    if movie_file_path:
        movie.movie_path = movie_file_path
        movie.nfo_path = movie_file_to_nfo(movie_file_path)
        db.commit()

    file_added = radarr.parse_radarr_date(movie_file.get("dateAdded"))
    if file_added:
        movie.radarr_file_added = file_added
    release = radarr.parse_radarr_date(
        movie_data.get("digitalRelease")
        or movie_data.get("physicalRelease")
        or movie_data.get("inCinemas")
        or movie_data.get("releaseDate")
    )
    if release:
        movie.release_date = release
    if file_added or release:
        db.commit()

    result = process_movie(db, movie)
    error = movie.error or movie.download_error

    db.close()

    return {"success": result, "error": error}


def _handle_sonarr_event(payload: dict):
    # Sonarr also sends "eventType" at the top level.
    event_type = payload.get("eventType")
    series_data = payload.get("series") or {}
    sonarr_series_id = series_data.get("id")
    logger.info(
        "Sonarr webhook: eventType=%s series.id=%s",
        event_type, sonarr_series_id,
    )

    if event_type == "Test":
        return {"ok": True}

    if event_type == "SeriesDelete":
        if not sonarr_series_id:
            raise HTTPException(status_code=400, detail="Missing series.id")
        db = SessionLocal()
        series = db.scalar(
            select(Movie).where(
                Movie.kind == "series", Movie.arr_id == sonarr_series_id
            )
        )
        if not series:
            db.close()
            return {"ok": True, "matched": False}
        db.delete(series)
        db.commit()
        db.close()
        return {"deleted": True}

    # A single episode file delete does not affect the series-level trailer,
    # so only "Download" (episode imported) is acted on.
    if event_type != "Download":
        return {"ignored": True, "eventType": event_type}

    if not sonarr_series_id:
        raise HTTPException(status_code=400, detail="Missing series.id")

    tmdb_id = series_data.get("tmdbId")
    tvdb_id = series_data.get("tvdbId")
    series_path = series_data.get("path")

    db = SessionLocal()

    series = db.scalar(
        select(Movie).where(
            Movie.kind == "series", Movie.arr_id == sonarr_series_id
        )
    )

    if not series:
        series = Movie(
            kind="series",
            arr_id=sonarr_series_id,
            tmdb_id=tmdb_id,
            tvdb_id=tvdb_id,
            title=series_data.get("title", "Unknown"),
            year=series_data.get("year"),
            movie_path=series_path,
        )
        db.add(series)
        db.commit()
        db.refresh(series)
    else:
        changed = False
        if tmdb_id and not series.tmdb_id:
            series.tmdb_id = tmdb_id
            changed = True
        if tvdb_id and series.tvdb_id != tvdb_id:
            series.tvdb_id = tvdb_id
            changed = True
        if series_path and series.movie_path != series_path:
            series.movie_path = series_path
            changed = True
        if series_data.get("title") and series.title != series_data["title"]:
            series.title = series_data["title"]
            changed = True
        if changed:
            db.commit()

    file_added = sonarr.parse_sonarr_date(series_data.get("added"))
    if file_added and series.radarr_file_added != file_added:
        series.radarr_file_added = file_added
        db.commit()

    # Sonarr fires "Download" per imported episode; once the series trailer
    # exists there is nothing to do (avoids hammering TMDB on a season pack).
    if series.trailer_file and download.existing_trailer(
        series.movie_path, is_series=True
    ):
        series.status = "downloaded"
        db.commit()
        db.close()
        return {"success": True, "already": True}

    result = process_movie(db, series)
    error = series.error or series.download_error

    db.close()

    return {"success": result, "error": error}


@app.get("/api/ui-version")
def ui_version():
    return {"version": UI_VERSION}


@app.get("/health")
def health():
    return {"status": "ok"}


_ICON_PNG = (Path(__file__).with_name("icon.png")).read_bytes()


@app.get("/icon.png")
def icon():
    """Public app icon (favicon, WebUI header, Homepage and other dashboards)."""
    return Response(
        content=_ICON_PNG,
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/logo.svg", include_in_schema=False)
def logo():
    """Backwards-compatible alias for older dashboard configs."""
    return RedirectResponse(f"{ROOT_PATH}/icon.png", status_code=308)


# --- periodic *arr sync --------------------------------------------------
# A safety net on top of the webhooks: pulls the movie/series lists every
# SYNC_INTERVAL_HOURS so new imports / removals show up even if a webhook
# was never configured. Does not download trailers (like the manual sync).

def _sync_scheduler():
    interval = SYNC_INTERVAL_HOURS * 3600
    if interval <= 0:
        logger.info("Periodic *arr sync disabled (SYNC_INTERVAL_HOURS=0)")
        return
    if not (radarr.radarr_configured() or sonarr.sonarr_configured()):
        logger.info("Periodic *arr sync disabled (Radarr/Sonarr not configured)")
        return
    logger.info("Periodic *arr sync every %g h", SYNC_INTERVAL_HOURS)
    time.sleep(60)  # let startup settle before the first run
    while True:
        if radarr.radarr_configured():
            try:
                result = _run_sync()
                logger.info(
                    "Scheduled Radarr sync: added=%(added)d updated=%(updated)d "
                    "pruned=%(pruned)d", result,
                )
            except Exception as exc:  # noqa: BLE001 - keep the scheduler alive
                logger.warning("Scheduled Radarr sync failed: %s", exc)
        if sonarr.sonarr_configured():
            try:
                result = _run_sync_sonarr()
                logger.info(
                    "Scheduled Sonarr sync: added=%(added)d updated=%(updated)d "
                    "pruned=%(pruned)d", result,
                )
            except Exception as exc:  # noqa: BLE001 - keep the scheduler alive
                logger.warning("Scheduled Sonarr sync failed: %s", exc)
        time.sleep(interval)


threading.Thread(
    target=_sync_scheduler, name="arr-sync-scheduler", daemon=True
).start()

# Housekeeper (Jellyfin watch detection); idles unless Jellyfin and a user are configured.
housekeeper.start()
tgflow.start()  # Telegram polling; idles unless TELEGRAM_BOT_TOKEN/CHAT_ID are set
