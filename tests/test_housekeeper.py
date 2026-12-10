"""Housekeeper phase 1: cycle detection, grace handling, poll/webhook paths.

Runs against an in-memory SQLite; Jellyfin is replaced by fakes.
"""
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import eventlog, housekeeper, jellyfin
from app.database import Base
from app.models import EventLog, Movie, WatchEvent

NOW = datetime(2026, 12, 5, 14, 0, 0)


@pytest.fixture
def db(monkeypatch):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False)
    monkeypatch.setattr(housekeeper, "SessionLocal", Session)
    monkeypatch.setattr(eventlog, "SessionLocal", Session)
    monkeypatch.setenv("WATCHED_GRACE_SECONDS", "300")
    monkeypatch.setattr(jellyfin, "is_playing", lambda u, i: False)
    monkeypatch.setenv("JELLYFIN_USER_ID", "user-1")
    session = Session()
    yield session
    session.close()


def make_movie(db, tmdb=603, title="The Matrix", **kw):
    m = Movie(kind="movie", arr_id=tmdb, tmdb_id=tmdb, title=title, year=1999, **kw)
    db.add(m)
    db.commit()
    return m


def st(played, last=None, item="item-1"):
    return {"item_id": item, "tmdb_id": "603", "path": "/media/m.mkv",
            "name": "x", "played": played, "play_count": 1 if played else 0,
            "last_played": last}


def cycles(db):
    return list(db.scalars(select(WatchEvent).order_by(WatchEvent.id)))


# --- observe_state ---------------------------------------------------------

def test_first_sighting_is_baseline_even_if_played(db):
    m = make_movie(db)
    assert housekeeper.observe_state(db, m, st(True), NOW) == "baseline"
    db.commit()
    assert m.jf_played is True and cycles(db) == []


def test_unwatched_then_watched_opens_cycle_with_grace(db):
    m = make_movie(db)
    housekeeper.observe_state(db, m, st(False), NOW)
    assert housekeeper.observe_state(db, m, st(True), NOW) == "created"
    db.commit()
    (c,) = cycles(db)
    assert c.state == "grace" and c.tmdb_id == 603 and c.title == "The Matrix"
    assert c.watched_at == NOW and c.due_at == NOW + timedelta(minutes=5)
    assert c.jellyfin_item_id == "item-1" and c.jellyfin_path == "/media/m.mkv"


def test_no_duplicate_while_cycle_is_open(db):
    m = make_movie(db)
    housekeeper.observe_state(db, m, st(False), NOW)
    housekeeper.observe_state(db, m, st(True), NOW)
    db.commit()
    assert housekeeper.observe_state(db, m, st(True), NOW) == "noop"
    db.commit()
    assert len(cycles(db)) == 1


def test_reset_during_grace_cancels_and_next_watch_starts_new_cycle(db):
    m = make_movie(db)
    housekeeper.observe_state(db, m, st(False), NOW)
    housekeeper.observe_state(db, m, st(True), NOW)
    db.commit()
    assert housekeeper.observe_state(db, m, st(False), NOW) == "cancelled"
    db.commit()
    assert [c.state for c in cycles(db)] == ["cancelled"]
    assert housekeeper.observe_state(db, m, st(True), NOW) == "created"
    db.commit()
    assert [c.state for c in cycles(db)] == ["cancelled", "grace"]


def test_reset_does_not_touch_a_cycle_that_was_already_asked(db):
    m = make_movie(db)
    housekeeper.observe_state(db, m, st(False), NOW)
    housekeeper.observe_state(db, m, st(True), NOW)
    db.commit()
    cycles(db)[0].state = "asked_rating"
    db.commit()
    assert housekeeper.observe_state(db, m, st(False), NOW) == "noop"
    db.commit()
    assert cycles(db)[0].state == "asked_rating"


def test_rewatch_after_finished_cycle_asks_again(db):
    m = make_movie(db)
    housekeeper.observe_state(db, m, st(False), NOW)
    housekeeper.observe_state(db, m, st(True), NOW)
    db.commit()
    cycles(db)[0].state = "kept"
    db.commit()
    housekeeper.observe_state(db, m, st(False), NOW)
    assert housekeeper.observe_state(db, m, st(True), NOW) == "created"
    db.commit()
    assert [c.state for c in cycles(db)] == ["kept", "grace"]


def test_replaying_a_watched_movie_counts_only_with_newer_last_played(db):
    m = make_movie(db)
    t0 = NOW - timedelta(days=30)
    housekeeper.observe_state(db, m, st(True, t0), NOW)           # baseline
    db.commit()
    assert housekeeper.observe_state(db, m, st(True, t0 + timedelta(seconds=30)), NOW) == "noop"
    assert housekeeper.observe_state(db, m, st(True, NOW), NOW) == "created"
    db.commit()
    assert len(cycles(db)) == 1


def test_event_with_unknown_previous_state_counts_as_new_watch(db):
    m = make_movie(db)
    assert housekeeper.observe_state(db, m, st(True), NOW, from_event=True) == "created"


def test_event_for_unwatched_unknown_movie_only_records(db):
    m = make_movie(db)
    assert housekeeper.observe_state(db, m, st(False), NOW, from_event=True) == "noop"
    assert m.jf_played is False


def test_logbook_entries_are_written(db):
    m = make_movie(db)
    housekeeper.observe_state(db, m, st(False), NOW)
    housekeeper.observe_state(db, m, st(True), NOW)
    housekeeper.observe_state(db, m, st(False), NOW)
    db.commit()
    rows = list(db.scalars(select(EventLog).order_by(EventLog.id)))
    assert [(r.feature, r.source, r.status) for r in rows] == [
        ("housekeeper", "jellyfin", "ok"),
        ("housekeeper", "jellyfin", "warn"),
    ]
    assert "watched" in rows[0].text and rows[0].title == "The Matrix"


# --- process_due -----------------------------------------------------------

def add_cycle(db, due_at, state="grace", item="item-1", tmdb=603):
    ev = WatchEvent(tmdb_id=tmdb, title="The Matrix", watched_at=due_at - timedelta(minutes=5),
                    due_at=due_at, state=state, jellyfin_item_id=item)
    db.add(ev)
    db.commit()
    return ev


def test_due_cycle_still_watched_becomes_due(db, monkeypatch):
    ev = add_cycle(db, datetime.utcnow() - timedelta(seconds=1))
    monkeypatch.setattr(jellyfin, "get_movie_state", lambda u, i: st(True))
    assert housekeeper.process_due() == 1
    db.refresh(ev)
    assert ev.state == "due"


def test_due_cycle_waits_while_the_movie_is_still_playing(db, monkeypatch):
    ev = add_cycle(db, datetime.utcnow() - timedelta(seconds=1))
    monkeypatch.setattr(jellyfin, "get_movie_state", lambda u, i: st(True))
    monkeypatch.setattr(jellyfin, "is_playing", lambda u, i: True)
    assert housekeeper.process_due() == 0
    db.refresh(ev)
    assert ev.state == "grace"
    monkeypatch.setattr(jellyfin, "is_playing", lambda u, i: False)
    assert housekeeper.process_due() == 1
    db.refresh(ev)
    assert ev.state == "due"


def test_due_cycle_no_longer_watched_is_cancelled(db, monkeypatch):
    ev = add_cycle(db, datetime.utcnow() - timedelta(seconds=1))
    monkeypatch.setattr(jellyfin, "get_movie_state", lambda u, i: st(False))
    housekeeper.process_due()
    db.refresh(ev)
    assert ev.state == "cancelled"


def test_cycle_inside_grace_is_left_alone(db, monkeypatch):
    ev = add_cycle(db, datetime.utcnow() + timedelta(minutes=3))
    def boom(u, i):
        raise AssertionError("must not call Jellyfin before the grace period ends")
    monkeypatch.setattr(jellyfin, "get_movie_state", boom)
    assert housekeeper.process_due() == 0
    db.refresh(ev)
    assert ev.state == "grace"


def test_jellyfin_error_keeps_cycle_for_the_next_tick(db, monkeypatch):
    ev = add_cycle(db, datetime.utcnow() - timedelta(seconds=1))
    def down(u, i):
        raise RuntimeError("connection refused")
    monkeypatch.setattr(jellyfin, "get_movie_state", down)
    assert housekeeper.process_due() == 0
    db.refresh(ev)
    assert ev.state == "grace"


# --- poll_once -------------------------------------------------------------

def test_poll_baselines_then_detects_and_ignores_unknown_movies(db, monkeypatch):
    make_movie(db, tmdb=603)
    states = [st(True), {**st(True), "tmdb_id": "999", "item_id": "other"}]
    monkeypatch.setattr(jellyfin, "list_movie_states", lambda u: states)

    first = housekeeper.poll_once()
    assert first == {"seen": 1, "baseline": 1, "created": 0, "cancelled": 0, "unknown": 1}
    assert cycles(db) == []

    states[0] = st(False)
    housekeeper.poll_once()
    states[0] = st(True)
    assert housekeeper.poll_once()["created"] == 1
    db.expire_all()
    assert [c.state for c in cycles(db)] == ["grace"]


def test_observe_item_ignores_items_without_tmdb_or_movie(db, monkeypatch):
    make_movie(db)
    monkeypatch.setattr(jellyfin, "get_movie_state", lambda u, i: None)
    assert housekeeper.observe_item("nope") is None
    monkeypatch.setattr(jellyfin, "get_movie_state", lambda u, i: {**st(True), "tmdb_id": None})
    assert housekeeper.observe_item("x") is None


# --- helpers ---------------------------------------------------------------

def test_parse_jellyfin_date_handles_seven_fraction_digits():
    assert jellyfin.parse_jellyfin_date("2026-12-05T14:02:11.0000000Z") == datetime(2026, 12, 5, 14, 2, 11)
    assert jellyfin.parse_jellyfin_date("2026-12-05T15:02:11.1234567+01:00") == datetime(2026, 12, 5, 14, 2, 11, 123456)
    assert jellyfin.parse_jellyfin_date("0001-01-01T00:00:00.0000000Z") is None
    assert jellyfin.parse_jellyfin_date(None) is None
    assert jellyfin.parse_jellyfin_date("garbage") is None


def test_prune_removes_only_old_entries(db):
    old = EventLog(ts=datetime.utcnow() - timedelta(days=100), feature="trailer",
                   source="trailer", status="ok", text="old")
    new = EventLog(ts=datetime.utcnow(), feature="trailer", source="trailer",
                   status="ok", text="new")
    db.add_all([old, new])
    db.commit()
    assert eventlog.prune(db, days=90) == 1
    assert [e.text for e in db.scalars(select(EventLog))] == ["new"]


def test_log_event_never_raises(monkeypatch):
    def broken():
        raise RuntimeError("db down")
    monkeypatch.setattr(eventlog, "SessionLocal", broken)
    eventlog.log_event("trailer", "trailer", "x")  # must not raise


def test_configured_needs_jellyfin_and_a_user(monkeypatch):
    for k in ("JELLYFIN_URL", "JELLYFIN_API_KEY", "JELLYFIN_USERNAME", "JELLYFIN_USER_ID"):
        monkeypatch.delenv(k, raising=False)
    assert housekeeper.configured() is False
    monkeypatch.setenv("JELLYFIN_URL", "http://jf:8096")
    monkeypatch.setenv("JELLYFIN_API_KEY", "k")
    assert housekeeper.configured() is False          # no user yet
    monkeypatch.setenv("JELLYFIN_USERNAME", "admin")
    assert housekeeper.configured() is True
    monkeypatch.delenv("JELLYFIN_USERNAME")
    monkeypatch.setenv("JELLYFIN_USER_ID", "abc")
    assert housekeeper.configured() is True
