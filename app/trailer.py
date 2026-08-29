import logging
import os
import re
from datetime import datetime
from pathlib import Path
import xml.etree.ElementTree as ET

import requests
from sqlalchemy.orm import Session

from . import download, jellyfin
from .models import Movie

logger = logging.getLogger("app.trailer")

TMDB_URL = "https://api.themoviedb.org/3"


def configured_language():
    return os.environ.get("TRAILER_LANGUAGE", "en-US").strip() or "en-US"


LANGUAGE_MAP = {
    "german": ("de-DE", "de"),
    "de": ("de-DE", "de"),
    "de-de": ("de-DE", "de"),
    "english": ("en-US", "en"),
    "en": ("en-US", "en"),
    "en-us": ("en-US", "en"),
    "french": ("fr-FR", "fr"),
    "fr": ("fr-FR", "fr"),
    "spanish": ("es-ES", "es"),
    "es": ("es-ES", "es"),
    "italian": ("it-IT", "it"),
    "it": ("it-IT", "it"),
    "dutch": ("nl-NL", "nl"),
    "nl": ("nl-NL", "nl"),
    "polish": ("pl-PL", "pl"),
    "pl": ("pl-PL", "pl"),
}


def language_candidates():
    key = configured_language().lower()
    return LANGUAGE_MAP.get(key, (key, key.split("-")[0]))


def get_tmdb_videos(tmdb_id: int, language: str):
    token = os.environ.get("TMDB_TOKEN")
    if not token:
        raise RuntimeError("TMDB_TOKEN is not configured")

    response = requests.get(
        f"{TMDB_URL}/movie/{tmdb_id}/videos",
        params={"language": language},
        headers={
            "Authorization": f"Bearer {token}",
            "accept": "application/json",
        },
        timeout=20,
    )
    response.raise_for_status()
    return response.json().get("results", [])


def find_trailer(tmdb_id: int):
    candidates = []
    requested, fallback = language_candidates()

    for language in dict.fromkeys((requested, fallback)):
        for video in get_tmdb_videos(tmdb_id, language):
            if video.get("site") != "YouTube":
                continue
            if video.get("type") != "Trailer":
                continue
            if not video.get("key"):
                continue

            item = dict(video)
            item["_requested_language"] = language
            candidates.append(item)

    if not candidates:
        return None

    wanted_prefix = fallback

    def score(video):
        name = video.get("name", "").lower()
        iso = (video.get("iso_639_1") or "").lower()
        score_value = 0

        if video.get("official"):
            score_value += 100
        if iso == wanted_prefix:
            score_value += 100
        if video.get("_requested_language") == requested:
            score_value += 20
        if "trailer" in name:
            score_value += 20

        language_words = {
            "de": ("deutsch", "german"),
            "en": ("english", "official"),
            "fr": ("français", "french"),
            "es": ("español", "spanish"),
            "it": ("italiano", "italian"),
        }.get(wanted_prefix, ())
        if any(word in name for word in language_words):
            score_value += 20

        return score_value

    candidates.sort(key=score, reverse=True)
    return candidates[0]


def replace_trailer_in_nfo(nfo_path: str, youtube_id: str):
    path = Path(nfo_path)
    if not path.exists():
        raise FileNotFoundError(f"NFO not found: {nfo_path}")

    content = path.read_text(encoding="utf-8")

    # Kodi/Jellyfin/Radarr .nfo files are frequently not strictly
    # well-formed XML (trailing URLs after </movie>, unescaped &, ...).
    # Those consumers tolerate it, and so do we: the edit below is a
    # text-level regex, not an XML tree rewrite. Only bail out if the
    # file has no recognisable <movie> root at all.
    try:
        # parse from the file so the XML encoding declaration is honoured
        ET.parse(path)
    except ET.ParseError as exc:
        if not re.search(r"</movie\s*>", content, re.IGNORECASE):
            raise RuntimeError(f"NFO is not a valid movie NFO: {exc}") from exc
        logger.warning(
            "NFO %s is not well-formed XML (%s) - editing as text", nfo_path, exc
        )

    trailer_value = (
        "plugin://plugin.video.youtube/play/"
        f"?video_id={youtube_id}"
    )

    pattern = re.compile(
        r"<trailer(?:\s[^>]*)?>.*?</trailer>",
        re.IGNORECASE | re.DOTALL,
    )
    replacement = f"<trailer>{trailer_value}</trailer>"

    if pattern.search(content):
        new_content = pattern.sub(replacement, content, count=1)
    else:
        close_tag = re.search(r"</movie\s*>", content, re.IGNORECASE)
        if not close_tag:
            raise RuntimeError("Could not find </movie> in NFO")
        pos = close_tag.start()
        new_content = content[:pos] + replacement + "\n" + content[pos:]

    if new_content != content:
        backup = path.with_suffix(path.suffix + ".bak")
        backup.write_text(content, encoding="utf-8")
        path.write_text(new_content, encoding="utf-8")
        logger.info("Wrote <trailer> into %s", nfo_path)


def process_movie(db: Session, movie: Movie):
    """Find the movie's trailer on TMDB and download it. Returns True once
    a local trailer file exists. Status ends as ``downloaded`` /
    ``not_found`` / ``error``."""
    movie.status = "downloading"
    movie.error = None
    db.commit()

    try:
        if not movie.tmdb_id:
            raise RuntimeError("No TMDB ID available")

        result = find_trailer(movie.tmdb_id)
        movie.last_search = datetime.utcnow()

        if not result:
            logger.info(
                "No trailer for %r (tmdb=%s)", movie.title, movie.tmdb_id
            )
            movie.status = "not_found"
            db.commit()
            return False

        youtube_id = result["key"]
        movie.youtube_id = youtube_id
        movie.youtube_name = result.get("name")
        movie.youtube_url = f"https://www.youtube.com/watch?v={youtube_id}"
        movie.language = result.get("iso_639_1")
        movie.official = bool(result.get("official", False))

        # NFO <trailer> writing is disabled on purpose - we rely entirely
        # on the downloaded local <name>-trailer.mp4 (Jellyfin/Kodi/Plex
        # play that with priority, and the NFO tag only ever confused the
        # trailer picker with a second, English entry).
        # if movie.nfo_path:
        #     replace_trailer_in_nfo(movie.nfo_path, youtube_id)

        if not download.download_enabled():
            movie.trailer_file = None
            movie.download_error = "Download disabled (DOWNLOAD_TRAILERS=false)"
        elif not movie.movie_path:
            movie.trailer_file = None
            movie.download_error = "No movie file path known (Radarr only)"
        else:
            path, err = download.download_trailer(youtube_id, movie.movie_path)
            movie.trailer_file = str(path) if path else None
            movie.download_error = err

        if movie.trailer_file:
            movie.status = "downloaded"
            movie.download_error = None
            logger.info(
                "Downloaded trailer for %r: %s (%s%s)",
                movie.title, youtube_id, movie.language or "?",
                ", official" if movie.official else "",
            )
        else:
            movie.status = "error"
            logger.warning(
                "Trailer for %r not downloaded: %s",
                movie.title, movie.download_error,
            )

        db.commit()

        if movie.trailer_file:
            jellyfin.refresh_movie(
                tmdb_id=movie.tmdb_id, movie_path=movie.movie_path
            )
        return movie.status == "downloaded"

    except Exception as exc:
        logger.exception(
            "Trailer download failed for %r (id=%s, tmdb=%s)",
            movie.title, movie.id, movie.tmdb_id,
        )
        movie.status = "error"
        movie.error = str(exc)
        movie.last_search = datetime.utcnow()
        db.commit()
        return False
