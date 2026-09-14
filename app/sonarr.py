import os

import requests

from .radarr import parse_radarr_date as parse_sonarr_date  # noqa: F401

API_PATH = "/api/v3"


def _base_url():
    return os.environ.get("SONARR_URL", "").strip().rstrip("/")


def _api_key():
    return os.environ.get("SONARR_API_KEY", "").strip()


def sonarr_configured() -> bool:
    return bool(_base_url() and _api_key())


def list_series() -> list[dict]:
    """Return every series Sonarr knows about (``GET /api/v3/series``).

    Each entry contains ``id``, ``tmdbId``, ``title``, ``year``, ``path``
    (the series root folder, valid inside this container via the shared
    /media mount) and ``statistics.episodeFileCount``.
    """
    base = _base_url()
    if not base or not _api_key():
        raise RuntimeError("Sonarr is not configured (SONARR_URL / SONARR_API_KEY)")

    response = requests.get(
        f"{base}{API_PATH}/series",
        headers={"X-Api-Key": _api_key(), "accept": "application/json"},
        timeout=30,
    )
    response.raise_for_status()
    return response.json()
