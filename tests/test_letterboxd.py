"""Letterboxd client: signing, token handling, error classification."""
import hashlib
import hmac
import json
import time
from datetime import date, datetime, timedelta
from urllib.parse import parse_qs, urlparse

import pytest
import requests
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import letterboxd
from app.database import Base
from app.models import Meta

KEY, SECRET = "key-123", "secret-456"


class FakeResp:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code = status
        self._body = body
        self.headers = headers or {}
        self.content = b"" if body is None else json.dumps(body).encode()
        self.text = self.content.decode()

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


@pytest.fixture
def lb(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False)
    monkeypatch.setattr(letterboxd, "SessionLocal", Session)
    for k, v in {"LETTERBOXD_API_KEY": KEY, "LETTERBOXD_API_SECRET": SECRET,
                 "LETTERBOXD_USERNAME": "me", "LETTERBOXD_PASSWORD": "pw-789"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(letterboxd, "MIN_INTERVAL", 0)
    monkeypatch.setattr(letterboxd, "_blocked_until", 0.0)
    monkeypatch.setattr(letterboxd, "_last_call", 0.0)

    class Http:
        def __init__(self):
            self.queue, self.calls = [], []

        def __call__(self, method, url, data=None, headers=None, timeout=None):
            q = parse_qs(urlparse(url).query)
            self.calls.append({"method": method, "path": urlparse(url).path.replace("/api/v0", ""),
                               "query": q, "form": parse_qs((data or b"").decode()) if headers.get("Content-Type", "").startswith("application/x-www") else None,
                               "json": json.loads(data) if data and headers.get("Content-Type") == "application/json" else None,
                               "auth": headers.get("Authorization"), "ua": headers.get("User-Agent")})
            item = self.queue.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

    http = Http()
    monkeypatch.setattr(requests, "request", http)
    http.session = Session
    return http


TOKEN = {"access_token": "tok-1", "refresh_token": "ref-1", "expires_in": 3600}


def stored_token(Session):
    db = Session()
    try:
        row = db.get(Meta, "lb_token")
        return json.loads(row.value) if row and row.value else None
    finally:
        db.close()


def test_signature_value(monkeypatch):
    monkeypatch.setenv("LETTERBOXD_API_KEY", KEY)
    monkeypatch.setenv("LETTERBOXD_API_SECRET", SECRET)
    url = letterboxd.signed_url("POST", "/log-entries", {"a": "b"}, b'{"x":1}')
    base, _, sig = url.rpartition("&signature=")
    want = hmac.new(SECRET.encode(), b"POST\0" + base.encode() + b"\0" + b'{"x":1}', hashlib.sha256).hexdigest()
    assert sig == want
    q = parse_qs(urlparse(base).query)
    assert q["apikey"] == [KEY] and q["a"] == ["b"] and "nonce" in q and "timestamp" in q


def test_first_call_logs_in_and_later_calls_reuse_the_token(lb):
    lb.queue = [FakeResp(200, TOKEN), FakeResp(200, {"id": "9EhI"}), FakeResp(200, {"id": "2a1m"})]
    assert letterboxd.find_film_id(302946) == "9EhI"
    assert letterboxd.find_film_id(603) == "2a1m"
    assert [c["path"] for c in lb.calls] == ["/auth/token", "/film/tmdb:302946", "/film/tmdb:603"]
    assert lb.calls[0]["form"]["grant_type"] == ["password"] and lb.calls[0]["auth"] is None
    assert lb.calls[1]["auth"] == "Bearer tok-1" and lb.calls[1]["ua"].startswith("Buddharr/")
    assert stored_token(lb.session)["access_token"] == "tok-1"


def test_expired_token_is_refreshed_without_a_bearer_header(lb):
    db = lb.session()
    db.add(Meta(key="lb_token", value=json.dumps({
        "access_token": "old", "refresh_token": "ref-1",
        "expires_at": (datetime.utcnow() - timedelta(minutes=5)).isoformat()})))
    db.commit(); db.close()
    lb.queue = [FakeResp(200, {"access_token": "new", "refresh_token": "ref-2", "expires_in": 3600}),
                FakeResp(200, {"id": "9EhI"})]
    letterboxd.find_film_id(1)
    refresh = lb.calls[0]
    assert refresh["form"]["grant_type"] == ["refresh_token"] and refresh["auth"] is None
    assert lb.calls[1]["auth"] == "Bearer new"


def test_rejected_refresh_falls_back_to_password_login(lb):
    db = lb.session()
    db.add(Meta(key="lb_token", value=json.dumps({
        "access_token": "old", "refresh_token": "dead",
        "expires_at": (datetime.utcnow() - timedelta(minutes=5)).isoformat()})))
    db.commit(); db.close()
    lb.queue = [FakeResp(400, {"error": "invalid_grant"}), FakeResp(200, TOKEN), FakeResp(200, {"id": "x"})]
    assert letterboxd.find_film_id(1) == "x"
    assert [c["form"]["grant_type"][0] for c in lb.calls[:2]] == ["refresh_token", "password"]


def test_a_rejected_token_triggers_one_relogin_then_succeeds(lb):
    lb.queue = [FakeResp(200, TOKEN), FakeResp(401, {}), FakeResp(200, {**TOKEN, "access_token": "tok-2"}),
                FakeResp(200, {"id": "x"})]
    assert letterboxd.find_film_id(1) == "x"
    assert lb.calls[-1]["auth"] == "Bearer tok-2"


def test_persistent_rejection_is_an_auth_error(lb):
    lb.queue = [FakeResp(200, TOKEN), FakeResp(403, {}), FakeResp(401, {})]
    with pytest.raises(letterboxd.LetterboxdError) as e:
        letterboxd.find_film_id(1)
    assert e.value.kind == "auth"


def test_429_pauses_the_whole_client(lb):
    lb.queue = [FakeResp(200, TOKEN), FakeResp(429, {}, {"Retry-After": "300"})]
    with pytest.raises(letterboxd.LetterboxdError) as e:
        letterboxd.find_film_id(1)
    assert e.value.kind == "retry" and e.value.retry_after == 300 and e.value.status == 429
    assert 290 < letterboxd.blocked_for() <= 300
    n = len(lb.calls)
    with pytest.raises(letterboxd.LetterboxdError):
        letterboxd.find_film_id(2)
    assert len(lb.calls) == n                       # no request while paused


def test_server_errors_are_retryable_and_client_errors_are_not(lb):
    lb.queue = [FakeResp(200, TOKEN), FakeResp(503, {})]
    with pytest.raises(letterboxd.LetterboxdError) as e:
        letterboxd.find_film_id(1)
    assert e.value.kind == "retry"
    lb.queue = [FakeResp(404, {"message": "nope"})]
    with pytest.raises(letterboxd.LetterboxdError) as e:
        letterboxd.find_film_id(1)
    assert e.value.kind == "client" and "not found" in str(e.value)
    lb.queue = [FakeResp(400, {"message": "bad rating"})]
    with pytest.raises(letterboxd.LetterboxdError) as e:
        letterboxd.film_relationship("x")
    assert e.value.kind == "client" and "bad rating" in str(e.value)


def test_secrets_and_signed_urls_never_reach_error_text(lb):
    url = f"https://api.letterboxd.com/api/v0/auth/token?apikey={KEY}&nonce=n&timestamp=1&signature=abcdef"
    lb.queue = [requests.ConnectionError(f"Max retries exceeded with url: {url} (password=pw-789 {SECRET})")]
    with pytest.raises(letterboxd.LetterboxdError) as e:
        letterboxd.find_film_id(1)
    text = str(e.value)
    for secret in (KEY, SECRET, "pw-789", "abcdef"):
        assert secret not in text
    assert e.value.__suppress_context__


def test_log_entry_sends_rating_date_and_rewatch(lb):
    lb.queue = [FakeResp(200, TOKEN), FakeResp(200, {"id": "hE0zeN"})]
    assert letterboxd.log_entry("9EhI", 7, date(2026, 12, 5), True) == "hE0zeN"
    body = lb.calls[-1]["json"]
    assert body == {"filmId": "9EhI", "rating": 3.5,
                    "diaryDetails": {"diaryDate": "2026-12-05", "rewatch": True}}
    assert lb.calls[-1]["method"] == "POST" and lb.calls[-1]["path"] == "/log-entries"


def test_without_a_date_the_film_is_only_marked_watched(lb):
    lb.queue = [FakeResp(200, TOKEN), FakeResp(200, {"data": {}, "messages": []})]
    assert letterboxd.log_entry("9EhI", 7, None, False) == ""
    call = lb.calls[-1]
    assert call["method"] == "PATCH" and call["path"] == "/film/9EhI/me"
    assert call["json"] == {"watched": True, "rating": 3.5}


def test_without_a_date_a_review_has_no_diary_details(lb):
    lb.queue = [FakeResp(200, TOKEN), FakeResp(200, {"id": "a"})]
    letterboxd.log_entry("F", None, None, False, review="Toll")
    assert lb.calls[-1]["path"] == "/log-entries" and "diaryDetails" not in lb.calls[-1]["json"]


def test_refused_watched_mark_is_an_error(lb):
    lb.queue = [FakeResp(200, TOKEN), FakeResp(200, {"messages": [{"type": "Error", "title": "no"}]})]
    with pytest.raises(letterboxd.LetterboxdError) as e:
        letterboxd.log_entry("F", None, None, False)
    assert e.value.kind == "client"


def test_out_of_range_rating_is_rejected_before_any_request(lb):
    for bad in (0, 11):
        with pytest.raises(letterboxd.LetterboxdError) as e:
            letterboxd.log_entry("9EhI", bad, date(2026, 1, 1), False)
        assert e.value.kind == "client"
    assert lb.calls == []


def test_film_relationship_unwraps_the_relationship(lb):
    lb.queue = [FakeResp(200, TOKEN), FakeResp(200, {"relationship": {"watched": True, "diaryEntries": []}})]
    assert letterboxd.film_relationship("9EhI")["watched"] is True


def test_requests_are_spaced(lb, monkeypatch):
    monkeypatch.setattr(letterboxd, "MIN_INTERVAL", 3.0)
    sleeps = []
    monkeypatch.setattr(letterboxd.time, "sleep", lambda s: sleeps.append(s))
    lb.queue = [FakeResp(200, TOKEN), FakeResp(200, {"id": "a"}), FakeResp(200, {"id": "b"})]
    letterboxd.find_film_id(1)
    letterboxd.find_film_id(2)
    assert sleeps and all(0 < s <= 3.0 for s in sleeps)


def test_configured_needs_all_four_settings(monkeypatch):
    for k in ("LETTERBOXD_API_KEY", "LETTERBOXD_API_SECRET", "LETTERBOXD_USERNAME", "LETTERBOXD_PASSWORD"):
        monkeypatch.setenv(k, "x")
    assert letterboxd.configured() is True
    monkeypatch.setenv("LETTERBOXD_PASSWORD", "")
    assert letterboxd.configured() is False


def test_log_entry_sends_like_review_and_tags_only_when_given(lb):
    lb.queue = [FakeResp(200, TOKEN), FakeResp(200, {"id": "a"}), FakeResp(200, {"id": "b"})]
    letterboxd.log_entry("F", 8, date(2026, 1, 2), False)
    assert set(lb.calls[-1]["json"]) == {"filmId", "rating", "diaryDetails"}
    letterboxd.log_entry("F", 8, date(2026, 1, 2), False, like=True, review="  Toll  ", tags=["kino", " ", "mit anna"])
    body = lb.calls[-1]["json"]
    assert body["like"] is True and body["tags"] == ["kino", "mit anna"]
    assert body["review"] == {"text": "Toll", "containsSpoilers": False}
