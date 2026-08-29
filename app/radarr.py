import os
from datetime import datetime, timezone

import requests

API_PATH = "/api/v3"


def parse_radarr_date(value):
    """Parse an ISO date/datetime string from Radarr into a naive-UTC
    ``datetime`` (matching the rest of the app, which uses ``utcnow``).

    Returns ``None`` for empty values and Radarr's ``0001-01-01`` sentinel.
    """
    if not value or not isinstance(value, str):
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.year <= 1:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _base_url():
    return os.environ.get("RADARR_URL", "").strip().rstrip("/")


def _api_key():
    return os.environ.get("RADARR_API_KEY", "").strip()


def radarr_configured() -> bool:
    return bool(_base_url() and _api_key())


def list_movies() -> list[dict]:
    """Return every movie Radarr knows about (``GET /api/v3/movie``).

    Each entry contains ``id``, ``tmdbId``, ``title``, ``year``,
    ``hasFile`` and, when ``hasFile`` is true, a ``movieFile`` object
    whose ``path`` is valid inside this container (shared /media mount).
    """
    base = _base_url()
    if not base or not _api_key():
        raise RuntimeError("Radarr is not configured (RADARR_URL / RADARR_API_KEY)")

    response = requests.get(
        f"{base}{API_PATH}/movie",
        headers={"X-Api-Key": _api_key(), "accept": "application/json"},
        timeout=30,
    )
    response.raise_for_status()
    return response.json()
