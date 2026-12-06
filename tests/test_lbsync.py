"""Letterboxd queue: which ratings are sent, and how failures are handled."""
import time
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import eventlog, housekeeper, lbsync, letterboxd, telegram
from app.database import Base
from app.models import EventLog, WatchEvent

WATCHED = datetime(2026, 12, 5, 20, 30)


@pytest.fixture
def db(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False)
    for mod in (housekeeper, lbsync, eventlog):
        monkeypatch.setattr(mod, "SessionLocal", Session)
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    session = Session()
    yield session
    session.close()


class FakeLB:
    def __init__(self, monkeypatch):
        self.configured, self.blocked = True, 0
        self.calls, self.rel, self.error = [], {"watched": False, "diaryEntries": []}, None
        self.film_lookups = 0
        monkeypatch.setattr(letterboxd, "configured", lambda: self.configured)
        monkeypatch.setattr(letterboxd, "blocked_for", lambda: self.blocked)
        monkeypatch.setattr(letterboxd, "find_film_id", self.find)
        monkeypatch.setattr(letterboxd, "film_relationship", lambda f: self.rel)
        monkeypatch.setattr(letterboxd, "log_entry", self.log)
        self.notes = []
        monkeypatch.setattr(telegram, "configured", lambda: True)
        monkeypatch.setattr(telegram, "chat_id", lambda: "42")
        monkeypatch.setattr(telegram, "send_message", lambda c, t, k=None: self.notes.append(t) or {})

    def find(self, tmdb):
        self.film_lookups += 1
        if self.error and self.error[0] == "find":
            raise self.error[1]
        return f"LID{tmdb}"

    def log(self, film, half, day, rewatch, like=False, review=None, tags=None):
        if self.error and self.error[0] == "log":
            raise self.error[1]
        self.calls.append((film, half, day, rewatch))
        self.extras = (like, review, tags)
        return "entry"


@pytest.fixture
def lb(monkeypatch):
    return FakeLB(monkeypatch)


def pending(db, tmdb=603, rating=7, status="pending", **kw):
    ev = WatchEvent(tmdb_id=tmdb, title=f"Film {tmdb}", watched_at=WATCHED,
                    due_at=WATCHED, state="kept", rating=rating, lb_status=status, **kw)
    db.add(ev)
    db.commit()
    return ev


def err(kind, status=None, retry_after=None, msg="boom"):
    return letterboxd.LetterboxdError(msg, kind=kind, status=status, retry_after=retry_after)


def test_pending_rating_is_sent_with_date_and_marked_sent(db, lb):
    ev = pending(db)
    assert lbsync.process_pending() == 1
    db.refresh(ev)
    assert lb.calls == [("LID603", 7, datetime(2026, 12, 5).date(), False)]
    assert ev.lb_status == "sent" and ev.lb_film_id == "LID603" and ev.lb_rewatch is False
    log = db.scalars(select(EventLog)).one()
    assert log.source == "letterboxd" and "3.5 ★" in log.detail and "diaryDate 2026-12-05" in log.detail


def test_rewatch_when_letterboxd_already_knows_the_film(db, lb):
    lb.rel = {"watched": True, "diaryEntries": []}
    ev = pending(db)
    lbsync.process_pending()
    assert lb.calls[0][3] is True
    db.refresh(ev)
    assert ev.lb_rewatch is True


def test_rewatch_when_we_sent_this_movie_before(db, lb):
    pending(db, status="sent")
    pending(db)
    lbsync.process_pending()
    assert lb.calls[0][3] is True


def test_skipped_failed_and_sent_entries_are_never_sent(db, lb):
    pending(db, tmdb=1, status="skipped", rating=None)
    pending(db, tmdb=3, status="failed")
    pending(db, tmdb=4, status="sent")
    assert lbsync.process_pending() == 0 and lb.calls == []


def test_an_unrated_pending_entry_is_logged_without_rating(db, lb):
    pending(db, tmdb=2, status="pending", rating=None)
    assert lbsync.process_pending() == 1
    assert lb.calls[0][1] is None


def test_a_cached_film_id_saves_the_lookup(db, lb):
    pending(db, lb_film_id="CACHED")
    lbsync.process_pending()
    assert lb.film_lookups == 0 and lb.calls[0][0] == "CACHED"


def test_nothing_happens_without_config_or_while_paused(db, lb):
    pending(db)
    lb.configured = False
    assert lbsync.process_pending() == 0
    lb.configured, lb.blocked = True, 120
    assert lbsync.process_pending() == 0 and lb.calls == []


def test_one_rating_per_tick(db, lb):
    a, b = pending(db, tmdb=1), pending(db, tmdb=2)
    assert lbsync.process_pending() == 1
    db.refresh(a); db.refresh(b)
    assert (a.lb_status, b.lb_status) == ("sent", "pending")


def test_future_retry_time_is_respected(db, lb):
    ev = pending(db, lb_next_try=datetime.utcnow() + timedelta(minutes=10))
    assert lbsync.process_pending() == 0 and lb.calls == []
    ev.lb_next_try = datetime.utcnow() - timedelta(seconds=1)
    db.commit()
    assert lbsync.process_pending() == 1


def test_network_errors_back_off_and_stay_pending(db, lb):
    ev = pending(db)
    lb.error = ("log", err("retry", status=503))
    expected = [60, 300, 1800, 7200, 21600, 21600]
    for n, delay in enumerate(expected, start=1):
        ev.lb_next_try = None
        db.commit()
        assert lbsync.process_pending() == 0
        db.refresh(ev)
        assert ev.lb_status == "pending" and ev.lb_attempts == n
        assert abs((ev.lb_next_try - datetime.utcnow()).total_seconds() - delay) < 5
    assert ev.lb_film_id == "LID603"             # the lookup was not wasted


def test_429_waits_for_retry_after_without_counting_an_attempt(db, lb):
    ev = pending(db)
    lb.error = ("log", err("retry", status=429, retry_after=300))
    lbsync.process_pending()
    db.refresh(ev)
    assert ev.lb_status == "pending" and ev.lb_attempts == 0
    assert 295 < (ev.lb_next_try - datetime.utcnow()).total_seconds() <= 301


def test_unacceptable_request_fails_at_once_and_tells_you(db, lb):
    ev = pending(db)
    lb.error = ("find", err("client", status=404, msg="Movie not found on Letterboxd"))
    lbsync.process_pending()
    db.refresh(ev)
    assert ev.lb_status == "failed" and "not found" in ev.lb_error
    assert len(lb.notes) == 1 and "Film 603" in lb.notes[0]
    assert db.scalars(select(EventLog)).one().status == "err"


def test_rejected_credentials_are_retried_then_reported_once(db, lb):
    ev = pending(db)
    lb.error = ("log", err("auth", status=401))
    for n in (1, 2):
        ev.lb_next_try = None
        db.commit()
        lbsync.process_pending()
        db.refresh(ev)
        assert ev.lb_status == "pending" and ev.lb_attempts == n and lb.notes == []
    ev.lb_next_try = None
    db.commit()
    lbsync.process_pending()
    db.refresh(ev)
    assert ev.lb_status == "failed" and len(lb.notes) == 1 and "login" in lb.notes[0]


def test_local_date_follows_the_container_timezone(monkeypatch):
    monkeypatch.setenv("TZ", "Europe/Berlin")
    time.tzset()
    try:
        assert lbsync._local_date(datetime(2026, 12, 5, 23, 30)) == datetime(2026, 12, 6).date()
    finally:
        monkeypatch.setenv("TZ", "UTC")
        time.tzset()


def test_like_review_and_tags_are_passed_and_logged(db, lb):
    pending(db, lb_like=True, lb_review="Sehr gut", lb_tags="kino, mit-anna")
    lbsync.process_pending()
    like, review, tags = lb.extras
    assert like is True and review == "Sehr gut" and [x.strip() for x in tags] == ["kino", "mit-anna"]
    log = db.scalars(select(EventLog)).one()
    assert "♥" in log.detail and "review 8 chars" in log.detail and "Tags:" in log.detail
    assert "Sehr gut" not in log.detail


def test_finished_telegram_message_shows_the_outcome(db, lb, monkeypatch):
    edits = []
    monkeypatch.setattr(telegram, "edit_message",
                        lambda c, mid, t, k=None: edits.append((c, mid, t, k)))
    pending(db, tg_chat_id="42", tg_message_id=9, tg_text="Film 603 · 3.5 ★\n✅ Kept.")
    assert lbsync.process_pending() == 1
    assert edits == [("42", 9, "Film 603 · 3.5 ★\n✅ Kept.\nLetterboxd: ✓ rating sent.", [])]


def test_open_question_is_not_edited_when_sent(db, lb, monkeypatch):
    edits = []
    monkeypatch.setattr(telegram, "edit_message", lambda *a, **k: edits.append(a))
    pending(db, tg_chat_id="42", tg_message_id=9)       # no tg_text: still asking
    assert lbsync.process_pending() == 1 and edits == []


def test_final_failure_updates_the_message_instead_of_a_new_one(db, lb, monkeypatch):
    edits = []
    monkeypatch.setattr(telegram, "edit_message", lambda c, mid, t, k=None: edits.append(t))
    pending(db, tg_chat_id="42", tg_message_id=9, tg_text="Film 603 · 3.5 ★\n✅ Kept.")
    lb.error = ("log", err("client", msg="not on Letterboxd"))
    lbsync.process_pending()
    assert edits and edits[0].endswith("⚠️ could not be transferred.") and lb.notes == []
