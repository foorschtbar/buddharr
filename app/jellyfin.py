import logging
import os
import threading
import time

import requests

logger = logging.getLogger("app.jellyfin")

# The movie -> item-id lookup is cached; a "search all" run would
# otherwise re-fetch the whole library for every movie.
_CACHE_TTL = 300
_lock = threading.Lock()
_cache = {"at": 0.0, "by_tmdb": {}, "by_path": {}}


def _base_url() -> str:
    return os.environ.get("JELLYFIN_URL", "").strip().rstrip("/")


def _api_key() -> str:
    return os.environ.get("JELLYFIN_API_KEY", "").strip()


def jellyfin_configured() -> bool:
    return bool(_base_url() and _api_key())


def _headers() -> dict:
    return {"Authorization": f'MediaBrowser Token="{_api_key()}"'}


def _load_index():
    resp = requests.get(
        f"{_base_url()}/Items",
        params={
            "recursive": "true",
            "includeItemTypes": "Movie",
            "fields": "ProviderIds,Path",
            "enableImages": "false",
        },
        headers=_headers(),
        timeout=30,
    )
    resp.raise_for_status()

    by_tmdb, by_path = {}, {}
    for item in resp.json().get("Items", []):
        item_id = item.get("Id")
        if not item_id:
            continue
        tmdb = (item.get("ProviderIds") or {}).get("Tmdb")
        if tmdb:
            by_tmdb[str(tmdb)] = item_id
        if item.get("Path"):
            by_path[item["Path"]] = item_id
    return by_tmdb, by_path


def _index(force: bool = False):
    with _lock:
        now = time.monotonic()
        stale = force or not _cache["by_tmdb"] or now - _cache["at"] > _CACHE_TTL
        if stale:
            _cache["by_tmdb"], _cache["by_path"] = _load_index()
            _cache["at"] = now
        return _cache["by_tmdb"], _cache["by_path"]


def _find_item_id(tmdb_id, movie_path):
    for force in (False, True):  # retry once with a fresh index (new import)
        by_tmdb, by_path = _index(force=force)
        if tmdb_id and str(tmdb_id) in by_tmdb:
            return by_tmdb[str(tmdb_id)]
        if movie_path and movie_path in by_path:
            return by_path[movie_path]
    return None


def refresh_movie(tmdb_id=None, movie_path=None) -> bool:
    """Tell Jellyfin to re-read the movie's local metadata so it picks up
    the freshly written ``<trailer>`` in the NFO. Best-effort: logs and
    returns False on any problem, never raises.
    """
    if not jellyfin_configured():
        return False

    try:
        item_id = _find_item_id(tmdb_id, movie_path)
        if not item_id:
            logger.warning(
                "Jellyfin: no matching movie (tmdb=%s, path=%s)", tmdb_id, movie_path
            )
            return False

        resp = requests.post(
            f"{_base_url()}/Items/{item_id}/Refresh",
            params={
                "metadataRefreshMode": "FullRefresh",
                "imageRefreshMode": "None",
                "replaceAllMetadata": "false",
                "replaceAllImages": "false",
            },
            headers=_headers(),
            timeout=15,
        )
        resp.raise_for_status()
        logger.info("Jellyfin: queued metadata refresh for item %s", item_id)
        return True
    except Exception as exc:  # noqa: BLE001 - never break a trailer search
        logger.warning("Jellyfin refresh failed (tmdb=%s): %s", tmdb_id, exc)
        return False
