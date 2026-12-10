"""Housekeeper, Telegram part: ask for a rating, then whether to delete.

Flow of a ``WatchEvent`` (state in brackets); every step has a Back button::

    due ──send──> "What do you want to do?" (asked_rating)
        ──Rate──────────> date (asked_date) ──> stars (asked_stars)
                          ──> like / review (asked_extras) ──> "Delete movie?"
        ──Just watched──> date (asked_date) ──> "Delete movie?" (asked_delete)
        ──Only delete───> "Really delete?" (confirm_delete), nothing is logged

    date: the detected day, another day (asked_other_date: yesterday, a week
          ago or a message DD.MM.YYYY) or no date
    "Delete movie?" ──Keep──> kept
                    ──Delete──> "Really delete?" ──Yes──> deleting ──> deleted

The Letterboxd entry is queued only on Keep or on the confirmed delete, so
Back can still change everything. Left unanswered it is queued after
``EXTRAS_TIMEOUT``; from then on the answers can no longer be changed.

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
from datetime import date, datetime, timedelta, timezone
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

# Without an answer to the like/review or delete question the Letterboxd entry
# is queued as it is after this long.
EXTRAS_TIMEOUT = timedelta(minutes=15)
MAX_REVIEW_CHARS = 4000

_CALLBACK_RE = re.compile(r"^([bcdflprtx]):(\d+)(?::(\d+|[a-z]))?$")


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


def _star_label(i: int) -> str:
    """½, ★, ★½, ★★, … ★★★★★ for 1..10 half stars."""
    whole, half = divmod(i, 2)
    return "★" * whole + ("½" if half else "")


def _back(cycle_id: int):
    return [("← Back", f"b:{cycle_id}")]


def choose_keyboard(cycle_id: int):
    return [[("★ Rate", f"p:{cycle_id}:r")],
            [("👁 Just watched", f"p:{cycle_id}:w")],
            [("🗑 Only delete", f"x:{cycle_id}")]]


def date_keyboard(cycle_id: int, detected: str):
    return [[(f"📅 {detected}", f"t:{cycle_id}:d")],
            [("🗓 Other date", f"t:{cycle_id}:o")],
            [("∅ No date", f"t:{cycle_id}:n")],
            _back(cycle_id)]


def other_date_keyboard(cycle_id: int):
    return [[("Yesterday", f"t:{cycle_id}:y"), ("A week ago", f"t:{cycle_id}:w")],
            _back(cycle_id)]


def stars_keyboard(cycle_id: int):
    stars = [(_star_label(i), f"r:{cycle_id}:{i}") for i in range(1, 11)]
    return [stars[i:i + 2] for i in range(0, 10, 2)] + [_back(cycle_id)]


def delete_keyboard(cycle_id: int, back: bool):
    rows = [[("✅ Keep", f"d:{cycle_id}:n"), ("🗑 Delete", f"d:{cycle_id}:y")]]
    return rows + [_back(cycle_id)] if back else rows


def confirm_keyboard(cycle_id: int):
    return [[("Yes, delete it", f"c:{cycle_id}:y")], _back(cycle_id)]


def _watched_day(ev) -> str:
    """The watch day (container timezone, the diary date), e.g. 15.03.2026."""
    return ev.watched_at.replace(tzinfo=timezone.utc).astimezone().strftime("%d.%m.%Y")


def _day_text(dt) -> str:
    return dt.replace(tzinfo=timezone.utc).astimezone().strftime("%d.%m.%Y")


def _day_label(dt) -> str:
    """The day for a question or button: today's date is marked as such. Not
    for finished messages, which stay in the chat long after "today"."""
    text = _day_text(dt)
    return f"{text} (today)" if text == date.today().strftime("%d.%m.%Y") else text


def _noon(day: date) -> datetime:
    """A picked day as a naive timestamp (noon: same day in any timezone)."""
    return datetime(day.year, day.month, day.day, 12)


def parse_day(text: str):
    """``DD.MM.YYYY`` (not in the future) as a timestamp, else ``None``."""
    try:
        day = datetime.strptime(text.strip(), "%d.%m.%Y").date()
    except ValueError:
        return None
    if day.year < 1890 or day > date.today():
        return None
    return _noon(day)


def _summary(ev, day=_day_text) -> str:
    """The title with everything chosen so far."""
    if ev.lb_status == "skipped":
        return f"{_title(ev)} · not logged"
    bits = [_title(ev)]
    if ev.rating is not None:
        bits.append(_rating_text(ev.rating))
    if ev.lb_like:
        bits.append("♥")
    if ev.lb_review:
        bits.append("Review")
    bits.append("no date" if ev.lb_no_date else day(ev.lb_date or ev.watched_at))
    return " · ".join(bits)


def extras_keyboard(cycle_id: int, like: bool):
    return [[("♥ Liked ✓" if like else "♥ Like", f"l:{cycle_id}"),
             ("Done ✓", f"f:{cycle_id}")],
            _back(cycle_id)]


def _extras_text(ev) -> str:
    review = ""
    if ev.lb_review:
        snippet = ev.lb_review if len(ev.lb_review) <= 200 else ev.lb_review[:200] + "…"
        review = f"\nReview: „{snippet}“"
    return (f"{_summary(ev, _day_label)}\n"
            "Like it, or send me a message as a review. Both optional."
            f"{review}")


def _screen(ev):
    """``(text, keyboard)`` of the step the cycle is in."""
    cid, state = ev.id, ev.state
    if state == "asked_rating":
        return (f"🎬 {_title(ev)} – watched on {_day_label(ev.watched_at)}.\nWhat do you want to do?",
                choose_keyboard(cid))
    if state == "asked_date":
        return f"{_title(ev)}\nWhen did you watch it?", date_keyboard(cid, _day_label(ev.watched_at))
    if state == "asked_other_date":
        return (f"{_title(ev)}\nPick a day, or send me a date as DD.MM.YYYY.",
                other_date_keyboard(cid))
    if state == "asked_stars":
        return f"{_summary(ev, _day_label)}\nHow many stars?", stars_keyboard(cid)
    if state == "asked_extras":
        return _extras_text(ev), extras_keyboard(cid, bool(ev.lb_like))
    return (f"{_summary(ev, _day_label)}\nDelete movie?",
            delete_keyboard(cid, back=ev.lb_status == "none"))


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
    what = ("rating" if ev.rating is not None
            else "watched mark" if ev.lb_no_date else "diary entry")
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
    """The first question, as a photo message with the Jellyfin cover when
    there is one; plain text otherwise (also if Telegram rejects the image)."""
    text = f"🎬 {_title(ev)} – watched on {_day_label(ev.watched_at)}.\nWhat do you want to do?"
    keyboard = choose_keyboard(ev.id)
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
                    f"{ev.title}: question sent",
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


def _queue(db, ev, how: str) -> None:
    """Queue the Letterboxd entry, once. Caller commits."""
    if ev.lb_status != "none":
        return   # already queued or sent, or nothing is to be logged
    ev.lb_status = "pending"
    what = ("rating" if ev.rating is not None
            else "watched mark" if ev.lb_no_date else "diary entry")
    bits = [b for b in (
        "♥" if ev.lb_like else "",
        f"review {len(ev.lb_review)} chars" if ev.lb_review else "") if b]
    _log(db, ev, f"{ev.title}: {what} queued for Letterboxd"
         + (f" ({', '.join(bits)})" if bits else ""), how)


def _reply(ev, toast: str) -> Reply:
    return Reply(*_screen(ev), toast)


def _set_date(ev, day, no_date: bool = False) -> Reply:
    ev.lb_date, ev.lb_no_date = day, no_date
    ev.state = "asked_stars" if ev.tg_path == "rate" else "asked_delete"
    return _reply(ev, "No date" if no_date else _day_text(day or ev.watched_at))


def _go_back(ev):
    """The step before the current one, or ``None`` if there is no way back."""
    state = ev.state
    if state == "confirm_delete":
        if ev.tg_path == "delete":
            ev.lb_status = "none"
            return "asked_rating"
        return "asked_delete"
    if state == "asked_delete":
        if ev.lb_status != "none":
            return None
        return "asked_extras" if ev.tg_path == "rate" else "asked_date"
    return {
        "asked_date": "asked_rating",
        "asked_other_date": "asked_date",
        "asked_stars": "asked_date",
        "asked_extras": "asked_stars",
    }.get(state)


def _apply(db, ev, action: str, arg):
    """Apply one tap to ``ev`` (caller commits). Returns ``None`` when the tap
    is not valid in the current state, else a :class:`Reply`."""
    cid = ev.id
    how = f"callback {action}:{cid}" + (f":{arg}" if arg else "")

    if action == "b":
        previous = _go_back(ev)
        if previous is None:
            return None
        ev.state = previous
        return _reply(ev, "Back")

    if action == "p" and ev.state == "asked_rating" and arg in ("r", "w"):
        ev.tg_path = "rate" if arg == "r" else "watched"
        if arg == "w":   # may be left over from going back out of "Rate"
            ev.rating, ev.lb_like, ev.lb_review = None, None, None
        ev.state = "asked_date"
        _log(db, ev, f"{ev.title}: you chose {'Rate' if arg == 'r' else 'Just watched'}", how)
        return _reply(ev, "OK")

    if action == "x" and ev.state == "asked_rating":
        ev.tg_path = "delete"
        ev.rating, ev.lb_like, ev.lb_review = None, None, None
        ev.lb_status = "skipped"   # no diary entry at all
        ev.state = "confirm_delete"   # deleting always needs a confirmation
        _log(db, ev, f"{ev.title}: delete without logging requested, confirmation follows", how)
        return Reply(_confirm_text(db, ev), confirm_keyboard(cid), "Please confirm")

    if action == "t" and ev.state == "asked_date":
        if arg == "o":
            ev.state = "asked_other_date"
            return _reply(ev, "OK")
        if arg == "d":
            return _set_date(ev, None)
        if arg == "n":
            return _set_date(ev, None, no_date=True)
        return None

    if action == "t" and ev.state == "asked_other_date" and arg in ("y", "w"):
        return _set_date(ev, _noon(date.today() - timedelta(days=1 if arg == "y" else 7)))

    if action == "r" and ev.state == "asked_stars":
        if arg is None or not arg.isdigit() or not 1 <= int(arg) <= 10:
            return None
        ev.rating = int(arg)
        ev.state = "asked_extras"
        _log(db, ev, f"{ev.title}: you chose {_rating_text(ev.rating)}", how)
        return _reply(ev, _rating_text(ev.rating))

    if action == "l" and ev.state == "asked_extras":
        ev.lb_like = not ev.lb_like
        _log(db, ev, f"{ev.title}: like {'set' if ev.lb_like else 'removed'}", how)
        return _reply(ev, "♥ noted" if ev.lb_like else "Like removed")

    if action == "f" and ev.state == "asked_extras":
        ev.state = "asked_delete"
        return _reply(ev, "Done")

    if action == "d" and ev.state == "asked_delete" and arg in ("y", "n"):
        if arg == "n":
            ev.state = "kept"
            _log(db, ev, f"{ev.title}: “Delete?” answered with Keep", how)
            _queue(db, ev, how)
            return Reply(_finished(ev, "✅ Kept."), [], "Kept")
        ev.state = "confirm_delete"
        _log(db, ev, f"{ev.title}: delete requested, confirmation follows", how)
        return Reply(_confirm_text(db, ev), confirm_keyboard(cid), "Please confirm")

    if action == "c" and ev.state == "confirm_delete" and arg == "y":
        ev.state = "deleting"
        _log(db, ev, f"{ev.title}: delete confirmed, running", how)
        _queue(db, ev, how)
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
    """A plain message from the configured chat is the date or the review text
    of the cycle that is waiting for one. Everything else is ignored."""
    chat = str((msg.get("chat") or {}).get("id", ""))
    text = (msg.get("text") or "").strip()
    if not telegram.configured() or chat != telegram.chat_id() or not text or text.startswith("/"):
        return
    target = None
    with housekeeper._lock:
        db = SessionLocal()
        try:
            ev = db.scalar(select(WatchEvent).where(
                WatchEvent.state.in_(("asked_other_date", "asked_extras")),
                WatchEvent.tg_message_id.is_not(None),
            ).order_by(WatchEvent.updated_at.desc()))   # the one tapped last
            if ev is None:
                return
            if ev.state == "asked_other_date":
                day = parse_day(text)
                if day is None:
                    screen = _screen(ev)
                    screen = (screen[0] + "\n⚠️ Not a valid date (not in the future).", screen[1])
                else:
                    reply = _set_date(ev, day)
                    screen = (reply.text, reply.keyboard)
            else:
                ev.lb_review = text[:MAX_REVIEW_CHARS]
                _log(db, ev, f"{ev.title}: review text received ({len(ev.lb_review)} chars)",
                     f"message in chat · Cycle {ev.id}")
                screen = _screen(ev)
            target = (ev.tg_chat_id or chat, ev.tg_message_id, *screen)
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()
    _edit(*target)


def finish_stale_extras() -> int:
    """Queue what was answered when the like/review or delete question stays
    open, so a rating is not held back forever. Returns how many."""
    done, count = [], 0
    with housekeeper._lock:
        db = SessionLocal()
        try:
            cutoff = housekeeper._now() - EXTRAS_TIMEOUT
            for ev in db.scalars(select(WatchEvent).where(
                    WatchEvent.state.in_(("asked_extras", "asked_delete", "confirm_delete")),
                    WatchEvent.lb_status == "none", WatchEvent.updated_at < cutoff)):
                _queue(db, ev, f"timeout after {int(EXTRAS_TIMEOUT.total_seconds() // 60)} min")
                if ev.state == "asked_extras":
                    ev.state = "asked_delete"
                if ev.state == "asked_delete":   # the Back button is gone now
                    done.append((ev.tg_chat_id, ev.tg_message_id, *_screen(ev)))
                count += 1
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()
    for chat, message_id, text, keyboard in done:
        if chat and message_id:
            _edit(chat, message_id, text, keyboard)
    return count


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
