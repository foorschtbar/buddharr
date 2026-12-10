"""Housekeeper tab API: movie list, Letterboxd transfer, delete.

The transfer only *queues* ratings (``lb_status='pending'``); the sender in
``lbsync`` works through them one per tick, which keeps the unofficial API
well below its rate limit. Deleting reuses the Telegram flow's safe delete.
"""
import logging
import os
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel
from sqlalchemy import func, select

from . import housekeeper, jellyfin, letterboxd, radarr, telegram, tgflow
from .database import SessionLocal
from .eventlog import log_event
from .models import Movie, WatchEvent

logger = logging.getLogger("app.hkapi")
router = APIRouter()

MAX_DELETE = 25


def jellyfin_web_url() -> str:
    """Base URL a *browser* can open (``JELLYFIN_PUBLIC_URL``, else
    ``JELLYFIN_URL``); the latter is often a container-internal address."""
    return (os.environ.get("JELLYFIN_PUBLIC_URL", "").strip()
            or os.environ.get("JELLYFIN_URL", "").strip()).rstrip("/")


def radarr_web_url() -> str:
    """Base URL a browser can open for Radarr (``RADARR_PUBLIC_URL``, else
    ``RADARR_URL``, often container-internal)."""
    return (os.environ.get("RADARR_PUBLIC_URL", "").strip()
            or os.environ.get("RADARR_URL", "").strip()).rstrip("/")


def _iso(dt):
    return dt.isoformat() if dt else None


class TransferRequest(BaseModel):
    ids: list[int]
    rating: Optional[int] = None     # half stars 1..10; None/0 = no rating, just "watched"
    date_mode: str = "jellyfin"      # jellyfin | today | custom | none
    date: Optional[str] = None       # YYYY-MM-DD for custom
    repeat: bool = False             # also log movies already sent (as rewatch)
    like: bool = False               # heart
    tags: list[str] = []
    review: Optional[str] = None     # only for a single movie
    mark_played: bool = False        # also mark unwatched movies in Jellyfin


class AskRequest(BaseModel):
    ids: list[int]
    date_mode: str = "jellyfin"      # jellyfin | today | custom | none
    date: Optional[str] = None       # YYYY-MM-DD for custom
    repeat: bool = False             # also ask for movies already sent (rewatch)


class IdsRequest(BaseModel):
    ids: list[int]


@router.get("/api/housekeeper/movies")
def movies():
    db = SessionLocal()
    try:
        rows = db.scalars(
            select(Movie).where(Movie.kind == "movie").order_by(Movie.title)
        ).all()
        latest: dict[int, WatchEvent] = {}
        sent: set[int] = set()
        for ev in db.scalars(select(WatchEvent).order_by(WatchEvent.id)):
            if ev.tmdb_id is None:
                continue
            latest[ev.tmdb_id] = ev
            if ev.lb_status == "sent":
                sent.add(ev.tmdb_id)
        out = []
        for m in rows:
            ev = latest.get(m.tmdb_id)
            out.append({
                "id": m.id, "title": m.title, "year": m.year, "tmdb_id": m.tmdb_id,
                "jf_item_id": m.jf_item_id,
                "arr_id": m.arr_id,
                "known": m.jf_played is not None,
                "played": bool(m.jf_played),
                "last_played": _iso(m.jf_last_played),
                "imported": _iso(m.radarr_file_added),
                "cycle": None if ev is None else {
                    "state": ev.state, "rating": ev.rating, "like": bool(ev.lb_like),
                    "has_review": bool(ev.lb_review),
                    "lb_status": ev.lb_status, "lb_error": ev.lb_error,
                    "no_date": bool(ev.lb_no_date),
                    "watched_at": _iso(ev.lb_date or ev.watched_at),
                },
                "lb_sent": m.tmdb_id in sent,
            })
        return {
            "movies": out,
            "jellyfin_url": jellyfin_web_url(),
            "radarr_url": radarr_web_url(),
            "radarr": radarr.radarr_configured(),
            "letterboxd": letterboxd.configured(),
            "telegram": telegram.configured(),
            "housekeeper": housekeeper.configured(),
        }
    finally:
        db.close()


@router.get("/api/cover/{movie_id}")
def cover(movie_id: int, w: int = 160):
    """The Jellyfin poster of a movie, small, for the lists. Needs the login
    like every /api route; browsers cache it for a day."""
    db = SessionLocal()
    try:
        item_id = db.scalar(select(Movie.jf_item_id).where(Movie.id == movie_id))
    finally:
        db.close()
    image = jellyfin.get_cover(item_id, width=min(max(w, 60), 800)) if item_id else None
    if not image:
        raise HTTPException(status_code=404, detail="No cover")
    return Response(image, media_type="image/jpeg",
                    headers={"Cache-Control": "private, max-age=86400"})


def _rating(ratings: dict, key: str):
    value = ((ratings or {}).get(key) or {}).get("value")
    return value if isinstance(value, (int, float)) and value > 0 else None


@router.get("/api/housekeeper/movies/{movie_id}/info")
def movie_info(movie_id: int):
    """Details for the rate dialog (ratings, runtime, genres, …) from Radarr.
    Empty when Radarr is not configured or does not know the movie."""
    db = SessionLocal()
    try:
        arr_id = db.scalar(select(Movie.arr_id).where(Movie.id == movie_id))
    finally:
        db.close()
    if not arr_id or not radarr.radarr_configured():
        return {}
    try:
        m = radarr.get_movie(arr_id)
    except Exception as exc:  # noqa: BLE001 - the dialog works without the details
        logger.warning("Radarr details for movie %s failed: %s", movie_id, exc)
        return {}
    if not m:
        return {}
    ratings = m.get("ratings") or {}
    return {
        "year": m.get("year"),
        "runtime": m.get("runtime") or None,           # minutes
        "genres": m.get("genres") or [],
        "certification": m.get("certification"),
        "studio": m.get("studio"),
        "language": (m.get("originalLanguage") or {}).get("name"),
        "overview": m.get("overview"),
        "imdb": _rating(ratings, "imdb"),
        "tmdb": _rating(ratings, "tmdb"),
        "rotten": _rating(ratings, "rottenTomatoes"),
        "metacritic": _rating(ratings, "metacritic"),
        "imdb_id": m.get("imdbId"),
        "tmdb_id": m.get("tmdbId"),
        "release": m.get("digitalRelease") or m.get("physicalRelease") or m.get("inCinemas"),
    }


@router.get("/api/housekeeper/queue")
def queue():
    """Letterboxd queue state, for the progress line."""
    db = SessionLocal()
    try:
        counts = dict(db.execute(
            select(WatchEvent.lb_status, func.count(WatchEvent.id))
            .group_by(WatchEvent.lb_status)
        ).all())
        return {
            "pending": counts.get("pending", 0),
            "sent": counts.get("sent", 0),
            "failed": counts.get("failed", 0),
            "paused_for": int(letterboxd.blocked_for()),
            "configured": letterboxd.configured(),
        }
    finally:
        db.close()


def _date_note(mode: str, day: datetime) -> str:
    return "no date" if mode == "none" else f"date {day:%Y-%m-%d} ({mode})"


def _parse_day(text: str) -> datetime:
    try:
        return datetime.strptime(text, "%Y-%m-%d").replace(hour=12)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid date (YYYY-MM-DD)")


@router.post("/api/housekeeper/transfer")
def transfer(req: TransferRequest):
    rating = req.rating or None
    if rating is not None and not 1 <= rating <= 10:
        raise HTTPException(status_code=400, detail="Rating must be 0.5 to 5 stars")
    if req.date_mode not in ("jellyfin", "today", "custom", "none"):
        raise HTTPException(status_code=400, detail="Unbekannter Datumsmodus")
    if not letterboxd.configured():
        raise HTTPException(status_code=400, detail="Letterboxd is not configured")
    review = (req.review or "").strip() or None
    if review and len(set(req.ids)) != 1:
        raise HTTPException(status_code=400, detail="A review text works for exactly one movie")
    if review and len(review) > 100000:
        raise HTTPException(status_code=400, detail="Review text too long")
    tags = list(dict.fromkeys(t.strip() for t in req.tags if t.strip()))[:30]
    custom = _parse_day(req.date) if req.date_mode == "custom" else None
    if custom and custom > datetime.utcnow():
        raise HTTPException(status_code=400, detail="Das Datum liegt in der Zukunft")

    queued, skipped, warnings = 0, [], []
    with housekeeper._lock:
        db = SessionLocal()
        try:
            now = datetime.utcnow()
            for movie_id in dict.fromkeys(req.ids):
                m = db.get(Movie, movie_id)
                if m is None or m.kind != "movie":
                    skipped.append({"id": movie_id, "reason": "not found"})
                    continue
                if not m.tmdb_id:
                    skipped.append({"id": movie_id, "title": m.title, "reason": "no TMDB ID"})
                    continue
                busy = db.scalar(select(WatchEvent.id).where(
                    WatchEvent.tmdb_id == m.tmdb_id, WatchEvent.lb_status == "pending"))
                if busy:
                    skipped.append({"id": movie_id, "title": m.title, "reason": "already in the queue"})
                    continue
                done = db.scalar(select(WatchEvent.id).where(
                    WatchEvent.tmdb_id == m.tmdb_id, WatchEvent.lb_status == "sent"))
                if done and not req.repeat:
                    skipped.append({"id": movie_id, "title": m.title, "reason": "already transferred"})
                    continue
                if req.date_mode == "custom":
                    day = custom
                elif req.date_mode == "jellyfin" and m.jf_last_played:
                    day = m.jf_last_played
                elif req.date_mode == "jellyfin":
                    skipped.append({"id": movie_id, "title": m.title, "reason": "no Jellyfin date"})
                    continue
                else:
                    day = now
                db.add(WatchEvent(
                    movie_id=m.id, arr_id=m.arr_id, tmdb_id=m.tmdb_id,
                    title=m.title, year=m.year, jellyfin_item_id=m.jf_item_id,
                    watched_at=day, due_at=now, jf_last_played=m.jf_last_played,
                    state="imported", rating=rating, lb_status="pending",
                    lb_like=req.like or None, lb_review=review,
                    lb_tags=",".join(tags) or None,
                    lb_no_date=req.date_mode == "none",
                ))
                log_event(
                    "housekeeper", "letterboxd",
                    f"{m.title}: queued for Letterboxd manually",
                    detail=f"UI · {f'{rating / 2:g} ★' if rating else 'no rating'} · {_date_note(req.date_mode, day)}"
                           + (" · ♥" if req.like else "")
                           + (f" · review {len(review)} chars" if review else "")
                           + (f" · Tags: {', '.join(tags)}" if tags else ""),
                    tmdb_id=m.tmdb_id, title=m.title, db=db,
                )
                queued += 1
                # an unanswered Telegram question would log the movie twice
                for open_ev in db.scalars(select(WatchEvent).where(
                        WatchEvent.tmdb_id == m.tmdb_id, WatchEvent.lb_status == "none",
                        WatchEvent.state.in_(housekeeper.OPEN_STATES),
                        WatchEvent.state != "deleting")):
                    open_ev.state = "cancelled"
                if req.mark_played and not m.jf_played:
                    problem = _mark_played(db, m, None if req.date_mode == "none" else day)
                    if problem:
                        warnings.append(problem)
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()
    return {"queued": queued, "skipped": skipped, "warnings": warnings}


def _mark_played(db, m, day) -> Optional[str]:
    """Mark ``m`` watched in Jellyfin. Runs under the Housekeeper lock and
    records the new state, so it is not taken for a fresh watch and asked
    about again. Returns a problem text or ``None``."""
    try:
        user_id = jellyfin.resolve_user_id() if jellyfin.jellyfin_configured() else None
        if not (user_id and m.jf_item_id):
            return "Not marked as watched in Jellyfin (movie or user unknown there)."
        result = jellyfin.mark_played(user_id, m.jf_item_id, day)
    except Exception as exc:  # noqa: BLE001 - the Letterboxd entry still goes out
        log_event("housekeeper", "jellyfin", f"{m.title}: could not mark as watched",
                  status="warn", detail=type(exc).__name__,
                  tmdb_id=m.tmdb_id, title=m.title, db=db)
        return "Could not mark the movie as watched in Jellyfin."
    m.jf_played, m.jf_last_played = True, result["last_played"]
    log_event("housekeeper", "jellyfin", f"{m.title}: marked as watched",
              detail="UI · POST /UserPlayedItems", tmdb_id=m.tmdb_id, title=m.title, db=db)
    return None


@router.post("/api/housekeeper/ask")
def ask_via_telegram(req: AskRequest):
    """Start the Telegram rating flow for movies watched in the past: a ``due``
    cycle dated with the watch day, which the Housekeeper asks about on its
    next tick (rating, extras, then the usual Letterboxd entry)."""
    if req.date_mode not in ("jellyfin", "today", "custom", "none"):
        raise HTTPException(status_code=400, detail="Unbekannter Datumsmodus")
    if not telegram.configured():
        raise HTTPException(status_code=400, detail="Telegram is not configured")
    custom = _parse_day(req.date) if req.date_mode == "custom" else None
    if custom and custom > datetime.utcnow():
        raise HTTPException(status_code=400, detail="Das Datum liegt in der Zukunft")

    queued, skipped = 0, []
    with housekeeper._lock:
        db = SessionLocal()
        try:
            now = datetime.utcnow()
            for movie_id in dict.fromkeys(req.ids):
                m = db.get(Movie, movie_id)
                if m is None or m.kind != "movie":
                    skipped.append({"id": movie_id, "reason": "not found"})
                    continue
                if not m.tmdb_id:
                    skipped.append({"id": movie_id, "title": m.title, "reason": "no TMDB ID"})
                    continue
                if db.scalar(select(WatchEvent.id).where(
                        WatchEvent.tmdb_id == m.tmdb_id,
                        (WatchEvent.state.in_(housekeeper.OPEN_STATES))
                        | (WatchEvent.lb_status == "pending"))):
                    skipped.append({"id": movie_id, "title": m.title, "reason": "already in progress"})
                    continue
                if not req.repeat and db.scalar(select(WatchEvent.id).where(
                        WatchEvent.tmdb_id == m.tmdb_id, WatchEvent.lb_status == "sent")):
                    skipped.append({"id": movie_id, "title": m.title, "reason": "already transferred"})
                    continue
                if req.date_mode == "custom":
                    day = custom
                elif req.date_mode == "jellyfin" and m.jf_last_played:
                    day = m.jf_last_played
                elif req.date_mode == "jellyfin":
                    skipped.append({"id": movie_id, "title": m.title, "reason": "no Jellyfin date"})
                    continue
                else:
                    day = now
                db.add(WatchEvent(
                    movie_id=m.id, arr_id=m.arr_id, tmdb_id=m.tmdb_id,
                    title=m.title, year=m.year, jellyfin_item_id=m.jf_item_id,
                    watched_at=day, due_at=now, jf_last_played=m.jf_last_played,
                    state="due", lb_status="none",
                ))
                log_event(
                    "housekeeper", "telegram",
                    f"{m.title}: rating question started manually",
                    detail=f"UI · {_date_note(req.date_mode, day)}",
                    tmdb_id=m.tmdb_id, title=m.title, db=db,
                )
                queued += 1
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()
    if queued:
        housekeeper.wake()  # ask right away, not at the next 30 s tick
    return {"queued": queued, "skipped": skipped}


@router.post("/api/housekeeper/retry-failed")
def retry_failed():
    with housekeeper._lock:
        db = SessionLocal()
        try:
            rows = db.scalars(select(WatchEvent).where(WatchEvent.lb_status == "failed")).all()
            for ev in rows:
                ev.lb_status, ev.lb_attempts, ev.lb_next_try, ev.lb_error = "pending", 0, None, None
            if rows:
                log_event("housekeeper", "letterboxd",
                          f"{len(rows)} failed transfer(s) queued again",
                          detail="UI · retry-failed", db=db)
            db.commit()
            return {"requeued": len(rows)}
        finally:
            db.close()


@router.post("/api/housekeeper/delete")
def delete(req: IdsRequest):
    """Delete movies in Radarr (files + import exclusion), like the Telegram
    flow does after its confirmation. The UI asks for confirmation first."""
    ids = list(dict.fromkeys(req.ids))
    if not ids:
        raise HTTPException(status_code=400, detail="Nothing selected")
    if len(ids) > MAX_DELETE:
        raise HTTPException(status_code=400, detail=f"At most {MAX_DELETE} movies at once")
    if not radarr.radarr_configured():
        raise HTTPException(status_code=400, detail="Radarr is not configured")

    results = []
    for movie_id in ids:
        with housekeeper._lock:
            db = SessionLocal()
            try:
                m = db.get(Movie, movie_id)
                if m is None or m.kind != "movie":
                    results.append({"id": movie_id, "status": "error", "error": "not found"})
                    continue
                if db.scalar(select(WatchEvent.id).where(
                        WatchEvent.tmdb_id == m.tmdb_id, WatchEvent.state == "deleting")):
                    results.append({"id": movie_id, "title": m.title, "status": "error",
                                    "error": "currently being deleted via Telegram"})
                    continue
                snap = {"arr_id": m.arr_id, "tmdb_id": m.tmdb_id,
                        "jellyfin_path": m.movie_path}
                title, tmdb = m.title, m.tmdb_id
            finally:
                db.close()

        result = tgflow._execute_delete(snap)   # network, outside the lock

        with housekeeper._lock:
            db = SessionLocal()
            try:
                if result["status"] in ("deleted", "gone"):
                    # A still-open Telegram question for this movie is moot now.
                    for ev in db.scalars(select(WatchEvent).where(
                            WatchEvent.tmdb_id == tmdb,
                            WatchEvent.state.in_(housekeeper.OPEN_STATES))):
                        if ev.lb_status == "none" and ev.state in (
                                "asked_extras", "asked_delete", "confirm_delete"):
                            ev.lb_status = "pending"   # answered, keep the entry
                        ev.state = "deleted"
                    row = db.get(Movie, movie_id)
                    if row is not None:
                        db.delete(row)
                    if result["status"] == "deleted":
                        log_event(
                            "housekeeper", "radarr", f"{title} deleted from Radarr (UI)",
                            status="warn" if result["exclusion"] is False else "ok",
                            detail=result["detail"], tmdb_id=tmdb, title=title, db=db)
                        log_event(
                            "housekeeper", "jellyfin",
                            f"{title}: Jellyfin library updated" if result["jellyfin"]
                            else f"{title}: Jellyfin unreachable",
                            status="ok" if result["jellyfin"] else "warn",
                            detail="POST /Library/Media/Updated · UpdateType=Deleted",
                            tmdb_id=tmdb, title=title, db=db)
                    else:
                        log_event("housekeeper", "radarr",
                                  f"{title}: already gone from Radarr (UI)",
                                  status="warn", detail="nothing to delete",
                                  tmdb_id=tmdb, title=title, db=db)
                else:
                    log_event("housekeeper", "radarr", f"{title}: delete failed (UI)",
                              status="err", detail=result["error"],
                              tmdb_id=tmdb, title=title, db=db)
                db.commit()
            finally:
                db.close()
        results.append({"id": movie_id, "title": title, "status": result["status"],
                        "error": result.get("error"), "exclusion": result.get("exclusion")})
    return {"results": results}
