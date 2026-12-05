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


def _headers() -> dict:
    return {"X-Api-Key": _api_key(), "accept": "application/json"}


def _require_configured() -> str:
    base = _base_url()
    if not base or not _api_key():
        raise RuntimeError("Radarr is not configured (RADARR_URL / RADARR_API_KEY)")
    return base


def get_movie(arr_id: int):
    """One movie (``GET /api/v3/movie/{id}``) or ``None`` if Radarr does not
    know that id (404)."""
    base = _require_configured()
    response = requests.get(
        f"{base}{API_PATH}/movie/{arr_id}", headers=_headers(), timeout=30
    )
    if response.status_code == 404:
        return None
    response.raise_for_status()
    return response.json()


def find_by_tmdb(tmdb_id: int) -> list[dict]:
    """Movies with that TMDB id (``GET /api/v3/movie?tmdbId=``)."""
    base = _require_configured()
    response = requests.get(
        f"{base}{API_PATH}/movie",
        params={"tmdbId": tmdb_id},
        headers=_headers(),
        timeout=30,
    )
    response.raise_for_status()
    return response.json()


def delete_movie(arr_id: int, delete_files: bool = True, add_exclusion: bool = True) -> None:
    """Remove the movie (``DELETE /api/v3/movie/{id}``): its files are deleted
    and it goes on the import exclusion list, so lists cannot re-add it.
    Deleting a large file from a NAS can take a while, hence the long timeout."""
    base = _require_configured()
    response = requests.delete(
        f"{base}{API_PATH}/movie/{arr_id}",
        params={
            "deleteFiles": str(delete_files).lower(),
            "addImportExclusion": str(add_exclusion).lower(),
        },
        headers=_headers(),
        timeout=180,
    )
    response.raise_for_status()


def exclusion_tmdb_ids() -> set[int]:
    """TMDB ids on the import exclusion list (``GET /api/v3/exclusions``)."""
    base = _require_configured()
    response = requests.get(f"{base}{API_PATH}/exclusions", headers=_headers(), timeout=30)
    response.raise_for_status()
    return {e["tmdbId"] for e in response.json() if e.get("tmdbId")}
