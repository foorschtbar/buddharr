import logging
import os
import threading
import time

import requests

logger = logging.getLogger("app.jellyfin")

# The item -> item-id lookup is cached; a "download all" run would
# otherwise re-fetch the whole library for every title. Kept per kind
# (movie / series) because TMDB movie and TV ids are separate namespaces.
_CACHE_TTL = 300
_lock = threading.Lock()
_cache = {
    "at": 0.0,
    "movie": {"by_tmdb": {}, "by_path": {}},
    "series": {"by_tmdb": {}, "by_path": {}},
}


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
            "includeItemTypes": "Movie,Series",
            "fields": "ProviderIds,Path",
            "enableImages": "false",
        },
        headers=_headers(),
        timeout=30,
    )
    resp.raise_for_status()

    index = {
        "movie": {"by_tmdb": {}, "by_path": {}},
        "series": {"by_tmdb": {}, "by_path": {}},
    }
    for item in resp.json().get("Items", []):
        item_id = item.get("Id")
        if not item_id:
            continue
        kind = "series" if item.get("Type") == "Series" else "movie"
        tmdb = (item.get("ProviderIds") or {}).get("Tmdb")
        if tmdb:
            index[kind]["by_tmdb"][str(tmdb)] = item_id
        if item.get("Path"):
            index[kind]["by_path"][item["Path"]] = item_id
    return index


def _index(force: bool = False):
    with _lock:
        now = time.monotonic()
        stale = (
            force
            or not _cache["movie"]["by_tmdb"]
            or not _cache["series"]["by_tmdb"]
            or now - _cache["at"] > _CACHE_TTL
        )
        if stale:
            fresh = _load_index()
            _cache["movie"] = fresh["movie"]
            _cache["series"] = fresh["series"]
            _cache["at"] = now
        return _cache


def _find_item_id(tmdb_id, path, kind):
    for force in (False, True):  # retry once with a fresh index (new import)
        cache = _index(force=force)
        maps = cache[kind]
        if tmdb_id and str(tmdb_id) in maps["by_tmdb"]:
            return maps["by_tmdb"][str(tmdb_id)]
        if path and path in maps["by_path"]:
            return maps["by_path"][path]
    return None


def refresh_item(tmdb_id=None, path=None, kind="movie") -> bool:
    """Tell Jellyfin to re-read the title's local metadata so it picks up
    the freshly downloaded local trailer. Best-effort: logs and returns
    False on any problem, never raises.
    """
    if not jellyfin_configured():
        return False

    try:
        item_id = _find_item_id(tmdb_id, path, kind)
        if not item_id:
            logger.warning(
                "Jellyfin: no matching %s (tmdb=%s, path=%s)",
                kind, tmdb_id, path,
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
