"""Housekeeper, Telegram part: ask for a rating, then whether to delete.

Flow of a ``WatchEvent`` (state in brackets)::

    due ──send──> "Rating?" (asked_rating)
        ──star──> "Anything else for Letterboxd?" (asked_extras: like button,
                  a plain message becomes the review text, "Fertig")
        ──Done / timeout──> "Delete movie?" (asked_delete)
        ──skip (no rating)──> "Delete movie?" (asked_delete)
        ──Keep──> kept
        ──Delete──> "Really delete?" (confirm_delete)
            ──Yes──> deleting ──> deleted (Radarr removes files + movie and
                                  adds the import exclusion; Jellyfin is told)
            ──Cancel──> back to asked_delete

Rules that keep the destructive step safe:

* Only callbacks from ``TELEGRAM_CHAT_ID`` are processed.
* Every button carries the cycle id and is only valid in the matching
  state *and* on the message that belongs to the cycle; old or repeated
  taps are answered with "already done" and change nothing.
* The state is committed before the message is edited, and all state
  lives in the database, so buttons keep working after a restart.
* Before deleting, Radarr is asked for the movie and its TMDB id must
  match the one that was watched (ids are never trusted blindly). A
  movie Radarr no longer knows counts as already deleted.
* The delete runs outside the shared lock (a big file on a NAS can take a
  while); the transient state ``deleting`` blocks a double tap, and a
  cycle stuck there after a crash is resolved by ``recover_stuck_deletes``.
"""
import logging
import os
import re
import threading
import time
from datetime import timedelta, timezone
from types import SimpleNamespace
from typing import NamedTuple

from sqlalchemy import select

from . import housekeeper, jellyfin, radarr, telegram
from .database import SessionLocal
from .eventlog import log_event
from .models import Meta, Movie, WatchEvent

logger = logging.getLogger("app.tgflow")

# Cycles that were never asked about and are older than this are dropped
# (e.g. Telegram was configured weeks after the movie was watched).
MAX_ASK_AGE = timedelta(days=14)
MAX_SENDS_PER_TICK = 3
ASYNC_DELETE = True
# A cycle stuck in "deleting" (crash mid-delete) is looked at after this long.
STUCK_DELETE_AFTER = timedelta(minutes=10)

# The Letterboxd entry is only queued once the extras step is finished, so
# like and review end up in the same diary entry. Without an answer the step
# finishes by itself after this long and the rating is sent as it is.
EXTRAS_TIMEOUT = timedelta(minutes=15)
MAX_REVIEW_CHARS = 4000

_CALLBACK_RE = re.compile(r"^([rsdclf]):(\d+)(?::(\d+|[yn]))?$")


class Reply(NamedTuple):
    """What to show after a valid tap; ``delete`` asks the caller to run the
    delete (outside the lock) once the state is committed."""
    text: str
    keyboard: list
    toast: str
    delete: bool = False


# --- texts and keyboards ---------------------------------------------------

def _title(ev) -> str:
    return f"{ev.title} ({ev.year})" if ev.year else ev.title


def _rating_text(rating) -> str:
    if rating is None:
        return "no rating"
    return f"{rating / 2:g} ★"


def _half_label(i: int) -> str:
    whole, half = divmod(i, 2)
    if whole == 0:
        return "½"
    return f"{whole}½" if half else str(whole)


def _star_label(i: int) -> str:
    """½, ★, ★½, ★★, … ★★★★★ for 1..10 half stars."""
    whole, half = divmod(i, 2)
    return "★" * whole + ("½" if half else "")


def rating_keyboard(cycle_id: int):
    stars = [(_star_label(i), f"r:{cycle_id}:{i}") for i in range(1, 11)]
    rows = [stars[i:i + 2] for i in range(0, 10, 2)]
    return rows + [[("Skip rating →", f"s:{cycle_id}")]]


def delete_keyboard(cycle_id: int):
    return [[("Delete", f"d:{cycle_id}:y"), ("Keep", f"d:{cycle_id}:n")]]


def confirm_keyboard(cycle_id: int):
    return [[("Yes, delete it", f"c:{cycle_id}:y"), ("Cancel", f"c:{cycle_id}:n")]]


def _watched_day(ev) -> str:
    """The watch day (container timezone, the diary date), e.g. 15.03.2026."""
    return ev.watched_at.replace(tzinfo=timezone.utc).astimezone().strftime("%d.%m.%Y")


def _ask_rating_text(ev) -> str:
    return f"🎬 {_title(ev)} – watched on {_watched_day(ev)}.\nRating?"


def _summary(ev) -> str:
    extra = (" · ♥" if ev.lb_like else "") + (" · Review" if ev.lb_review else "")
    return f"{_title(ev)} · {_rating_text(ev.rating)}{extra}"


def extras_keyboard(cycle_id: int, like: bool):
    return [[("♥ Liked ✓" if like else "♥ Like", f"l:{cycle_id}"),
             ("Done ✓", f"f:{cycle_id}")]]


def _extras_text(ev) -> str:
    review = ""
    if ev.lb_review:
        snippet = ev.lb_review if len(ev.lb_review) <= 200 else ev.lb_review[:200] + "…"
        review = f"\nReview: „{snippet}“"
    return (f"{_title(ev)} · {_rating_text(ev.rating)}\n"
            "Anything else for Letterboxd? Send me a message to use it as "
            "the review text, or tap ♥ Like. “Done” continues."
            f"{review}")


def _ask_delete_text(ev) -> str:
    return f"{_summary(ev)}\nDelete movie?"


def _file_size_text(db, ev) -> str:
    movie = db.get(Movie, ev.movie_id) if ev.movie_id else None
    path = movie.movie_path if movie else None
    try:
        size = os.path.getsize(path) if path else None
    except OSError:
        size = None
    if size is None:
        return ""
    return f"The file ({size / 1024 ** 3:.1f} GB) will be removed.\n"


def _confirm_text(db, ev) -> str:
    return (
        f"Really delete?\n{_title(ev)}\n"
        f"{_file_size_text(db, ev)}"
        "The movie is added to Radarr's exclusion list."
    )


def _final_text(ev, line: str) -> str:
    return f"{_summary(ev)}\n{line}"


def lb_line(ev) -> str:
    """The Letterboxd status line for a finished message ('' when nothing is
    queued or sent)."""
    what = "rating" if ev.rating is not None else "diary entry"
    return {
        "pending": f"\nLetterboxd: the {what} is queued.",
        "sent": f"\nLetterboxd: ✓ {what} sent.",
        "failed": "\nLetterboxd: ⚠️ could not be transferred.",
    }.get(ev.lb_status, "")


def _finished(ev, line: str) -> str:
    """Text of a finished message. The part without the Letterboxd line is
    kept in ``ev.tg_text`` for the later update."""
    ev.tg_text = _final_text(ev, line)
    return ev.tg_text + lb_line(ev)


def parse_callback(data: str):
    """``(action, cycle_id, arg)`` or ``None`` for anything we did not send."""
    m = _CALLBACK_RE.match(data or "")
    if not m:
        return None
    return m.group(1), int(m.group(2)), m.group(3)


# --- sending the questions -------------------------------------------------

def _send_question(ev, chat) -> dict:
    """The rating question, as a photo message with the Jellyfin cover when
    there is one; plain text otherwise (also if Telegram rejects the image)."""
    text, keyboard = _ask_rating_text(ev), rating_keyboard(ev.id)
    cover = jellyfin.get_cover(ev.jellyfin_item_id)
    if cover:
        try:
            return telegram.send_photo(chat, cover, text, keyboard)
        except telegram.TelegramError as exc:
            if exc.retry_after:
                raise
            logger.warning("Telegram: cover not accepted, sending text only: %s", exc)
    return telegram.send_message(chat, text, keyboard)


def send_due_questions() -> int:
    """Ask about cycles whose grace period is over. Returns how many were
    sent. Called from the Housekeeper tick; a no-op without Telegram.

    The lock is only held for the database work: fetching the cover and
    sending can take seconds, and button taps must not wait for that."""
    if not telegram.configured():
        return 0
    chat = telegram.chat_id()
    with housekeeper._lock:
        db = SessionLocal()
        try:
            now = housekeeper._now()
            due = []
            for ev in db.scalars(
                select(WatchEvent)
                .where(WatchEvent.state == "due")
                .order_by(WatchEvent.id)
                .limit(MAX_SENDS_PER_TICK)
            ):
                # due_at, not watched_at: a cycle started by hand for an old watch
                # is asked at once, however long ago the film was seen
                if ev.due_at < now - MAX_ASK_AGE:
                    ev.state = "cancelled"
                    log_event(
                        "housekeeper", "telegram",
                        f"{ev.title}: too long ago, no question asked",
                        status="warn",
                        detail=f"Cycle {ev.id} older than {MAX_ASK_AGE.days} days",
                        tmdb_id=ev.tmdb_id, title=ev.title, db=db,
                    )
                    db.commit()
                    continue
                due.append(SimpleNamespace(
                    id=ev.id, title=ev.title, year=ev.year, watched_at=ev.watched_at,
                    jellyfin_item_id=ev.jellyfin_item_id))
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    sent = 0
    for snap in due:
        try:
            msg = _send_question(snap, chat)   # network, deliberately outside the lock
        except telegram.TelegramError as exc:
            housekeeper._warn_once("tg-send", "Telegram send failed: %s", exc)
            if exc.retry_after:
                break
            continue
        with housekeeper._lock:
            db = SessionLocal()
            try:
                ev = db.get(WatchEvent, snap.id)
                if ev is None or ev.state != "due":
                    continue  # changed while sending; nothing to record
                ev.state = "asked_rating"
                ev.tg_chat_id = chat
                ev.tg_message_id = msg.get("message_id")
                log_event(
                    "housekeeper", "telegram",
                    f"{ev.title}: rating question sent",
                    detail=f"sendMessage → message_id {ev.tg_message_id} · Cycle {ev.id}",
                    tmdb_id=ev.tmdb_id, title=ev.title, db=db,
                )
                db.commit()  # right away: a later failure must not re-send
            except Exception:
                db.rollback()
                raise
            finally:
                db.close()
        sent += 1
        time.sleep(1)  # stay well below Telegram's per-chat rate limit
    return sent


# --- handling button taps --------------------------------------------------

def _log(db, ev, text, detail, status="ok", source="telegram"):
    log_event(
        "housekeeper", source, text, status=status, detail=detail,
        tmdb_id=ev.tmdb_id, title=ev.title, db=db,
    )


def _finish_extras(db, ev, how: str) -> None:
    """Queue the rating (with like/review) for Letterboxd and move on to the
    delete question. Caller commits."""
    ev.lb_status = "pending"
    ev.state = "asked_delete"
    bits = [b for b in (
        "♥" if ev.lb_like else "",
        f"review {len(ev.lb_review)} chars" if ev.lb_review else "") if b]
    _log(db, ev, f"{ev.title}: rating queued for Letterboxd"
         + (f" ({', '.join(bits)})" if bits else ""), how)


def _apply(db, ev, action: str, arg):
    """Apply one tap to ``ev`` (caller commits). Returns ``None`` when the tap
    is not valid in the current state, else a :class:`Reply`."""
    cid = ev.id

    if action in ("r", "s") and ev.state == "asked_rating":
        if action == "r":
            if arg is None or not arg.isdigit() or not 1 <= int(arg) <= 10:
                return None
            ev.rating = int(arg)
            ev.lb_like = False
            ev.lb_status = "none"   # queued once the extras step is finished
            ev.state = "asked_extras"
            _log(db, ev, f"{ev.title}: you chose {_rating_text(ev.rating)}",
                 f"callback r:{cid}:{ev.rating}")
            return Reply(_extras_text(ev), extras_keyboard(cid, False), _rating_text(ev.rating))
        ev.rating = None
        ev.lb_status = "pending"   # still logged in the diary, just without stars
        ev.state = "asked_delete"
        _log(db, ev, f"{ev.title}: rating skipped, diary entry without rating queued",
             f"callback s:{cid}")
        return Reply(_ask_delete_text(ev), delete_keyboard(cid), _rating_text(ev.rating))

    if action == "l" and ev.state == "asked_extras":
        ev.lb_like = not ev.lb_like
        _log(db, ev, f"{ev.title}: like {'set' if ev.lb_like else 'removed'}",
             f"callback l:{cid}")
        return Reply(_extras_text(ev), extras_keyboard(cid, ev.lb_like),
                     "♥ noted" if ev.lb_like else "Like removed")

    if action == "f" and ev.state == "asked_extras":
        _finish_extras(db, ev, f"callback f:{cid}")
        return Reply(_ask_delete_text(ev), delete_keyboard(cid), "Weiter")

    if action == "d" and ev.state == "asked_delete" and arg in ("y", "n"):
        if arg == "n":
            ev.state = "kept"
            _log(db, ev, f"{ev.title}: “Delete?” answered with Keep",
                 f"callback d:{cid}:n")
            return Reply(_finished(ev, "✅ Kept."), [], "Kept")
        ev.state = "confirm_delete"
        _log(db, ev, f"{ev.title}: delete requested, confirmation follows",
             f"callback d:{cid}:y")
        return Reply(_confirm_text(db, ev), confirm_keyboard(cid), "Please confirm")

    if action == "c" and ev.state == "confirm_delete" and arg in ("y", "n"):
        if arg == "n":
            ev.state = "asked_delete"
            _log(db, ev, f"{ev.title}: delete cancelled", f"callback c:{cid}:n")
            return Reply(_ask_delete_text(ev), delete_keyboard(cid), "Abgebrochen")
        ev.state = "deleting"
        _log(db, ev, f"{ev.title}: delete confirmed, running",
             f"callback c:{cid}:y")
        return Reply(_final_text(ev, "🗑 Deleting …"), [], "Deleting", delete=True)

    return None


def handle_callback(cb: dict) -> None:
    cb_id = cb.get("id")
    msg = cb.get("message") or {}
    chat = str((msg.get("chat") or {}).get("id", ""))
    if not telegram.configured() or chat != telegram.chat_id():
        housekeeper._warn_once("tg-foreign", "Telegram: ignored a button tap from another chat")
        return

    parsed = parse_callback(cb.get("data"))
    if parsed is None:
        _answer(cb_id, "Unbekannte Aktion")
        return
    action, cycle_id, arg = parsed

    # Stop the button's spinner at once when the lock is busy (the Housekeeper
    # may be mid-tick): the tap has arrived, the message follows.
    answered = False
    if not housekeeper._lock.acquire(timeout=0.5):
        _answer(cb_id, "⏳")
        answered = True
        housekeeper._lock.acquire()
    outcome = None
    try:
        db = SessionLocal()
        try:
            ev = db.get(WatchEvent, cycle_id)
            if ev is not None and ev.tg_message_id == msg.get("message_id"):
                outcome = _apply(db, ev, action, arg)
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()
    finally:
        housekeeper._lock.release()

    # Network calls happen outside the lock, after the state is committed.
    if outcome is None:
        if not answered:
            _answer(cb_id, "Bereits erledigt")
        return
    if not answered:
        _answer(cb_id, outcome.toast)
    _edit(chat, msg.get("message_id"), outcome.text, outcome.keyboard)
    if outcome.delete:
        if ASYNC_DELETE:  # a slow delete (big file on a NAS) must not block the next taps
            threading.Thread(target=_run_delete, args=(cycle_id, chat, msg.get("message_id")),
                             name="tg-delete", daemon=True).start()
        else:
            _run_delete(cycle_id, chat, msg.get("message_id"))


def _edit(chat, message_id, text, keyboard) -> None:
    """Update the question message. A dropped connection is retried (editing
    is idempotent); if the message still cannot be edited, the new text goes
    out as a fresh message so the next question is never lost."""
    exc = None
    for attempt in range(3):
        try:
            telegram.edit_message(chat, message_id, text, keyboard)
            return
        except telegram.TelegramError as e:
            exc = e
            if e.code is not None:  # Telegram answered and said no: retrying will not help
                break
            time.sleep(1.5)
    logger.warning("Telegram: could not update message: %s", exc)
    try:
        telegram.send_message(chat, text, keyboard or None)
    except telegram.TelegramError as e:
        logger.warning("Telegram: could not send the follow-up either: %s", e)


def _answer(cb_id, text) -> None:
    try:
        telegram.answer_callback(cb_id, text)
    except telegram.TelegramError as exc:
        logger.warning("Telegram: could not answer callback: %s", exc)


def handle_message(msg: dict) -> None:
    """A plain message from the configured chat is the review text of the
    cycle that is in the extras step (if any). Everything else is ignored."""
    chat = str((msg.get("chat") or {}).get("id", ""))
    text = (msg.get("text") or "").strip()
    if not telegram.configured() or chat != telegram.chat_id() or not text or text.startswith("/"):
        return
    target = None
    with housekeeper._lock:
        db = SessionLocal()
        try:
            ev = db.scalar(select(WatchEvent).where(
                WatchEvent.state == "asked_extras", WatchEvent.tg_message_id.is_not(None)
            ).order_by(WatchEvent.id.desc()))
            if ev is None:
                return
            ev.lb_review = text[:MAX_REVIEW_CHARS]
            _log(db, ev, f"{ev.title}: review text received ({len(ev.lb_review)} chars)",
                 f"message in chat · Cycle {ev.id}")
            target = (ev.tg_chat_id or chat, ev.tg_message_id, _extras_text(ev),
                      extras_keyboard(ev.id, bool(ev.lb_like)))
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()
    _edit(*target)


def finish_stale_extras() -> int:
    """Finish extras steps nobody answered, so the rating is not held back
    forever. Returns how many were finished."""
    done = []
    with housekeeper._lock:
        db = SessionLocal()
        try:
            cutoff = housekeeper._now() - EXTRAS_TIMEOUT
            for ev in db.scalars(select(WatchEvent).where(
                    WatchEvent.state == "asked_extras", WatchEvent.updated_at < cutoff)):
                _finish_extras(db, ev, f"timeout after {int(EXTRAS_TIMEOUT.total_seconds() // 60)} min")
                done.append((ev.tg_chat_id, ev.tg_message_id, _ask_delete_text(ev), delete_keyboard(ev.id)))
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()
    for chat, message_id, text, keyboard in done:
        if chat and message_id:
            _edit(chat, message_id, text, keyboard)
    return len(done)


def handle_update(update: dict) -> None:
    cb = update.get("callback_query")
    if cb:
        handle_callback(cb)
    elif update.get("message"):
        handle_message(update["message"])


# --- deleting --------------------------------------------------------------

def _execute_delete(snap: dict) -> dict:
    """Do the delete in Radarr, then tell Jellyfin. No database access.

    Returns ``{"status": "deleted" | "gone" | "error", ...}``; ``detail``
    describes the Radarr call for the logbook.
    """
    try:
        if not radarr.radarr_configured():
            return {"status": "error", "error": "Radarr is not configured"}
        arr_id = snap["arr_id"]
        tmdb = snap["tmdb_id"]
        if arr_id:
            movie = radarr.get_movie(arr_id)
            if movie is None:
                return {"status": "gone", "arr_id": arr_id}
            if tmdb and movie.get("tmdbId") != tmdb:
                return {"status": "error",
                        "error": "The Radarr id belongs to a different movie, nothing deleted"}
        else:
            found = radarr.find_by_tmdb(tmdb) if tmdb else []
            if not found:
                return {"status": "gone", "arr_id": None}
            if len(found) > 1:
                return {"status": "error",
                        "error": "Several movies with this TMDB id in Radarr, nothing deleted"}
            arr_id = found[0]["id"]
        radarr.delete_movie(arr_id)
    except Exception as exc:  # noqa: BLE001 - reported to the user, state stays retryable
        return {"status": "error", "error": str(exc)[:200] or type(exc).__name__}

    # The parameter name for the exclusion differs between Radarr versions, so
    # do not trust it blindly: look the movie up on the exclusion list.
    # Radarr may write the exclusion slightly after the DELETE returns, so
    # re-check a few times before calling it missing.
    on_list = None
    if tmdb:
        for attempt in range(4):
            try:
                on_list = tmdb in radarr.exclusion_tmdb_ids()
            except Exception:  # noqa: BLE001 - unknown, not an error
                on_list = None
                break
            if on_list:
                break
            if attempt < 3:
                time.sleep(1.5)

    jf_ok = jellyfin.notify_media_deleted(snap.get("jellyfin_path"))
    return {
        "status": "deleted", "arr_id": arr_id, "jellyfin": jf_ok, "exclusion": on_list,
        "detail": f"DELETE /movie/{arr_id}?deleteFiles=true&addImportExclusion=true → 200"
                  + {True: " · exclusion confirmed", False: " · NOT on the exclusion list",
                     None: ""}[on_list],
    }


def _deleted_text(ev, gone: bool, exclusion=None) -> str:
    line = ("The movie was already gone from Radarr."
            if gone else "🗑 Deleted (Radarr, exclusion list).")
    if exclusion is False:
        line = ("🗑 Deleted (Radarr).\n⚠️ Not found on the exclusion list, "
                "please check Radarr.")
    return _finished(ev, line)


def _finish_delete(db, ev, result: dict):
    """Record the outcome of a delete (caller commits). Returns the message
    ``(text, keyboard)``."""
    status = result["status"]
    if status in ("deleted", "gone"):
        ev.state = "deleted"
        if status == "deleted":
            _log(db, ev, f"{ev.title} deleted from Radarr", result["detail"], source="radarr",
                 status="warn" if result["exclusion"] is False else "ok")
            log_event(
                "housekeeper", "jellyfin",
                f"{ev.title}: Jellyfin library updated"
                if result["jellyfin"] else f"{ev.title}: Jellyfin unreachable",
                status="ok" if result["jellyfin"] else "warn",
                detail="POST /Library/Media/Updated · UpdateType=Deleted",
                tmdb_id=ev.tmdb_id, title=ev.title, db=db,
            )
        else:
            _log(db, ev, f"{ev.title}: already gone from Radarr",
                 "nothing to delete", status="warn", source="radarr")
        return _deleted_text(ev, gone=status == "gone",
                             exclusion=result.get("exclusion")), []
    ev.state = "confirm_delete"
    log_event(
        "housekeeper", "radarr", f"{ev.title}: delete failed",
        status="err", detail=result["error"],
        tmdb_id=ev.tmdb_id, title=ev.title, db=db,
    )
    text = (f"{_title(ev)}\n⚠️ Delete failed: {result['error']}\n"
            "Please check Radarr and confirm again.")
    return text, confirm_keyboard(ev.id)


def _run_delete(cycle_id: int, chat, message_id) -> None:
    with housekeeper._lock:
        db = SessionLocal()
        try:
            ev = db.get(WatchEvent, cycle_id)
            if ev is None or ev.state != "deleting":
                return
            snap = {"arr_id": ev.arr_id, "tmdb_id": ev.tmdb_id,
                    "jellyfin_path": ev.jellyfin_path}
        finally:
            db.close()

    result = _execute_delete(snap)   # network, deliberately outside the lock

    with housekeeper._lock:
        db = SessionLocal()
        try:
            ev = db.get(WatchEvent, cycle_id)
            text, keyboard = _finish_delete(db, ev, result)
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()
    _edit(chat, message_id, text, keyboard)


def recover_stuck_deletes() -> int:
    """Resolve cycles left in ``deleting`` (e.g. the container restarted
    mid-delete): if Radarr no longer has the movie it was deleted, otherwise
    the user may confirm again. Returns how many were resolved."""
    if not radarr.radarr_configured():
        return 0
    resolved = 0
    with housekeeper._lock:
        db = SessionLocal()
        try:
            cutoff = housekeeper._now() - STUCK_DELETE_AFTER
            stuck = list(db.scalars(select(WatchEvent).where(
                WatchEvent.state == "deleting", WatchEvent.updated_at < cutoff)))
            for ev in stuck:
                try:
                    movie = radarr.get_movie(ev.arr_id) if ev.arr_id else None
                except Exception as exc:  # noqa: BLE001 - try again next tick
                    housekeeper._warn_once("tg-recover", "Delete recovery: Radarr check failed: %s", exc)
                    continue
                if movie is None:
                    ev.state = "deleted"
                    _log(db, ev, f"{ev.title}: delete was interrupted, movie is gone from Radarr",
                         f"Cycle {ev.id} → deleted", status="warn", source="radarr")
                else:
                    ev.state = "confirm_delete"
                    _log(db, ev, f"{ev.title}: delete was interrupted, movie is still in Radarr",
                         f"Cycle {ev.id} → confirm_delete", status="warn", source="radarr")
                resolved += 1
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()
    return resolved


# --- long polling ----------------------------------------------------------

_OFFSET_KEY = "tg_update_offset"


def _load_offset() -> int:
    db = SessionLocal()
    try:
        row = db.get(Meta, _OFFSET_KEY)
        return int(row.value) if row and row.value else 0
    except ValueError:
        return 0
    finally:
        db.close()


def _save_offset(offset: int) -> None:
    db = SessionLocal()
    try:
        row = db.get(Meta, _OFFSET_KEY)
        if row is None:
            db.add(Meta(key=_OFFSET_KEY, value=str(offset)))
        else:
            row.value = str(offset)
        db.commit()
    finally:
        db.close()


def _poll_loop() -> None:
    if not telegram.configured():
        logger.info("Telegram inactive: needs TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID")
        return
    logger.info("Telegram polling started")
    offset = _load_offset()
    while True:
        try:
            updates = telegram.get_updates(offset)
        except telegram.TelegramError as exc:
            hint = " (another getUpdates client or a webhook uses this bot)" if exc.code == 409 else ""
            housekeeper._warn_once("tg-poll", "Telegram getUpdates failed: %s%s", exc, hint)
            time.sleep(min(60, exc.retry_after or 10))
            continue
        for update in updates:
            offset = max(offset, update["update_id"] + 1)
            try:
                handle_update(update)
            except Exception as exc:  # noqa: BLE001 - keep polling
                logger.warning("Telegram update failed: %s", exc)
        if updates:
            try:
                _save_offset(offset)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Could not save Telegram offset: %s", exc)


def start() -> None:
    threading.Thread(target=_poll_loop, name="telegram-poller", daemon=True).start()
