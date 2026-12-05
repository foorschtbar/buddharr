"""Shared logbook (table ``event_log``) for the Trailer and Housekeeper features.

``log_event`` never raises: a logbook problem must not break the real work.
Never put tokens, passwords or API keys into ``text`` or ``detail``.
"""
import logging
from datetime import datetime, timedelta

from sqlalchemy import delete, select

from .database import SessionLocal
from .models import EventLog

logger = logging.getLogger("app.eventlog")

FEATURES = ("trailer", "housekeeper")
SOURCES = ("letterboxd", "telegram", "jellyfin", "radarr", "trailer")
STATUSES = ("ok", "warn", "err")

RETENTION_DAYS = 90


def log_event(
    feature: str,
    source: str,
    text: str,
    *,
    status: str = "ok",
    detail: str | None = None,
    tmdb_id: int | None = None,
    title: str | None = None,
    db=None,
) -> None:
    """Append one entry. Pass ``db`` to join the caller's transaction (the
    caller commits); without it a short-lived session is used and committed.
    """
    try:
        entry = EventLog(
            ts=datetime.utcnow(),
            feature=feature,
            source=source,
            status=status if status in STATUSES else "ok",
            tmdb_id=tmdb_id,
            title=title,
            text=text,
            detail=detail,
        )
        if db is not None:
            db.add(entry)
            return
        own = SessionLocal()
        try:
            own.add(entry)
            own.commit()
        finally:
            own.close()
    except Exception as exc:  # noqa: BLE001 - logbook must never break callers
        logger.warning("Could not write event log entry: %s", exc)


def list_events(db, source=None, feature=None, limit=200, before_id=None):
    """Newest first. ``before_id`` pages backwards."""
    q = select(EventLog).order_by(EventLog.id.desc()).limit(max(1, min(limit, 1000)))
    if source:
        q = q.where(EventLog.source == source)
    if feature:
        q = q.where(EventLog.feature == feature)
    if before_id:
        q = q.where(EventLog.id < before_id)
    return list(db.scalars(q))


def prune(db, days: int = RETENTION_DAYS) -> int:
    """Delete entries older than ``days``. Returns the number removed."""
    cutoff = datetime.utcnow() - timedelta(days=days)
    result = db.execute(delete(EventLog).where(EventLog.ts < cutoff))
    db.commit()
    return result.rowcount or 0
