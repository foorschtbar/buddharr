"""Housekeeper phase 2: Telegram questions, button handling, client safety."""
from datetime import datetime, timedelta

import pytest
import requests
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import eventlog, housekeeper, jellyfin, radarr, telegram, tgflow
from app.database import Base
from app.models import EventLog, Meta, Movie, WatchEvent

CHAT = "42"


@pytest.fixture
def db(monkeypatch):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False)
    for mod in (housekeeper, tgflow, eventlog):
        monkeypatch.setattr(mod, "SessionLocal", Session)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:SECRET-TOKEN")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", CHAT)
    monkeypatch.setattr(tgflow.time, "sleep", lambda s: None)
    monkeypatch.setattr(tgflow, "ASYNC_DELETE", False)
    session = Session()
    yield session
    session.close()


class FakeTelegram:
    def __init__(self, monkeypatch):
        self.sent, self.edits, self.answers = [], [], []
        self.fail = None
        monkeypatch.setattr(telegram, "send_message", self.send_message)
        monkeypatch.setattr(telegram, "edit_message", self.edit_message)
        monkeypatch.setattr(telegram, "answer_callback", self.answer_callback)

    def send_message(self, chat, text, keyboard=None):
        if self.fail:
            raise self.fail
        self.sent.append((chat, text, keyboard))
        return {"message_id": 100 + len(self.sent)}

    def edit_message(self, chat, message_id, text, keyboard=None):
        self.edits.append((chat, message_id, text, keyboard))

    def answer_callback(self, cb_id, text=None):
        self.answers.append((cb_id, text))


@pytest.fixture
def tg(monkeypatch):
    return FakeTelegram(monkeypatch)


class FakeRadarr:
    """Radarr and the Jellyfin notification, with a record of what happened."""

    def __init__(self, monkeypatch):
        self.movies = {1: {"id": 1, "tmdbId": 603}}
        self.by_tmdb = []
        self.deleted = []
        self.jf_notified = []
        self.jf_ok = True
        self.fail_delete = None
        self.configured = True
        self.down = False
        self.exclusions = set()
        self.no_exclusion = False       # Radarr ignores the exclusion parameter
        self.exclusion_check_fails = False
        monkeypatch.setattr(radarr, "radarr_configured", lambda: self.configured)
        monkeypatch.setattr(radarr, "exclusion_tmdb_ids", self.exclusion_ids)
        monkeypatch.setattr(radarr, "get_movie", self.get_movie)
        monkeypatch.setattr(radarr, "find_by_tmdb", lambda t: self.by_tmdb)
        monkeypatch.setattr(radarr, "delete_movie", self.delete_movie)
        monkeypatch.setattr(jellyfin, "notify_media_deleted", self.notify)

    def get_movie(self, arr_id):
        if self.down:
            raise RuntimeError("connection refused")
        return self.movies.get(arr_id)

    def delete_movie(self, arr_id, **kw):
        if self.fail_delete:
            raise self.fail_delete
        self.deleted.append(arr_id)
        movie = self.movies.pop(arr_id, None)
        if movie and not self.no_exclusion:
            self.exclusions.add(movie["tmdbId"])

    def exclusion_ids(self):
        if self.exclusion_check_fails:
            raise RuntimeError("timeout")
        return self.exclusions

    def notify(self, path):
        self.jf_notified.append(path)
        return self.jf_ok


@pytest.fixture
def rd(monkeypatch):
    return FakeRadarr(monkeypatch)


def confirming(db, **kw):
    """A cycle waiting for the final "Yes, delete it" on message 101."""
    ev = add_cycle(db, state="confirm_delete", **kw)
    ev.tg_message_id = 101
    ev.arr_id = 1
    ev.jellyfin_path = "/media/m.mkv"
    db.commit()
    return ev


def add_cycle(db, state="due", watched_at=None, movie_path=None):
    movie = db.scalar(select(Movie).where(Movie.tmdb_id == 603))
    if movie is None:
        movie = Movie(kind="movie", arr_id=1, tmdb_id=603, title="Dune", year=2021,
                      movie_path=movie_path)
        db.add(movie)
        db.commit()
    ev = WatchEvent(movie_id=movie.id, tmdb_id=603, title="Dune", year=2021,
                    watched_at=watched_at or datetime.utcnow(),
                    due_at=datetime.utcnow(), state=state)
    db.add(ev)
    db.commit()
    return ev


def tap(data, message_id, chat=CHAT, cb_id="cb1"):
    tgflow.handle_callback({"id": cb_id, "data": data,
                            "message": {"message_id": message_id, "chat": {"id": int(chat)}}})


def asked(db, tg):
    """A cycle that has been asked (message id 101)."""
    ev = add_cycle(db)
    assert tgflow.send_due_questions() == 1
    db.refresh(ev)
    return ev


# --- sending ---------------------------------------------------------------

def test_due_cycle_gets_the_rating_question(db, tg):
    ev = asked(db, tg)
    assert ev.state == "asked_rating" and ev.tg_chat_id == CHAT and ev.tg_message_id == 101
    chat, text, kb = tg.sent[0]
    assert chat == CHAT and "Dune (2021)" in text and "What do you want to do?" in text
    assert "watched on " in text and str(datetime.utcnow().year) in text
    assert [d for row in kb for _, d in row] == [f"p:{ev.id}:r", f"p:{ev.id}:w", f"x:{ev.id}"]


def test_question_is_a_photo_with_the_jellyfin_cover(db, tg, monkeypatch):
    photos = []
    monkeypatch.setattr(tgflow.jellyfin, "get_cover", lambda item: b"JPEG")
    monkeypatch.setattr(telegram, "send_photo",
                        lambda chat, photo, caption, kb=None: photos.append((photo, caption, kb))
                        or {"message_id": 7})
    ev = add_cycle(db)
    ev.state = "due"
    db.commit()
    assert tgflow.send_due_questions() == 1
    assert photos and photos[0][0] == b"JPEG" and "What do you want to do?" in photos[0][1] and not tg.sent
    db.refresh(ev)
    assert ev.tg_message_id == 7


def test_question_falls_back_to_text_when_the_photo_is_rejected(db, tg, monkeypatch):
    def boom(*a, **k):
        raise telegram.TelegramError("Bad Request: wrong file")
    monkeypatch.setattr(tgflow.jellyfin, "get_cover", lambda item: b"JPEG")
    monkeypatch.setattr(telegram, "send_photo", boom)
    ev = add_cycle(db)
    ev.state = "due"
    db.commit()
    assert tgflow.send_due_questions() == 1 and len(tg.sent) == 1


def test_nothing_is_sent_without_telegram_config(db, tg, monkeypatch):
    ev = add_cycle(db)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN")
    assert tgflow.send_due_questions() == 0
    db.refresh(ev)
    assert ev.state == "due" and tg.sent == []


def test_failed_send_keeps_the_cycle_due_for_the_next_tick(db, tg):
    ev = add_cycle(db)
    tg.fail = telegram.TelegramError("Bad Gateway")
    assert tgflow.send_due_questions() == 0
    db.refresh(ev)
    assert ev.state == "due" and ev.tg_message_id is None


def test_rate_limit_stops_the_batch(db, tg):
    add_cycle(db)
    tg.fail = telegram.TelegramError("Too Many Requests", code=429, retry_after=7)
    assert tgflow.send_due_questions() == 0


def test_stale_due_cycle_is_dropped_without_asking(db, tg):
    ev = add_cycle(db, watched_at=datetime.utcnow() - timedelta(days=20))
    ev.due_at = datetime.utcnow() - timedelta(days=20)
    db.commit()
    assert tgflow.send_due_questions() == 0
    db.refresh(ev)
    assert ev.state == "cancelled" and tg.sent == []


# --- the full flow ---------------------------------------------------------

def test_rate_then_keep(db, tg):
    ev = asked(db, tg)
    rate(ev, 7)
    tap(f"f:{ev.id}", 101)
    db.refresh(ev)
    # nothing is queued before the last answer
    assert ev.state == "asked_delete" and ev.lb_status == "none"
    _, _, text, kb = tg.edits[-1]
    assert "3.5 ★" in text and "Delete movie?" in text
    assert [d for row in kb for _, d in row] == [f"d:{ev.id}:n", f"d:{ev.id}:y", f"b:{ev.id}"]

    tap(f"d:{ev.id}:n", 101)
    db.refresh(ev)
    assert ev.state == "kept" and ev.lb_status == "pending" and ev.rating == 7
    assert tg.edits[-1][3] == [] and "Kept" in tg.edits[-1][2]


def test_back_walks_through_every_step(db, tg):
    ev = asked(db, tg)
    rate(ev, 7)
    tap(f"f:{ev.id}", 101)
    tap(f"d:{ev.id}:y", 101)
    seen = []
    for _ in range(5):
        tap(f"b:{ev.id}", 101)
        db.refresh(ev)
        seen.append(ev.state)
    assert seen == ["asked_delete", "asked_extras", "asked_stars", "asked_date", "asked_rating"]
    assert ev.lb_status == "none"


def test_just_watched_without_a_date(db, tg):
    ev = asked(db, tg)
    tap(f"p:{ev.id}:w", 101)
    tap(f"t:{ev.id}:n", 101)
    db.refresh(ev)
    assert ev.state == "asked_delete" and ev.lb_no_date and "no date" in tg.edits[-1][2]
    tap(f"d:{ev.id}:n", 101)
    db.refresh(ev)
    assert ev.state == "kept" and ev.lb_status == "pending" and ev.rating is None


def test_other_date_by_message(db, tg):
    ev = asked(db, tg)
    tap(f"p:{ev.id}:w", 101)
    tap(f"t:{ev.id}:o", 101)
    message("31.02.2024")
    assert "Not a valid date" in tg.edits[-1][2]
    message("12.03.2024")
    db.refresh(ev)
    assert ev.state == "asked_delete" and ev.lb_date == datetime(2024, 3, 12, 12)
    assert "12.03.2024" in tg.edits[-1][2]


def test_todays_date_is_marked_but_not_in_the_finished_message(db, tg):
    ev = asked(db, tg)
    assert "(today)" in tg.sent[0][1]
    tap(f"p:{ev.id}:w", 101)
    assert "(today)" in tg.edits[-1][3][0][0][0]
    tap(f"t:{ev.id}:d", 101)
    assert "(today)" in tg.edits[-1][2]
    tap(f"d:{ev.id}:n", 101)
    assert "(today)" not in tg.edits[-1][2]


def test_only_delete_logs_nothing(db, tg, rd):
    ev = asked(db, tg)
    ev.arr_id = 1
    db.commit()
    tap(f"x:{ev.id}", 101)
    db.refresh(ev)
    assert ev.state == "confirm_delete" and ev.lb_status == "skipped" and rd.deleted == []
    tap(f"c:{ev.id}:y", 101)
    db.refresh(ev)
    assert ev.state == "deleted" and rd.deleted == [1] and ev.lb_status == "skipped"
    assert "not logged" in tg.edits[-1][2] and "Letterboxd" not in tg.edits[-1][2]


def test_back_from_only_delete_returns_to_the_first_question(db, tg):
    ev = asked(db, tg)
    tap(f"x:{ev.id}", 101)
    tap(f"b:{ev.id}", 101)
    db.refresh(ev)
    assert ev.state == "asked_rating" and ev.lb_status == "none"


def test_unanswered_delete_question_queues_the_entry_and_removes_back(db, tg):
    ev = asked(db, tg)
    tap(f"p:{ev.id}:w", 101)
    tap(f"t:{ev.id}:d", 101)
    db.refresh(ev)
    ev.updated_at = datetime.utcnow() - tgflow.EXTRAS_TIMEOUT - timedelta(minutes=1)
    db.commit()
    assert tgflow.finish_stale_extras() == 1
    db.refresh(ev)
    assert ev.state == "asked_delete" and ev.lb_status == "pending"
    assert len(tg.edits[-1][3]) == 1
    tap(f"b:{ev.id}", 101)
    db.refresh(ev)
    assert ev.state == "asked_delete"


def test_delete_needs_two_confirmations(db, tg, rd, tmp_path):
    f = tmp_path / "m.mkv"
    f.write_bytes(b"x" * 10)
    ev = add_cycle(db, state="asked_delete", movie_path=str(f))
    ev.tg_message_id = 101
    ev.arr_id = 1
    db.commit()

    tap(f"d:{ev.id}:y", 101)
    db.refresh(ev)
    assert ev.state == "confirm_delete" and rd.deleted == []     # nothing yet
    assert "Really delete?" in tg.edits[-1][2] and "exclusion list" in tg.edits[-1][2]

def test_cancelling_the_confirmation_returns_to_the_question(db, tg):
    ev = add_cycle(db, state="confirm_delete")
    ev.tg_message_id = 101
    db.commit()
    tap(f"b:{ev.id}", 101)
    db.refresh(ev)
    assert ev.state == "asked_delete" and "Delete movie?" in tg.edits[-1][2]


# --- safety ----------------------------------------------------------------

def test_repeated_or_out_of_order_taps_change_nothing(db, tg):
    ev = asked(db, tg)
    rate(ev, 7)
    edits = len(tg.edits)
    tap(f"r:{ev.id}:9", 101)                      # second rating
    tap(f"c:{ev.id}:y", 101)                      # confirm without asking
    db.refresh(ev)
    assert ev.rating == 7 and ev.state == "asked_extras" and len(tg.edits) == edits
    assert [t for _, t in tg.answers[-2:]] == ["Bereits erledigt", "Bereits erledigt"]


def test_tap_on_a_different_message_is_rejected(db, tg):
    ev = asked(db, tg)
    tap(f"p:{ev.id}:r", 999)
    db.refresh(ev)
    assert ev.state == "asked_rating" and ev.rating is None
    assert tg.answers[-1][1] == "Bereits erledigt"


def test_taps_from_another_chat_are_ignored_completely(db, tg):
    ev = asked(db, tg)
    tap(f"p:{ev.id}:r", 101, chat="777")
    db.refresh(ev)
    assert ev.state == "asked_rating" and tg.answers == [] and tg.edits == []


def test_out_of_range_rating_is_rejected(db, tg):
    ev = asked(db, tg)
    tap(f"p:{ev.id}:r", 101)
    tap(f"t:{ev.id}:d", 101)
    tap(f"r:{ev.id}:11", 101)
    tap(f"r:{ev.id}:0", 101)
    db.refresh(ev)
    assert ev.state == "asked_stars" and ev.rating is None


def test_parse_callback_only_accepts_our_own_format():
    assert tgflow.parse_callback("r:5:7") == ("r", 5, "7")
    assert tgflow.parse_callback("b:5") == ("b", 5, None)
    assert tgflow.parse_callback("d:5:y") == ("d", 5, "y")
    for bad in (None, "", "q:1:2", "r:a:1", "r:1:2:3", "d:1:zz", "../etc"):
        assert tgflow.parse_callback(bad) is None


def test_half_star_labels():
    assert tgflow._rating_text(10) == "5 ★"
    assert [tgflow._star_label(i) for i in (1, 2, 3, 9, 10)] == ["½", "★", "★½", "★★★★½", "★★★★★"]
    assert tgflow._rating_text(None) == "no rating"
    assert tgflow._rating_text(9) == "4.5 ★"


def test_logbook_records_the_conversation(db, tg):
    ev = asked(db, tg)
    rate(ev, 8)
    tap(f"f:{ev.id}", 101)
    tap(f"d:{ev.id}:n", 101)
    texts = [e.text for e in db.scalars(select(EventLog).order_by(EventLog.id))]
    assert texts == [
        "Dune: question sent",
        "Dune: you chose Rate",
        "Dune: you chose 4 ★",
        "Dune: “Delete?” answered with Keep",
        "Dune: rating queued for Letterboxd",
    ]
    assert all(e.source == "telegram" for e in db.scalars(select(EventLog)))


# --- client ----------------------------------------------------------------

def test_token_never_appears_in_errors(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:SECRET-TOKEN")
    def boom(url, **kw):
        raise requests.ConnectionError(f"HTTPSConnectionPool: Max retries exceeded with url: {url}")
    monkeypatch.setattr(requests, "post", boom)
    with pytest.raises(telegram.TelegramError) as info:
        telegram.send_message("1", "hi")
    assert "SECRET-TOKEN" not in str(info.value)
    assert info.value.__cause__ is None and info.value.__suppress_context__


def test_api_errors_carry_code_and_retry_after(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:SECRET-TOKEN")
    class R:
        status_code = 429
        def json(self):
            return {"ok": False, "error_code": 429, "description": "Too Many Requests",
                    "parameters": {"retry_after": 12}}
    monkeypatch.setattr(requests, "post", lambda *a, **k: R())
    with pytest.raises(telegram.TelegramError) as info:
        telegram.send_message("1", "hi")
    assert info.value.code == 429 and info.value.retry_after == 12


def test_edit_ignores_message_is_not_modified(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    def err(method, payload, timeout=15):
        raise telegram.TelegramError("Bad Request: message is not modified")
    monkeypatch.setattr(telegram, "_call", err)
    telegram.edit_message("1", 5, "same")           # must not raise


def test_edit_falls_back_to_the_caption_for_photo_messages(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    calls = []
    def call(method, payload, timeout=15, files=None):
        calls.append((method, dict(payload)))
        if method == "editMessageText":
            raise telegram.TelegramError("Bad Request: there is no text in the message to edit")
    monkeypatch.setattr(telegram, "_call", call)
    telegram.edit_message("1", 5, "new", [])
    assert [c[0] for c in calls] == ["editMessageText", "editMessageCaption"]
    assert calls[1][1]["caption"] == "new" and "text" not in calls[1][1]


def test_edit_retries_dropped_connections_then_sends_a_new_message(tg, monkeypatch):
    attempts = []
    def flaky(chat, mid, text, keyboard=None):
        attempts.append(text)
        raise telegram.TelegramError("ConnectionError: reset")
    monkeypatch.setattr(telegram, "edit_message", flaky)
    monkeypatch.setattr(tgflow.time, "sleep", lambda s: None)
    tgflow._edit(CHAT, 5, "Delete movie?", [[("Delete", "d")]])
    assert len(attempts) == 3
    assert tg.sent[-1][1] == "Delete movie?"


def test_edit_does_not_retry_when_telegram_refuses(tg, monkeypatch):
    attempts = []
    def refuse(chat, mid, text, keyboard=None):
        attempts.append(1)
        raise telegram.TelegramError("Bad Request: message can't be edited", code=400)
    monkeypatch.setattr(telegram, "edit_message", refuse)
    tgflow._edit(CHAT, 5, "x", None)
    assert len(attempts) == 1


def test_update_offset_roundtrip(db):
    assert tgflow._load_offset() == 0
    tgflow._save_offset(41)
    tgflow._save_offset(57)
    assert tgflow._load_offset() == 57
    assert db.get(Meta, "tg_update_offset").value == "57"


# --- deleting --------------------------------------------------------------

def test_confirmed_delete_removes_via_radarr_and_tells_jellyfin(db, tg, rd, tmp_path):
    f = tmp_path / "m.mkv"
    f.write_bytes(b"x")
    ev = confirming(db, movie_path=str(f))
    ev.rating, ev.lb_status = 7, "pending"
    db.commit()
    tap(f"c:{ev.id}:y", 101)
    db.refresh(ev)
    assert ev.state == "deleted"
    assert rd.deleted == [1] and rd.jf_notified == ["/media/m.mkv"]
    assert f.exists()                                   # Radarr deletes files, not us
    assert "Deleting" in tg.edits[-2][2]
    final = tg.edits[-1]
    assert "Deleted" in final[2] and "exclusion list" in final[2]
    assert "Letterboxd" in final[2] and final[3] == []
    rows = db.scalars(select(EventLog).order_by(EventLog.id)).all()
    assert any(r.source == "radarr" and "deleteFiles=true&addImportExclusion=true" in r.detail
               and "exclusion confirmed" in r.detail and r.status == "ok" for r in rows)
    assert any(r.source == "jellyfin" and "library updated" in r.text for r in rows)


def test_delete_is_refused_when_the_radarr_id_belongs_to_another_movie(db, tg, rd):
    rd.movies = {1: {"id": 1, "tmdbId": 999}}
    ev = confirming(db)
    tap(f"c:{ev.id}:y", 101)
    db.refresh(ev)
    assert ev.state == "confirm_delete" and rd.deleted == [] and rd.jf_notified == []
    assert "different movie" in tg.edits[-1][2]
    assert [d for row in tg.edits[-1][3] for _, d in row] == [f"c:{ev.id}:y", f"b:{ev.id}"]


def test_radarr_failure_keeps_the_cycle_retryable(db, tg, rd):
    ev = confirming(db)
    rd.fail_delete = RuntimeError("503 Service Unavailable")
    tap(f"c:{ev.id}:y", 101)
    db.refresh(ev)
    assert ev.state == "confirm_delete" and "failed" in tg.edits[-1][2]
    assert any(r.status == "err" for r in db.scalars(select(EventLog)))

    rd.fail_delete = None
    tap(f"c:{ev.id}:y", 101, cb_id="cb2")
    db.refresh(ev)
    assert ev.state == "deleted" and rd.deleted == [1]


def test_a_movie_radarr_no_longer_has_counts_as_deleted(db, tg, rd):
    rd.movies = {}
    ev = confirming(db)
    tap(f"c:{ev.id}:y", 101)
    db.refresh(ev)
    assert ev.state == "deleted" and rd.deleted == []
    assert "already gone" in tg.edits[-1][2]


def test_lookup_by_tmdb_when_the_radarr_id_is_unknown(db, tg, rd):
    ev = confirming(db)
    ev.arr_id = None
    db.commit()
    rd.by_tmdb = [{"id": 7, "tmdbId": 603}]
    rd.movies = {}
    tap(f"c:{ev.id}:y", 101)
    db.refresh(ev)
    assert ev.state == "deleted" and rd.deleted == [7]


def test_ambiguous_tmdb_lookup_deletes_nothing(db, tg, rd):
    ev = confirming(db)
    ev.arr_id = None
    db.commit()
    rd.by_tmdb = [{"id": 7, "tmdbId": 603}, {"id": 8, "tmdbId": 603}]
    tap(f"c:{ev.id}:y", 101)
    db.refresh(ev)
    assert ev.state == "confirm_delete" and rd.deleted == []


def test_delete_without_radarr_config_changes_nothing(db, tg, rd):
    rd.configured = False
    ev = confirming(db)
    tap(f"c:{ev.id}:y", 101)
    db.refresh(ev)
    assert ev.state == "confirm_delete" and "not configured" in tg.edits[-1][2]


def test_double_tap_during_delete_does_nothing(db, tg, rd):
    ev = add_cycle(db, state="deleting")
    ev.tg_message_id = 101
    db.commit()
    tap(f"c:{ev.id}:y", 101)
    assert rd.deleted == [] and tg.answers[-1][1] == "Bereits erledigt"


def test_jellyfin_failure_does_not_undo_the_delete(db, tg, rd):
    rd.jf_ok = False
    ev = confirming(db)
    tap(f"c:{ev.id}:y", 101)
    db.refresh(ev)
    assert ev.state == "deleted"
    assert any(r.status == "warn" and "Jellyfin" in r.text for r in db.scalars(select(EventLog)))


def test_stuck_delete_is_resolved_against_radarr(db, tg, rd):
    old = datetime.utcnow() - timedelta(minutes=20)

    gone = add_cycle(db, state="deleting"); gone.arr_id = 5
    still = add_cycle(db, state="deleting"); still.arr_id = 1
    fresh = add_cycle(db, state="deleting"); fresh.arr_id = 1
    gone.updated_at = still.updated_at = old
    db.commit()
    assert tgflow.recover_stuck_deletes() == 2
    for ev in (gone, still, fresh):
        db.refresh(ev)
    assert (gone.state, still.state, fresh.state) == ("deleted", "confirm_delete", "deleting")


def test_stuck_delete_waits_when_radarr_is_down(db, tg, rd):
    ev = add_cycle(db, state="deleting")
    ev.arr_id = 1
    ev.updated_at = datetime.utcnow() - timedelta(minutes=20)
    db.commit()
    rd.down = True
    assert tgflow.recover_stuck_deletes() == 0
    db.refresh(ev)
    assert ev.state == "deleting"


def test_missing_exclusion_is_reported_instead_of_hidden(db, tg, rd):
    rd.no_exclusion = True
    ev = confirming(db)
    tap(f"c:{ev.id}:y", 101)
    db.refresh(ev)
    assert ev.state == "deleted" and rd.deleted == [1]
    assert "Not found on the exclusion list" in tg.edits[-1][2]
    rows = db.scalars(select(EventLog).where(EventLog.source == "radarr")).all()
    assert any(r.status == "warn" and "NOT on the exclusion list" in r.detail for r in rows)


def test_unverifiable_exclusion_is_not_an_error(db, tg, rd):
    rd.exclusion_check_fails = True
    ev = confirming(db)
    tap(f"c:{ev.id}:y", 101)
    db.refresh(ev)
    assert ev.state == "deleted"
    assert "exclusion list" in tg.edits[-1][2] and "⚠️" not in tg.edits[-1][2]


# --- extras step: like, review text, timeout ------------------------------

def message(text, chat=CHAT):
    tgflow.handle_update({"update_id": 1, "message": {"message_id": 7, "text": text, "chat": {"id": int(chat)}}})


def rate(ev, stars, message_id=101):
    """Rate with the detected date."""
    tap(f"p:{ev.id}:r", message_id)
    tap(f"t:{ev.id}:d", message_id)
    tap(f"r:{ev.id}:{stars}", message_id)


def in_extras(db, tg):
    ev = asked(db, tg)
    rate(ev, 8)
    db.refresh(ev)
    assert ev.state == "asked_extras"
    return ev


def test_like_toggles_and_is_kept_with_the_entry(db, tg):
    ev = in_extras(db, tg)
    tap(f"l:{ev.id}", 101)
    db.refresh(ev)
    assert ev.lb_like is True and "Liked" in tg.edits[-1][3][0][0][0]
    tap(f"l:{ev.id}", 101)
    db.refresh(ev)
    assert ev.lb_like is False
    tap(f"l:{ev.id}", 101)
    tap(f"f:{ev.id}", 101)
    db.refresh(ev)
    assert ev.lb_like is True and ev.state == "asked_delete" and "♥" in tg.edits[-1][2]


def test_a_plain_message_becomes_the_review_text(db, tg):
    ev = in_extras(db, tg)
    message("  Starker Film, tolles Ende.  ")
    db.refresh(ev)
    assert ev.lb_review == "Starker Film, tolles Ende." and ev.state == "asked_extras"
    assert "Starker Film" in tg.edits[-1][2] and tg.edits[-1][1] == 101
    message("Besser: ganz anders formuliert")            # the latest text wins
    db.refresh(ev)
    assert ev.lb_review.startswith("Besser")
    tap(f"f:{ev.id}", 101)
    db.refresh(ev)
    assert ev.state == "asked_delete" and "Review" in tg.edits[-1][2]
    log = " ".join(r.text for r in db.scalars(select(EventLog)))
    assert "Starker Film" not in log                      # the text itself is not logged


def test_messages_from_other_chats_commands_and_wrong_state_are_ignored(db, tg):
    ev = asked(db, tg)                                    # still asking for the rating
    message("hallo")
    db.refresh(ev)
    assert ev.lb_review is None
    rate(ev, 8)
    message("fremd", chat="777")
    message("/start")
    message("")
    db.refresh(ev)
    assert ev.lb_review is None


def test_long_review_is_cut(db, tg):
    ev = in_extras(db, tg)
    message("x" * 9000)
    db.refresh(ev)
    assert len(ev.lb_review) == tgflow.MAX_REVIEW_CHARS


def test_extras_buttons_only_work_in_the_extras_state(db, tg):
    ev = asked(db, tg)
    n = len(tg.edits)
    tap(f"l:{ev.id}", 101)
    tap(f"f:{ev.id}", 101)
    db.refresh(ev)
    assert ev.state == "asked_rating" and len(tg.edits) == n and ev.lb_status == "none"


def test_unanswered_extras_finish_by_themselves(db, tg):
    ev = in_extras(db, tg)
    assert tgflow.finish_stale_extras() == 0              # not stale yet
    ev.updated_at = datetime.utcnow() - tgflow.EXTRAS_TIMEOUT - timedelta(minutes=1)
    db.commit()
    assert tgflow.finish_stale_extras() == 1
    db.refresh(ev)
    assert ev.state == "asked_delete" and ev.lb_status == "pending" and ev.rating == 8
    assert "Delete movie?" in tg.edits[-1][2]
    assert tgflow.finish_stale_extras() == 0


