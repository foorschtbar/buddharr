import logging
import os
import re
from datetime import datetime
from pathlib import Path
import xml.etree.ElementTree as ET

import requests
from sqlalchemy.orm import Session

from . import download, jellyfin
from .eventlog import log_event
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


# Native-ish word for the YouTube fallback search query. English adds
# nothing ("<title> trailer" already returns English trailers).
_SEARCH_LANGUAGE_WORD = {
    "de": "deutsch",
    "fr": "français",
    "es": "español",
    "it": "italiano",
    "nl": "nederlands",
    "pl": "polski",
}


def youtube_search_query(movie: Movie) -> str:
    """`"<title> <language> trailer"` for the plain YouTube fallback search."""
    _, fallback = language_candidates()
    word = _SEARCH_LANGUAGE_WORD.get(fallback, "")
    parts = [movie.title, word, "trailer"]
    return " ".join(p for p in parts if p)


def get_tmdb_videos(tmdb_id: int, language: str, media_type: str = "movie"):
    token = os.environ.get("TMDB_TOKEN")
    if not token:
        raise RuntimeError("TMDB_TOKEN is not configured")

    response = requests.get(
        f"{TMDB_URL}/{media_type}/{tmdb_id}/videos",
        params={"language": language},
        headers={
            "Authorization": f"Bearer {token}",
            "accept": "application/json",
        },
        timeout=20,
    )
    response.raise_for_status()
    return response.json().get("results", [])


def find_trailer(tmdb_id: int, media_type: str = "movie"):
    candidates = []
    requested, fallback = language_candidates()

    for language in dict.fromkeys((requested, fallback)):
        for video in get_tmdb_videos(tmdb_id, language, media_type):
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


def _apply_candidate(movie: Movie, candidate: dict):
    """Record the chosen trailer video on the movie row (no download yet)."""
    movie.youtube_id = candidate["key"]
    movie.youtube_name = candidate.get("name")
    movie.youtube_url = f"https://www.youtube.com/watch?v={candidate['key']}"
    movie.language = candidate.get("language")
    movie.official = bool(candidate.get("official", False))
    movie.trailer_source = candidate.get("source")


def _mark_downloaded(db: Session, movie: Movie, path):
    movie.trailer_file = str(path)
    movie.trailer_size = download.file_size(path)
    movie.download_error = None
    movie.status = "downloaded"
    logger.info(
        "Downloaded trailer for %r: %s (%s%s, %s)",
        movie.title, movie.youtube_id, movie.language or "?",
        ", official" if movie.official else "", movie.trailer_source,
    )
    db.commit()
    log_event("trailer", "trailer", f"{movie.title}: Trailer geladen",
              detail=f"{movie.youtube_id} · {movie.language or '?'}"
                     f"{' · offiziell' if movie.official else ''} · {movie.trailer_source}",
              tmdb_id=movie.tmdb_id, title=movie.title)
    jellyfin.refresh_item(
        tmdb_id=movie.tmdb_id, path=movie.movie_path, kind=movie.kind
    )


def process_movie(db: Session, movie: Movie):
    """Find the title's trailer on TMDB and download it. Returns True once
    a local trailer file exists. Status ends as ``downloaded`` /
    ``not_found`` / ``error``. Works for movies (Radarr) and series
    (Sonarr); series get the trailer in their root folder."""
    is_series = movie.kind == "series"
    media_type = "tv" if is_series else "movie"
    movie.status = "downloading"
    movie.error = None
    db.commit()

    try:
        # A TMDB id is preferred but not required: without one we skip the
        # TMDB lookup and rely on the YouTube-search fallback (e.g. a Sonarr
        # series that only has a TVDB id).
        tmdb_pick = find_trailer(movie.tmdb_id, media_type) if movie.tmdb_id else None
        movie.last_search = datetime.utcnow()
        if not movie.tmdb_id:
            logger.info(
                "No TMDB id for %r - relying on YouTube search fallback",
                movie.title,
            )

        # NFO <trailer> writing is disabled on purpose - we rely entirely
        # on the downloaded local <name>-trailer.mp4 (Jellyfin/Kodi/Plex
        # play that with priority, and the NFO tag only ever confused the
        # trailer picker with a second, English entry).
        # if movie.nfo_path and tmdb_pick:
        #     replace_trailer_in_nfo(movie.nfo_path, tmdb_pick["key"])

        # Ordered list of things to try. The TMDB pick first; a plain
        # YouTube search is appended lazily if that pick won't download.
        candidates = []
        if tmdb_pick:
            candidates.append(
                {
                    "key": tmdb_pick["key"],
                    "name": tmdb_pick.get("name"),
                    "language": tmdb_pick.get("iso_639_1"),
                    "official": bool(tmdb_pick.get("official", False)),
                    "source": "tmdb",
                }
            )

        # Not actually downloading (disabled / Radarr-only): keep the old
        # "record the TMDB pick, mark why it did not download" behaviour.
        if not (download.download_enabled() and movie.movie_path):
            if not candidates:
                logger.info(
                    "No trailer for %r (tmdb=%s)", movie.title, movie.tmdb_id
                )
                movie.status = "not_found"
                db.commit()
                log_event("trailer", "trailer", f"{movie.title}: kein Trailer gefunden",
                          status="warn", tmdb_id=movie.tmdb_id, title=movie.title)
                return False
            _apply_candidate(movie, candidates[0])
            movie.trailer_file = None
            movie.download_error = (
                "Download disabled (DOWNLOAD_TRAILERS=false)"
                if not download.download_enabled()
                else "No movie file path known (Radarr only)"
            )
            movie.status = "error"
            logger.warning(
                "Trailer for %r not downloaded: %s",
                movie.title, movie.download_error,
            )
            db.commit()
            log_event("trailer", "trailer", f"{movie.title}: Trailer nicht geladen",
                      status="err", detail=movie.download_error,
                      tmdb_id=movie.tmdb_id, title=movie.title)
            return False

        attempted = 0
        last_error = None
        for candidate in candidates:
            _apply_candidate(movie, candidate)
            attempted += 1
            path, err = download.download_trailer(
                candidate["key"], movie.movie_path, is_series=is_series
            )
            if path:
                _mark_downloaded(db, movie, path)
                return True
            last_error = err
            logger.info(
                "Trailer %s for %r did not download (%s)",
                candidate["key"], movie.title, err,
            )

        # TMDB had nothing usable - fall back to a plain YouTube search and
        # try its hits in turn (the first is often private / region-locked).
        if download.youtube_search_enabled():
            query = youtube_search_query(movie)
            logger.info("YouTube search for %r: %r", movie.title, query)
            _, fallback = language_candidates()
            hits = download.search_trailers(
                query, exclude=[c["key"] for c in candidates]
            )
            for video_id, video_title in hits:
                _apply_candidate(
                    movie,
                    {
                        "key": video_id,
                        "name": video_title,
                        "language": fallback,
                        "official": False,
                        "source": "youtube-search",
                    },
                )
                attempted += 1
                path, err = download.download_trailer(
                    video_id, movie.movie_path, is_series=is_series
                )
                if path:
                    _mark_downloaded(db, movie, path)
                    return True
                last_error = err
                logger.info(
                    "Search hit %s for %r did not download (%s)",
                    video_id, movie.title, err,
                )

        movie.trailer_file = None
        if attempted:
            movie.status = "error"
            movie.download_error = last_error or "No trailer could be downloaded"
            logger.warning(
                "Trailer for %r not downloaded: %s",
                movie.title, movie.download_error,
            )
        else:
            movie.status = "not_found"
            logger.info(
                "No trailer for %r (tmdb=%s)", movie.title, movie.tmdb_id
            )
        db.commit()
        log_event("trailer", "trailer",
                  f"{movie.title}: Trailer nicht geladen" if attempted
                  else f"{movie.title}: kein Trailer gefunden",
                  status="err" if attempted else "warn",
                  detail=movie.download_error if attempted else None,
                  tmdb_id=movie.tmdb_id, title=movie.title)
        return False

    except Exception as exc:
        logger.exception(
            "Trailer download failed for %r (id=%s, tmdb=%s)",
            movie.title, movie.id, movie.tmdb_id,
        )
        movie.status = "error"
        movie.error = str(exc)
        movie.last_search = datetime.utcnow()
        db.commit()
        log_event("trailer", "trailer", f"{movie.title}: Fehler bei der Trailersuche",
                  status="err", detail=str(exc)[:200],
                  tmdb_id=movie.tmdb_id, title=movie.title)
        return False
