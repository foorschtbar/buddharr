"""Housekeeper tab API: list, transfer queueing, delete."""
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi import HTTPException
from jinja2 import Environment
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import eventlog, hkapi, housekeeper, letterboxd, radarr, telegram, tgflow
from app.database import Base
from app.models import EventLog, Movie, WatchEvent

NOW = datetime(2026, 12, 5, 20, 0)


@pytest.fixture
def db(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False)
    for mod in (hkapi, housekeeper, eventlog):
        monkeypatch.setattr(mod, "SessionLocal", Session)
    monkeypatch.setattr(letterboxd, "configured", lambda: True)
    monkeypatch.setattr(letterboxd, "blocked_for", lambda: 0)
    monkeypatch.setattr(radarr, "radarr_configured", lambda: True)
    monkeypatch.setattr(telegram, "configured", lambda: True)
    s = Session()
    yield s
    s.close()


def movie(db, tmdb, played=True, last=NOW, **kw):
    m = Movie(kind="movie", arr_id=tmdb + 1000, tmdb_id=tmdb, title=f"Film {tmdb}", year=2020,
              jf_played=played, jf_last_played=last, **kw)
    db.add(m)
    db.commit()
    return m


def test_ask_via_telegram_starts_a_due_cycle_with_the_old_date(db):
    old = NOW - timedelta(days=400)
    m = movie(db, 1, last=old)
    out = hkapi.ask_via_telegram(hkapi.AskRequest(ids=[m.id]))
    assert out["queued"] == 1 and out["skipped"] == []
    (ev,) = db.scalars(select(WatchEvent)).all()
    assert ev.state == "due" and ev.watched_at == old and ev.lb_status == "none"
    # asking again while the question is open is refused
    again = hkapi.ask_via_telegram(hkapi.AskRequest(ids=[m.id]))
    assert again["queued"] == 0 and again["skipped"][0]["reason"] == "already in progress"


def test_ask_via_telegram_skips_already_sent_unless_repeat(db):
    m = movie(db, 2)
    db.add(WatchEvent(movie_id=m.id, tmdb_id=2, title="x", watched_at=NOW, due_at=NOW,
                      state="done", lb_status="sent", rating=8))
    db.commit()
    assert hkapi.ask_via_telegram(hkapi.AskRequest(ids=[m.id]))["queued"] == 0
    assert hkapi.ask_via_telegram(hkapi.AskRequest(ids=[m.id], repeat=True))["queued"] == 1


def test_transfer_without_rating_queues_a_plain_watch(db):
    m = movie(db, 3)
    assert hkapi.transfer(hkapi.TransferRequest(ids=[m.id], rating=0))["queued"] == 1
    (ev,) = db.scalars(select(WatchEvent)).all()
    assert ev.rating is None and ev.lb_status == "pending"
    with pytest.raises(HTTPException):
        hkapi.transfer(hkapi.TransferRequest(ids=[m.id], rating=11))


def test_template_parses():
    src = (Path(__file__).parent.parent / "app/templates/index.html").read_text()
    Environment().parse(src)
    for tab in ("tab-housekeeper", "tab-trailer", "tab-log"):
        assert f'id="{tab}"' in src


def test_list_shows_latest_cycle_and_sent_flag(db):
    a, b = movie(db, 1), movie(db, 2, played=False)
    db.add(WatchEvent(tmdb_id=1, title="Film 1", watched_at=NOW, due_at=NOW, state="kept",
                      rating=7, lb_status="sent"))
    db.commit()
    data = hkapi.movies()
    by = {m["tmdb_id"]: m for m in data["movies"]}
    assert by[1]["lb_sent"] and by[1]["cycle"]["rating"] == 7 and by[1]["played"]
    assert by[2]["cycle"] is None and not by[2]["played"] and by[2]["known"]
    assert data["letterboxd"] and data["radarr"]


def test_transfer_queues_with_jellyfin_date_and_does_not_start_a_cycle(db):
    m = movie(db, 1, last=datetime(2024, 3, 9, 21, 15))
    out = hkapi.transfer(hkapi.TransferRequest(ids=[m.id], rating=7))
    assert out["queued"] == 1 and out["skipped"] == []
    ev = db.scalar(select(WatchEvent))
    assert (ev.state, ev.lb_status, ev.rating) == ("imported", "pending", 7)
    assert ev.watched_at == datetime(2024, 3, 9, 21, 15)
    assert ev.state not in housekeeper.OPEN_STATES
    assert db.scalars(select(EventLog)).one().source == "letterboxd"


def test_transfer_date_modes(db):
    m = movie(db, 1)
    hkapi.transfer(hkapi.TransferRequest(ids=[m.id], rating=4, date_mode="custom", date="2023-01-02"))
    assert db.scalar(select(WatchEvent)).watched_at.date().isoformat() == "2023-01-02"
    with pytest.raises(HTTPException):
        hkapi.transfer(hkapi.TransferRequest(ids=[m.id], rating=4, date_mode="custom", date="nonsense"))
    future = (datetime.utcnow() + timedelta(days=3)).strftime("%Y-%m-%d")
    with pytest.raises(HTTPException):
        hkapi.transfer(hkapi.TransferRequest(ids=[m.id], rating=4, date_mode="custom", date=future))


def test_transfer_skips_sent_pending_and_without_data(db):
    sent, pend, no_tmdb, no_date = movie(db, 1), movie(db, 2), movie(db, 3), movie(db, 4, last=None)
    no_tmdb.tmdb_id = None
    db.add_all([
        WatchEvent(tmdb_id=1, title="x", watched_at=NOW, due_at=NOW, state="kept", rating=6, lb_status="sent"),
        WatchEvent(tmdb_id=2, title="x", watched_at=NOW, due_at=NOW, state="kept", rating=6, lb_status="pending"),
    ])
    db.commit()
    ids = [sent.id, pend.id, no_tmdb.id, no_date.id]
    out = hkapi.transfer(hkapi.TransferRequest(ids=ids, rating=6))
    assert out["queued"] == 0
    assert {s["reason"] for s in out["skipped"]} == {
        "already transferred", "already in the queue", "no TMDB ID", "no Jellyfin date"}
    # explicit repeat lets an already sent film through (it becomes a rewatch)
    assert hkapi.transfer(hkapi.TransferRequest(ids=[sent.id], rating=6, repeat=True))["queued"] == 1


def test_transfer_validates_input(db, monkeypatch):
    m = movie(db, 1)
    for bad in (-1, 11):
        with pytest.raises(HTTPException):
            hkapi.transfer(hkapi.TransferRequest(ids=[m.id], rating=bad))
    monkeypatch.setattr(letterboxd, "configured", lambda: False)
    with pytest.raises(HTTPException):
        hkapi.transfer(hkapi.TransferRequest(ids=[m.id], rating=6))


def test_duplicate_ids_queue_once(db):
    m = movie(db, 1)
    assert hkapi.transfer(hkapi.TransferRequest(ids=[m.id, m.id], rating=6))["queued"] == 1


def test_retry_failed_requeues(db):
    db.add(WatchEvent(tmdb_id=1, title="x", watched_at=NOW, due_at=NOW, state="kept", rating=6,
                      lb_status="failed", lb_attempts=3, lb_error="boom"))
    db.commit()
    assert hkapi.retry_failed() == {"requeued": 1}
    ev = db.scalar(select(WatchEvent))
    db.refresh(ev)
    assert (ev.lb_status, ev.lb_attempts, ev.lb_error) == ("pending", 0, None)


def test_queue_counts(db):
    for st in ("pending", "pending", "failed", "sent"):
        db.add(WatchEvent(tmdb_id=1, title="x", watched_at=NOW, due_at=NOW, state="kept", lb_status=st))
    db.commit()
    q = hkapi.queue()
    assert (q["pending"], q["failed"], q["sent"]) == (2, 1, 1)


def test_delete_removes_movie_closes_cycles_and_logs(db, monkeypatch):
    m = movie(db, 1)
    mid = m.id
    db.add(WatchEvent(tmdb_id=1, title="Film 1", watched_at=NOW, due_at=NOW, state="asked_delete"))
    db.commit()
    seen = []
    monkeypatch.setattr(tgflow, "_execute_delete", lambda snap: seen.append(snap) or {
        "status": "deleted", "arr_id": 1001, "jellyfin": True, "exclusion": True, "detail": "DELETE ok"})
    out = hkapi.delete(hkapi.IdsRequest(ids=[mid]))
    assert out["results"][0]["status"] == "deleted" and seen[0]["arr_id"] == 1001
    db.expire_all()
    assert db.get(Movie, mid) is None
    assert db.scalar(select(WatchEvent)).state == "deleted"
    assert {e.source for e in db.scalars(select(EventLog))} == {"radarr", "jellyfin"}


def test_failed_delete_keeps_the_movie(db, monkeypatch):
    m = movie(db, 1)
    monkeypatch.setattr(tgflow, "_execute_delete", lambda snap: {"status": "error", "error": "Radarr down"})
    out = hkapi.delete(hkapi.IdsRequest(ids=[m.id]))
    assert out["results"][0]["error"] == "Radarr down"
    db.expire_all()
    assert db.get(Movie, m.id) is not None
    assert db.scalars(select(EventLog)).one().status == "err"


def test_delete_refuses_a_movie_already_being_deleted_and_big_batches(db, monkeypatch):
    m = movie(db, 1)
    db.add(WatchEvent(tmdb_id=1, title="x", watched_at=NOW, due_at=NOW, state="deleting"))
    db.commit()
    monkeypatch.setattr(tgflow, "_execute_delete", lambda snap: pytest.fail("must not delete"))
    assert hkapi.delete(hkapi.IdsRequest(ids=[m.id]))["results"][0]["status"] == "error"
    with pytest.raises(HTTPException):
        hkapi.delete(hkapi.IdsRequest(ids=list(range(hkapi.MAX_DELETE + 1))))
    with pytest.raises(HTTPException):
        hkapi.delete(hkapi.IdsRequest(ids=[]))


def test_list_carries_item_id_and_browser_url(db, monkeypatch):
    monkeypatch.setenv("JELLYFIN_URL", "http://jellyfin:8096")
    monkeypatch.delenv("JELLYFIN_PUBLIC_URL", raising=False)
    movie(db, 1, jf_item_id="abc123")
    data = hkapi.movies()
    assert data["movies"][0]["jf_item_id"] == "abc123" and data["jellyfin_url"] == "http://jellyfin:8096"
    monkeypatch.setenv("JELLYFIN_PUBLIC_URL", "https://jf.example.com/")
    assert hkapi.movies()["jellyfin_url"] == "https://jf.example.com"


def test_transfer_stores_like_tags_and_review_for_one_movie(db):
    m = movie(db, 1)
    out = hkapi.transfer(hkapi.TransferRequest(ids=[m.id], rating=8, like=True,
                                               tags=[" kino ", "kino", "", "anna"], review=" Stark. "))
    assert out["queued"] == 1
    ev = db.scalar(select(WatchEvent))
    assert ev.lb_like is True and ev.lb_review == "Stark." and ev.lb_tags == "kino,anna"
    log = db.scalars(select(EventLog)).one()
    assert "♥" in log.detail and "review 6 chars" in log.detail and "Stark" not in log.detail


def test_review_needs_exactly_one_movie(db):
    a, b = movie(db, 1), movie(db, 2)
    with pytest.raises(HTTPException):
        hkapi.transfer(hkapi.TransferRequest(ids=[a.id, b.id], rating=8, review="text"))
    assert hkapi.transfer(hkapi.TransferRequest(ids=[a.id, b.id], rating=8, like=True, tags=["x"]))["queued"] == 2


def test_cover_is_proxied_from_jellyfin(db, monkeypatch):
    m = movie(db, 5, jf_item_id="abc")
    seen = []
    monkeypatch.setattr(hkapi.jellyfin, "get_cover",
                        lambda item, width=600: seen.append((item, width)) or b"JPEG")
    res = hkapi.cover(m.id)
    assert res.body == b"JPEG" and res.media_type == "image/jpeg" and seen == [("abc", 160)]
    assert "max-age" in res.headers["cache-control"]


def test_cover_404_without_jellyfin_item_or_image(db, monkeypatch):
    m = movie(db, 6)
    monkeypatch.setattr(hkapi.jellyfin, "get_cover", lambda *a, **k: None)
    with pytest.raises(HTTPException) as info:
        hkapi.cover(m.id)
    assert info.value.status_code == 404


def test_movie_info_reads_ratings_and_runtime_from_radarr(db, monkeypatch):
    m = movie(db, 7)
    monkeypatch.setattr(hkapi.radarr, "get_movie", lambda arr_id: {
        "year": 2024, "runtime": 113, "genres": ["Comedy"], "certification": "FSK 12",
        "ratings": {"imdb": {"value": 6.2}, "tmdb": {"value": 6.4}, "rottenTomatoes": {"value": 0}},
        "imdbId": "tt1", "tmdbId": 7, "overview": "x"})
    out = hkapi.movie_info(m.id)
    assert out["runtime"] == 113 and out["imdb"] == 6.2 and out["tmdb"] == 6.4
    assert out["rotten"] is None and out["genres"] == ["Comedy"]


def test_movie_info_is_empty_when_radarr_fails(db, monkeypatch):
    m = movie(db, 8)
    def boom(arr_id):
        raise RuntimeError("down")
    monkeypatch.setattr(hkapi.radarr, "get_movie", boom)
    assert hkapi.movie_info(m.id) == {}


def test_ui_version_is_a_stable_fingerprint_of_the_template():
    import hashlib
    from app import main
    src = (Path(__file__).parent.parent / "app/templates/index.html").read_bytes()
    assert main.UI_VERSION == hashlib.sha1(src).hexdigest()[:10]
    assert main.ui_version() == {"version": main.UI_VERSION}
    assert 'const UI_VERSION = "{{ ui_version }}"' in src.decode()


def test_radarr_link_base_prefers_the_public_url(monkeypatch):
    monkeypatch.setenv("RADARR_URL", "http://radarr:7878/radarr")
    assert hkapi.radarr_web_url() == "http://radarr:7878/radarr"
    monkeypatch.setenv("RADARR_PUBLIC_URL", "https://r.example.com/radarr/")
    assert hkapi.radarr_web_url() == "https://r.example.com/radarr"


def test_web_rating_marks_an_unwatched_movie_without_a_new_question(db, monkeypatch):
    m = movie(db, 9, played=False, last=None, jf_item_id="abc")
    marked = []
    monkeypatch.setattr(hkapi.jellyfin, "jellyfin_configured", lambda: True)
    monkeypatch.setattr(hkapi.jellyfin, "resolve_user_id", lambda: "u")
    monkeypatch.setattr(hkapi.jellyfin, "mark_played",
                        lambda u, i, d=None: marked.append((u, i, d)) or {"last_played": NOW})
    out = hkapi.transfer(hkapi.TransferRequest(ids=[m.id], date_mode="none", mark_played=True))
    assert out["queued"] == 1 and out["warnings"] == [] and marked == [("u", "abc", None)]
    db.refresh(m)
    assert m.jf_played and m.jf_last_played == NOW
    state = {"played": True, "last_played": NOW, "item_id": "abc"}
    assert housekeeper.observe_state(db, m, state, from_event=True) == "noop"
