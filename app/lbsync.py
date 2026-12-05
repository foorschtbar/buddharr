"""Housekeeper, Letterboxd part: send the ratings that Telegram collected.

A rating waits in ``watch_events`` with ``lb_status='pending'``. Each
Housekeeper tick sends at most one (every call counts against Letterboxd's
tight rate limit):

* success                -> ``sent``
* network/5xx            -> stays ``pending`` and is retried with backoff
                            (1 min, 5 min, 30 min, 2 h, then every 6 h)
* 429                    -> stays ``pending``, retried after ``Retry-After``
                            (not counted as a failed attempt)
* rejected credentials   -> retried hourly, ``failed`` after three attempts
* request not acceptable -> ``failed`` at once (e.g. film not on Letterboxd)

``failed`` is reported once through Telegram; nothing is retried silently
forever. The delete question never waits for Letterboxd.
"""
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from . import housekeeper, letterboxd, telegram
from .database import SessionLocal
from .eventlog import log_event
from .models import WatchEvent

logger = logging.getLogger("app.lbsync")

BACKOFF_SECONDS = (60, 300, 1800, 7200)
LONG_BACKOFF_SECONDS = 6 * 3600
AUTH_RETRY_SECONDS = 3600
AUTH_MAX_ATTEMPTS = 3


def _local_date(dt):
    """The calendar day of a naive-UTC timestamp in the container's timezone
    (the diary date shown on Letterboxd)."""
    return dt.replace(tzinfo=timezone.utc).astimezone().date()


def _stars(half_stars: int) -> str:
    return f"{half_stars / 2:g}".replace(".", ",")


def _notify(text: str) -> None:
    if not telegram.configured():
        return
    try:
        telegram.send_message(telegram.chat_id(), text)
    except telegram.TelegramError as exc:
        logger.warning("Could not send Telegram note: %s", exc)


def _extras_detail(snap: dict) -> str:
    parts = []
    if snap.get("like"):
        parts.append("♥")
    if snap.get("review"):
        parts.append(f"Review {len(snap['review'])} Zeichen")
    if snap.get("tags"):
        parts.append("Tags: " + ", ".join(snap["tags"]))
    return " · " + " · ".join(parts) if parts else ""


def _next_pending(db, now):
    return db.scalar(
        select(WatchEvent)
        .where(
            WatchEvent.lb_status == "pending",
            WatchEvent.rating.is_not(None),
            (WatchEvent.lb_next_try.is_(None)) | (WatchEvent.lb_next_try <= now),
        )
        .order_by(WatchEvent.id)
    )


def process_pending() -> int:
    """Send the oldest due rating. Returns 1 if one was sent, else 0."""
    if not letterboxd.configured() or letterboxd.blocked_for() > 0:
        return 0

    with housekeeper._lock:
        db = SessionLocal()
        try:
            ev = _next_pending(db, housekeeper._now())
            if ev is None:
                return 0
            snap = {
                "id": ev.id, "tmdb_id": ev.tmdb_id, "title": ev.title,
                "rating": ev.rating, "watched_at": ev.watched_at,
                "film_id": ev.lb_film_id,
                "like": bool(ev.lb_like), "review": ev.lb_review,
                "tags": [t for t in (ev.lb_tags or "").split(",") if t.strip()],
                # a movie we already sent once is a rewatch
                "seen_before": db.scalar(
                    select(WatchEvent.id).where(
                        WatchEvent.tmdb_id == ev.tmdb_id,
                        WatchEvent.lb_status == "sent",
                        WatchEvent.id != ev.id,
                    )
                ) is not None,
            }
        finally:
            db.close()

    film_id = snap["film_id"]
    try:  # network, deliberately outside the lock
        if not film_id:
            if not snap["tmdb_id"]:
                raise letterboxd.LetterboxdError("Film hat keine TMDB-ID", kind="client")
            film_id = letterboxd.find_film_id(snap["tmdb_id"])
        rel = letterboxd.film_relationship(film_id)
        rewatch = snap["seen_before"] or bool(rel.get("watched") or rel.get("diaryEntries"))
        day = _local_date(snap["watched_at"])
        letterboxd.log_entry(film_id, snap["rating"], day, rewatch,
                             like=snap["like"], review=snap["review"], tags=snap["tags"])
    except letterboxd.LetterboxdError as exc:
        _record_failure(snap, film_id, exc)
        return 0

    with housekeeper._lock:
        db = SessionLocal()
        try:
            ev = db.get(WatchEvent, snap["id"])
            ev.lb_status = "sent"
            ev.lb_film_id = film_id
            ev.lb_rewatch = rewatch
            ev.lb_error = None
            ev.lb_next_try = None
            log_event(
                "housekeeper", "letterboxd",
                f"{ev.title}: Rating an Letterboxd übertragen",
                detail=f"POST /log-entries → 200 · {_stars(snap['rating'])} ★ · "
                       f"diaryDate {day} · rewatch={str(rewatch).lower()}"
                       + _extras_detail(snap),
                tmdb_id=ev.tmdb_id, title=ev.title, db=db,
            )
            db.commit()
        finally:
            db.close()
    return 1


def _record_failure(snap: dict, film_id, exc: "letterboxd.LetterboxdError") -> None:
    now = housekeeper._now()
    notify = None
    with housekeeper._lock:
        db = SessionLocal()
        try:
            ev = db.get(WatchEvent, snap["id"])
            if ev is None:
                return
            if film_id:
                ev.lb_film_id = film_id
            ev.lb_error = str(exc)[:300]
            title = ev.title

            if exc.kind == "retry" and exc.status == 429:
                delay = exc.retry_after or letterboxd.DEFAULT_RETRY_AFTER
                ev.lb_next_try = now + timedelta(seconds=delay)
                status, text = "warn", f"{title}: Letterboxd drosselt, neuer Versuch in {delay} s"
                detail = "POST /log-entries → 429 · Cloudflare Rate-Limit"
            elif exc.kind == "retry":
                ev.lb_attempts += 1
                n = ev.lb_attempts
                delay = BACKOFF_SECONDS[n - 1] if n <= len(BACKOFF_SECONDS) else LONG_BACKOFF_SECONDS
                ev.lb_next_try = now + timedelta(seconds=delay)
                status, text = "warn", f"{title}: Letterboxd nicht erreichbar, neuer Versuch folgt"
                detail = f"{exc} · Versuch {n} · nächster in {delay} s"
            elif exc.kind == "auth":
                ev.lb_attempts += 1
                if ev.lb_attempts >= AUTH_MAX_ATTEMPTS:
                    ev.lb_status = "failed"
                    notify = (
                        f"⚠️ Letterboxd lehnt die Anmeldung ab ({exc}). "
                        f"Die Bewertung für {title} wurde nicht übertragen. "
                        "Bitte Zugangsdaten und API-Key prüfen."
                    )
                else:
                    ev.lb_next_try = now + timedelta(seconds=AUTH_RETRY_SECONDS)
                status, text = "err", f"{title}: Letterboxd-Anmeldung abgelehnt"
                detail = f"{exc} · Versuch {ev.lb_attempts} von {AUTH_MAX_ATTEMPTS}"
            else:  # client: not acceptable, retrying cannot help
                ev.lb_status = "failed"
                status, text = "err", f"{title}: Rating konnte nicht übertragen werden"
                detail = str(exc)
                notify = f"⚠️ Letterboxd: Die Bewertung für {title} konnte nicht übertragen werden ({exc})."

            log_event("housekeeper", "letterboxd", text, status=status, detail=detail,
                      tmdb_id=ev.tmdb_id, title=title, db=db)
            db.commit()
        finally:
            db.close()
    if notify:
        _notify(notify)
