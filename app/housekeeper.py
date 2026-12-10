"""Housekeeper: notice movies the user has watched in Jellyfin.

Detection (this module); the Telegram questions live in ``tgflow``:

* A poller reads the configured user's play state from Jellyfin every
  ``WATCHED_POLL_SECONDS`` and an optional Jellyfin webhook triggers a
  check of a single item immediately. Both end in :func:`observe_state`.
* A movie that turns *watched* opens a ``WatchEvent`` cycle in state
  ``grace``. Marking it unwatched again during the grace period cancels
  the cycle (the "mark as watched, then reset the play state" trick).
* When the grace period ends the state is re-checked against Jellyfin; if
  the movie is still watched the cycle becomes ``due``. While it is still
  in a player the cycle stays in ``grace``: Jellyfin marks a movie played
  before it has ended.

The first time a movie is seen only its state is recorded ("baseline") so
the existing history never triggers a cycle.

Detection only reads from Jellyfin. The one write is "Rate / Watched" in the
web UI, which marks the movie as played (see ``hkapi``).
"""
import logging
import os
import threading
import time
from datetime import datetime, timedelta

from sqlalchemy import select

from . import jellyfin
from .database import SessionLocal
from .eventlog import log_event, prune
from .models import Movie, WatchEvent

logger = logging.getLogger("app.housekeeper")

# Cycles that have not been cancelled or finished.
OPEN_STATES = (
    "grace", "due", "asked_rating", "asked_date", "asked_other_date",
    "asked_stars", "asked_extras", "asked_delete",
    "confirm_delete", "deleting",
)
# States before the user has been asked anything: a reset may still cancel.
CANCELLABLE_STATES = ("grace", "due")

TICK_SECONDS = 30
# A newer LastPlayedDate than this counts as playing the movie again.
REPLAY_MARGIN = timedelta(seconds=60)

_lock = threading.Lock()
_warned: dict[str, float] = {}


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default


def configured() -> bool:
    """The Housekeeper runs whenever Jellyfin and a user are configured."""
    return jellyfin.jellyfin_configured() and bool(
        os.environ.get("JELLYFIN_USER_ID", "").strip()
        or os.environ.get("JELLYFIN_USERNAME", "").strip()
    )


def grace_seconds() -> float:
    return max(0.0, _env_float("WATCHED_GRACE_SECONDS", 30.0))


def poll_seconds() -> float:
    return max(30.0, _env_float("WATCHED_POLL_SECONDS", 300.0))


def _now() -> datetime:
    return datetime.utcnow()


def _warn_once(key: str, message: str, *args) -> None:
    """Log a warning at most every 10 minutes per key (the loops run every
    30 s; a Jellyfin outage must not flood the log)."""
    now = time.monotonic()
    if now - _warned.get(key, -1e9) >= 600:
        _warned[key] = now
        logger.warning(message, *args)


def _open_cycle(db, tmdb_id):
    return db.scalar(
        select(WatchEvent)
        .where(WatchEvent.tmdb_id == tmdb_id, WatchEvent.state.in_(OPEN_STATES))
        .order_by(WatchEvent.id.desc())
    )


def observe_state(db, movie, state: dict, now=None, from_event=False) -> str:
    """Apply one observed Jellyfin state to ``movie`` (caller commits).

    ``state`` is a dict from :mod:`app.jellyfin` (``played``,
    ``last_played``, ``item_id``, ``path``). ``from_event`` marks a
    webhook-triggered check: an event means "something just changed", so a
    movie not seen before counts as previously unwatched.

    Returns what happened: ``baseline``, ``created``, ``cancelled`` or
    ``noop``.
    """
    now = now or _now()
    played = bool(state["played"])
    last = state.get("last_played")
    prev = movie.jf_played
    prev_last = movie.jf_last_played

    movie.jf_item_id = state.get("item_id")
    movie.jf_played = played
    movie.jf_last_played = last

    if prev is None and not from_event:
        return "baseline"
    if prev is None:
        prev = False

    open_ev = _open_cycle(db, movie.tmdb_id)

    if played:
        if open_ev is not None:
            return "noop"
        became_watched = prev is False
        replayed = (
            prev is True
            and last is not None
            and prev_last is not None
            and last > prev_last + REPLAY_MARGIN
        )
        if not (became_watched or replayed):
            return "noop"
        seconds = grace_seconds()
        db.add(
            WatchEvent(
                movie_id=movie.id,
                arr_id=movie.arr_id,
                tmdb_id=movie.tmdb_id,
                title=movie.title,
                year=movie.year,
                jellyfin_item_id=state.get("item_id"),
                jellyfin_path=state.get("path"),
                watched_at=now,
                due_at=now + timedelta(seconds=seconds),
                jf_last_played=last,
                state="grace",
                lb_status="none",
            )
        )
        db.flush()  # sessions use autoflush=False: make the cycle queryable now
        log_event(
            "housekeeper", "jellyfin",
            f"{movie.title} detected as watched in Jellyfin, grace period {seconds:g} s",
            detail=f"Played=true · {'played again' if replayed else 'newly watched'}"
                   f" · item {str(state.get('item_id'))[:8]}",
            tmdb_id=movie.tmdb_id, title=movie.title, db=db,
        )
        return "created"

    if open_ev is not None and open_ev.state in CANCELLABLE_STATES:
        was = open_ev.state
        open_ev.state = "cancelled"
        log_event(
            "housekeeper", "jellyfin",
            f"{movie.title} set back to unwatched, entry discarded",
            status="warn",
            detail=f"Played=false · Cycle {open_ev.id} war {was}",
            tmdb_id=movie.tmdb_id, title=movie.title, db=db,
        )
        return "cancelled"
    return "noop"


def _tmdb_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def poll_once() -> dict:
    """Read every movie's play state and apply it. Returns counters."""
    user_id = jellyfin.resolve_user_id()
    if not user_id:
        raise RuntimeError("no Jellyfin user (JELLYFIN_USER_ID / JELLYFIN_USERNAME)")
    states = jellyfin.list_movie_states(user_id)

    stats = {"seen": 0, "baseline": 0, "created": 0, "cancelled": 0, "unknown": 0}
    with _lock:
        db = SessionLocal()
        try:
            movies = {
                m.tmdb_id: m
                for m in db.scalars(
                    select(Movie).where(Movie.kind == "movie", Movie.tmdb_id.is_not(None))
                )
            }
            for st in states:
                movie = movies.get(_tmdb_int(st.get("tmdb_id")))
                if movie is None:
                    stats["unknown"] += 1
                    continue
                stats["seen"] += 1
                action = observe_state(db, movie, st)
                if action in stats:
                    stats[action] += 1
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()
    return stats


def observe_item(item_id: str) -> str | None:
    """Check one Jellyfin item right now (webhook path). Returns the action
    or ``None`` if the item is unknown or not a tracked movie."""
    user_id = jellyfin.resolve_user_id()
    if not user_id:
        return None
    st = jellyfin.get_movie_state(user_id, item_id)
    if not st:
        return None
    tmdb = _tmdb_int(st.get("tmdb_id"))
    if tmdb is None:
        return None
    with _lock:
        db = SessionLocal()
        try:
            movie = db.scalar(
                select(Movie).where(Movie.kind == "movie", Movie.tmdb_id == tmdb)
            )
            if movie is None:
                return None
            action = observe_state(db, movie, st, from_event=True)
            db.commit()
            return action
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()


def process_due() -> int:
    """Finish grace periods that have ended. Returns how many cycles moved
    on (to ``due`` or ``cancelled``)."""
    user_id = jellyfin.resolve_user_id()
    if not user_id:
        return 0
    moved = 0
    with _lock:
        db = SessionLocal()
        try:
            now = _now()
            due = list(
                db.scalars(
                    select(WatchEvent).where(
                        WatchEvent.state == "grace", WatchEvent.due_at <= now
                    )
                )
            )
            for ev in due:
                try:
                    st = (
                        jellyfin.get_movie_state(user_id, ev.jellyfin_item_id)
                        if ev.jellyfin_item_id else None
                    )
                    # Jellyfin marks a movie played at 90 % (MaxResumePct),
                    # so wait until the player is closed before asking
                    if st and st["played"] and jellyfin.is_playing(user_id, ev.jellyfin_item_id):
                        continue
                except Exception as exc:  # noqa: BLE001 - retry next tick
                    _warn_once("due", "Housekeeper: Jellyfin check failed: %s", exc)
                    continue
                if st and st["played"]:
                    ev.state = "due"
                    log_event(
                        "housekeeper", "jellyfin",
                        f"{ev.title}: grace period over, movie is still watched",
                        detail=f"Cycle {ev.id} → due",
                        tmdb_id=ev.tmdb_id, title=ev.title, db=db,
                    )
                else:
                    ev.state = "cancelled"
                    log_event(
                        "housekeeper", "jellyfin",
                        f"{ev.title}: no longer watched after the grace period, discarded",
                        status="warn",
                        detail=f"Cycle {ev.id} → cancelled",
                        tmdb_id=ev.tmdb_id, title=ev.title, db=db,
                    )
                moved += 1
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()
    return moved


def _loop() -> None:
    if not configured():
        logger.info(
            "Housekeeper inactive: needs JELLYFIN_URL, JELLYFIN_API_KEY and "
            "JELLYFIN_USERNAME (or JELLYFIN_USER_ID)"
        )
        return

    from . import lbsync, tgflow  # lazy: both import this module

    logger.info(
        "Housekeeper running: poll every %g s, grace %g s",
        poll_seconds(), grace_seconds(),
    )
    time.sleep(20)  # let startup settle
    next_poll = 0.0
    next_prune = 0.0
    while True:
        now = time.monotonic()
        if now >= next_poll:
            next_poll = now + poll_seconds()
            try:
                stats = poll_once()
                logger.info("Housekeeper poll: %s", stats)
            except Exception as exc:  # noqa: BLE001 - keep the loop alive
                _warn_once("poll", "Housekeeper poll failed: %s", exc)
        try:
            process_due()
        except Exception as exc:  # noqa: BLE001
            _warn_once("tick", "Housekeeper tick failed: %s", exc)
        try:
            tgflow.send_due_questions()
            tgflow.recover_stuck_deletes()
            tgflow.finish_stale_extras()
        except Exception as exc:  # noqa: BLE001
            _warn_once("tg-tick", "Housekeeper Telegram step failed: %s", exc)
        try:
            lbsync.process_pending()
        except Exception as exc:  # noqa: BLE001
            _warn_once("lb-tick", "Housekeeper Letterboxd step failed: %s", exc)
        if now >= next_prune:
            next_prune = now + 3600
            try:
                db = SessionLocal()
                try:
                    removed = prune(db)
                finally:
                    db.close()
                if removed:
                    logger.info("Event log: pruned %d old entries", removed)
            except Exception as exc:  # noqa: BLE001
                _warn_once("prune", "Event log prune failed: %s", exc)
        _wake.wait(TICK_SECONDS)   # or until wake() asks for an immediate tick
        _wake.clear()


_wake = threading.Event()


def wake() -> None:
    """Run the next Housekeeper tick now instead of after up to TICK_SECONDS."""
    _wake.set()


def start() -> None:
    threading.Thread(target=_loop, name="housekeeper-ticker", daemon=True).start()
