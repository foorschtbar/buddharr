"""Letterboxd client for the Housekeeper (unofficial API).

Uses the app credentials Letterboxd hands to its mobile app, so it can break
or be blocked at any time. Everything here is therefore defensive:

* every request is signed (HMAC-SHA256 over ``METHOD \\0 URL \\0 body``),
* requests are spaced out and a 429 pauses the whole client for the
  ``Retry-After`` the server names (Cloudflare blocks for ~5 minutes after a
  short burst),
* errors are classified (:class:`LetterboxdError`) so the caller can retry,
  give up or ask for attention, and their text never contains the API key,
  signature, password or token (request URLs carry ``apikey``/``signature``).

Configuration: ``LETTERBOXD_API_KEY``, ``LETTERBOXD_API_SECRET``,
``LETTERBOXD_USERNAME``, ``LETTERBOXD_PASSWORD``.
"""
import hashlib
import hmac
import json
import logging
import os
import re
import threading
import time
import uuid
from datetime import datetime, timedelta
from urllib.parse import urlencode

import requests

from .database import SessionLocal
from .models import Meta

logger = logging.getLogger("app.letterboxd")

BASE = "https://api.letterboxd.com/api/v0"
USER_AGENT = "Buddharr/1.0"
TOKEN_KEY = "lb_token"

# Minimum gap between two requests (seconds) and the default pause after a 429.
MIN_INTERVAL = 3.0
DEFAULT_RETRY_AFTER = 300
# Renew the access token this long before it expires.
TOKEN_MARGIN = 120

_lock = threading.Lock()           # one request at a time
_last_call = 0.0
_blocked_until = 0.0               # monotonic time until which we stay quiet


class LetterboxdError(Exception):
    """``kind``: ``retry`` (network, 5xx, 429), ``auth`` (credentials or
    signature rejected) or ``client`` (the request itself is not acceptable,
    e.g. film not found). ``retry_after`` is set for 429."""

    def __init__(self, message, kind="retry", retry_after=None, status=None):
        super().__init__(message)
        self.kind = kind
        self.retry_after = retry_after
        self.status = status


# --- configuration ---------------------------------------------------------

def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


def configured() -> bool:
    return all(
        _env(k) for k in (
            "LETTERBOXD_API_KEY", "LETTERBOXD_API_SECRET",
            "LETTERBOXD_USERNAME", "LETTERBOXD_PASSWORD",
        )
    )


def blocked_for() -> float:
    """Seconds until requests are allowed again (0 when not paused)."""
    return max(0.0, _blocked_until - time.monotonic())


def _scrub(text: str) -> str:
    """Remove secrets and signed-URL parameters from an error message."""
    for name in ("LETTERBOXD_API_SECRET", "LETTERBOXD_PASSWORD", "LETTERBOXD_API_KEY"):
        value = _env(name)
        if value:
            text = text.replace(value, "<redacted>")
    return re.sub(r"(apikey|signature|nonce|timestamp)=[^&\s'\"]+", r"\1=<redacted>", text)


# --- signing ---------------------------------------------------------------

def sign(method: str, url: str, body: bytes, secret: str) -> str:
    """Hex HMAC-SHA256 of ``METHOD \\0 URL \\0 body`` (the URL already carries
    ``apikey``, ``nonce`` and ``timestamp``, but not ``signature``)."""
    msg = method.encode() + b"\0" + url.encode() + b"\0" + body
    return hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()


def signed_url(method: str, path: str, params, body: bytes) -> str:
    query = dict(params or {})
    query["apikey"] = _env("LETTERBOXD_API_KEY")
    query["nonce"] = str(uuid.uuid4())
    query["timestamp"] = str(int(time.time()))
    url = f"{BASE}{path}?{urlencode(query)}"
    return f"{url}&signature={sign(method, url, body, _env('LETTERBOXD_API_SECRET'))}"


# --- transport -------------------------------------------------------------

def _send(method, path, params=None, json_body=None, form=None, token=None):
    """One signed request, spaced and classified. Returns the parsed JSON
    (``None`` for empty bodies); raises :class:`LetterboxdError`."""
    global _last_call, _blocked_until

    wait = blocked_for()
    if wait > 0:
        raise LetterboxdError(
            f"Letterboxd is paused for another {int(wait)} s (rate limit)",
            kind="retry", retry_after=int(wait) + 1, status=429,
        )

    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    body = b""
    if json_body is not None:
        body = json.dumps(json_body).encode()
        headers["Content-Type"] = "application/json"
    elif form is not None:
        body = urlencode(form).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    if token:
        headers["Authorization"] = f"Bearer {token}"

    with _lock:
        gap = MIN_INTERVAL - (time.monotonic() - _last_call)
        if gap > 0:
            time.sleep(gap)
        url = signed_url(method, path, params, body)
        try:
            resp = requests.request(
                method, url, data=body or None, headers=headers, timeout=30
            )
        except requests.RequestException as exc:
            raise LetterboxdError(_scrub(f"{type(exc).__name__}: {exc}")) from None
        finally:
            _last_call = time.monotonic()

    status = resp.status_code
    if status == 429:
        retry_after = _int(resp.headers.get("Retry-After")) or DEFAULT_RETRY_AFTER
        _blocked_until = time.monotonic() + retry_after
        raise LetterboxdError(
            f"Letterboxd is throttling (429), retrying in {retry_after} s",
            kind="retry", retry_after=retry_after, status=429,
        )
    if status in (401, 403):
        raise LetterboxdError(f"Letterboxd rejects the request (HTTP {status})",
                              kind="auth", status=status)
    if status >= 500:
        raise LetterboxdError(f"Letterboxd unavailable (HTTP {status})",
                              kind="retry", status=status)
    if status >= 400:
        raise LetterboxdError(
            _scrub(f"HTTP {status}: {_error_text(resp)}"), kind="client", status=status
        )
    if status == 204 or not resp.content:
        return None
    try:
        return resp.json()
    except ValueError:
        raise LetterboxdError("Invalid response from Letterboxd", kind="retry") from None


def _int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _error_text(resp) -> str:
    try:
        data = resp.json()
        return str(data.get("message") or data.get("error_description") or data.get("error") or data)[:200]
    except ValueError:
        return (resp.text or "")[:200]


# --- token -----------------------------------------------------------------

def _load_token():
    db = SessionLocal()
    try:
        row = db.get(Meta, TOKEN_KEY)
        return json.loads(row.value) if row and row.value else None
    except ValueError:
        return None
    finally:
        db.close()


def _save_token(token):
    db = SessionLocal()
    try:
        row = db.get(Meta, TOKEN_KEY)
        value = json.dumps(token) if token else None
        if row is None:
            db.add(Meta(key=TOKEN_KEY, value=value))
        else:
            row.value = value
        db.commit()
    finally:
        db.close()


def _store(data: dict) -> dict:
    token = {
        "access_token": data["access_token"],
        "refresh_token": data.get("refresh_token"),
        "expires_at": (datetime.utcnow() + timedelta(seconds=int(data.get("expires_in", 3600)))).isoformat(),
    }
    _save_token(token)
    return token


def _login() -> dict:
    data = _send("POST", "/auth/token", form={
        "grant_type": "password",
        "username": _env("LETTERBOXD_USERNAME"),
        "password": _env("LETTERBOXD_PASSWORD"),
    })
    if not data or "access_token" not in data:
        raise LetterboxdError("Login answered without a token", kind="auth")
    return _store(data)


def _refresh(token: dict) -> dict:
    # No Authorization header here: with a Bearer token the refresh is refused.
    data = _send("POST", "/auth/token", form={
        "grant_type": "refresh_token", "refresh_token": token["refresh_token"],
    })
    if not data or "access_token" not in data:
        raise LetterboxdError("Refresh answered without a token", kind="auth")
    return _store(data)


def _valid(token) -> bool:
    if not token or not token.get("access_token"):
        return False
    try:
        expires = datetime.fromisoformat(token["expires_at"])
    except (KeyError, ValueError):
        return False
    return expires - timedelta(seconds=TOKEN_MARGIN) > datetime.utcnow()


def _access_token() -> str:
    token = _load_token()
    if _valid(token):
        return token["access_token"]
    if token and token.get("refresh_token"):
        try:
            return _refresh(token)["access_token"]
        except LetterboxdError as exc:
            if exc.kind != "auth" and exc.status != 400:
                raise                      # network/429: do not log in again now
    return _login()["access_token"]


def _api(method, path, params=None, json_body=None):
    """An authenticated call; on a rejected token log in once and retry."""
    token = _access_token()
    try:
        return _send(method, path, params, json_body, token=token)
    except LetterboxdError as exc:
        if exc.kind != "auth":
            raise
    _save_token(None)
    return _send(method, path, params, json_body, token=_login()["access_token"])


# --- what the Housekeeper needs -------------------------------------------

def find_film_id(tmdb_id: int) -> str:
    """Letterboxd's id for a TMDB movie id."""
    try:
        film = _api("GET", f"/film/tmdb:{tmdb_id}")
    except LetterboxdError as exc:
        if exc.status == 404:
            raise LetterboxdError("Movie not found on Letterboxd", kind="client", status=404) from None
        raise
    if not film or not film.get("id"):
        raise LetterboxdError("Movie not found on Letterboxd", kind="client")
    return film["id"]


def film_relationship(film_id: str) -> dict:
    """The member's relationship to the film (watched, rating, diary entries)."""
    data = _api("GET", f"/film/{film_id}/me") or {}
    return data.get("relationship", data)


def log_entry(film_id: str, half_stars: int | None, watched_on, rewatch: bool,
              like: bool = False, review: str | None = None, tags=None) -> str:
    """Create a diary entry. ``half_stars`` is 1..10, or ``None`` for a diary
    entry without a rating; ``watched_on`` a date, or ``None`` for "just
    watched": no diary date (with a review an undated review is posted,
    otherwise the film is only marked as watched and the return is ``""``).
    Optional: ``like`` (heart), ``review`` text and a list of ``tags``."""
    if half_stars is not None and not 1 <= half_stars <= 10:
        raise LetterboxdError("Rating outside 0.5 to 5", kind="client")
    if watched_on is None and not (review and review.strip()):
        _mark_watched(film_id, half_stars, like)
        return ""
    body = {"filmId": film_id}
    if watched_on is not None:
        body["diaryDetails"] = {"diaryDate": watched_on.isoformat(), "rewatch": bool(rewatch)}
    if half_stars is not None:
        body["rating"] = half_stars / 2
    if like:
        body["like"] = True
    if review and review.strip():
        body["review"] = {"text": review.strip()[:100000], "containsSpoilers": False}
    tags = [t.strip() for t in (tags or []) if t and t.strip()]
    if tags:
        body["tags"] = tags
    entry = _api("POST", "/log-entries", json_body=body) or {}
    entry = entry.get("logEntry", entry)
    return entry.get("id", "")


def _mark_watched(film_id: str, half_stars: int | None, like: bool) -> None:
    """Set watched (plus rating and like) on the film without a diary entry.
    Tags belong to diary entries and reviews, so there are none here."""
    body = {"watched": True}
    if half_stars is not None:
        body["rating"] = half_stars / 2
    if like:
        body["liked"] = True
    data = _api("PATCH", f"/film/{film_id}/me", json_body=body) or {}
    # this endpoint can answer 200 and still refuse a change
    errors = [m for m in data.get("messages") or [] if m.get("type") == "Error"]
    if errors:
        raise LetterboxdError(
            _scrub(str(errors[0].get("title") or errors[0].get("code"))[:200]), kind="client")
