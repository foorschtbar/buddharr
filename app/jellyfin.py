import logging
import os
import re
import threading
import time
from datetime import datetime, timezone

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


def get_cover(item_id, width: int = 600) -> bytes | None:
    """The item's primary image (poster) as JPEG bytes, or ``None`` when there
    is none or Jellyfin cannot be reached."""
    if not (item_id and jellyfin_configured()):
        return None
    try:
        resp = requests.get(
            f"{_base_url()}/Items/{item_id}/Images/Primary",
            params={"maxWidth": width, "quality": 90},
            headers=_headers(), timeout=15,
        )
    except requests.RequestException:
        return None
    if resp.status_code != 200 or not resp.content:
        return None
    return resp.content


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


# --- watch state (Housekeeper) --------------------------------------------
# Read-only: asks Jellyfin which movies the configured user has played.

_user_lock = threading.Lock()
_user_cache = {"id": None}


def parse_jellyfin_date(value):
    """Parse Jellyfin's ISO timestamps (``2026-12-05T14:02:11.0000000Z``,
    seven fractional digits) into a naive-UTC ``datetime`` like the rest of
    the app. Returns ``None`` for empty or unparsable values."""
    if not value or not isinstance(value, str):
        return None
    text = value.strip().replace("Z", "+00:00")
    text = re.sub(r"(\.\d{6})\d+", r"\1", text)  # keep microseconds only
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.year <= 1:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def resolve_user_id():
    """The Jellyfin user the Housekeeper watches: ``JELLYFIN_USER_ID``, or
    ``JELLYFIN_USERNAME`` resolved through ``GET /Users``. ``None`` when
    neither is set or the name is unknown. The result is cached."""
    explicit = os.environ.get("JELLYFIN_USER_ID", "").strip()
    if explicit:
        return explicit
    name = os.environ.get("JELLYFIN_USERNAME", "").strip()
    if not name or not jellyfin_configured():
        return None
    with _user_lock:
        if _user_cache["id"]:
            return _user_cache["id"]
        resp = requests.get(f"{_base_url()}/Users", headers=_headers(), timeout=15)
        resp.raise_for_status()
        for user in resp.json():
            if (user.get("Name") or "").lower() == name.lower():
                _user_cache["id"] = user.get("Id")
                return _user_cache["id"]
    logger.warning("Jellyfin: no user named %r", name)
    return None


def _state_from_item(item: dict) -> dict:
    data = item.get("UserData") or {}
    return {
        "item_id": item.get("Id"),
        "tmdb_id": (item.get("ProviderIds") or {}).get("Tmdb"),
        "path": item.get("Path"),
        "name": item.get("Name"),
        "played": bool(data.get("Played")),
        "play_count": data.get("PlayCount") or 0,
        "last_played": parse_jellyfin_date(data.get("LastPlayedDate")),
    }


_ITEM_PARAMS = {
    "includeItemTypes": "Movie",
    "fields": "ProviderIds,Path",
    "enableUserData": "true",
    "enableImages": "false",
}


def list_movie_states(user_id: str) -> list[dict]:
    """Every movie with the user's watch state (one request)."""
    resp = requests.get(
        f"{_base_url()}/Items",
        params={**_ITEM_PARAMS, "userId": user_id, "recursive": "true"},
        headers=_headers(),
        timeout=60,
    )
    resp.raise_for_status()
    return [_state_from_item(i) for i in resp.json().get("Items", []) if i.get("Id")]


def get_movie_state(user_id: str, item_id: str):
    """Authoritative state of one movie, or ``None`` if Jellyfin does not
    know the item (or it is not a movie)."""
    resp = requests.get(
        f"{_base_url()}/Items",
        params={**_ITEM_PARAMS, "userId": user_id, "ids": item_id},
        headers=_headers(),
        timeout=15,
    )
    resp.raise_for_status()
    items = resp.json().get("Items", [])
    return _state_from_item(items[0]) if items else None


def is_playing(user_id: str, item_id: str) -> bool:
    """Whether the user has the item in a player right now (paused counts).
    Raises when Jellyfin cannot be asked."""
    resp = requests.get(f"{_base_url()}/Sessions", headers=_headers(), timeout=15)
    resp.raise_for_status()
    return any(
        s.get("UserId") == user_id
        and (s.get("NowPlayingItem") or {}).get("Id") == item_id
        for s in resp.json()
    )


def mark_played(user_id: str, item_id: str, played_at=None) -> dict:
    """Mark a movie as watched for the user. ``played_at`` is naive UTC.
    Returns Jellyfin's user data (``last_played``); raises on failure."""
    params = {"userId": user_id}
    if played_at:
        params["datePlayed"] = played_at.strftime("%Y-%m-%dT%H:%M:%SZ")
    resp = requests.post(f"{_base_url()}/UserPlayedItems/{item_id}",
                         params=params, headers=_headers(), timeout=15)
    if resp.status_code == 404:   # Jellyfin before 10.9
        params.pop("userId")
        resp = requests.post(f"{_base_url()}/Users/{user_id}/PlayedItems/{item_id}",
                             params=params, headers=_headers(), timeout=15)
    resp.raise_for_status()
    data = resp.json() or {}
    return {"last_played": parse_jellyfin_date(data.get("LastPlayedDate"))}


def notify_media_deleted(path) -> bool:
    """Tell Jellyfin a movie's files are gone so it drops the item soon (the
    same call Radarr's Jellyfin connection makes), falling back to a library
    refresh. Best-effort: returns whether either call worked, never raises."""
    if not jellyfin_configured():
        return False
    if path:
        try:
            resp = requests.post(
                f"{_base_url()}/Library/Media/Updated",
                json={"Updates": [{"Path": path, "UpdateType": "Deleted"}]},
                headers=_headers(),
                timeout=15,
            )
            resp.raise_for_status()
            return True
        except Exception as exc:  # noqa: BLE001 - fall back to a full refresh
            logger.warning("Jellyfin Media/Updated failed (%s): %s", path, exc)
    try:
        resp = requests.post(
            f"{_base_url()}/Library/Refresh", headers=_headers(), timeout=15
        )
        resp.raise_for_status()
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("Jellyfin library refresh failed: %s", exc)
        return False
