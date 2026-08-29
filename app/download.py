import logging
import os
import re
from pathlib import Path

import yt_dlp

logger = logging.getLogger("app.download")

_TRAILER_SUFFIX = "-trailer"
_VIDEO_EXTS = (".mp4", ".mkv", ".webm", ".mov")
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def download_enabled() -> bool:
    return os.environ.get("DOWNLOAD_TRAILERS", "true").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
        "",
    )


def _max_height() -> int:
    try:
        return int(os.environ.get("TRAILER_MAX_HEIGHT", "1080"))
    except ValueError:
        return 1080


def _clean_error(exc: Exception) -> str:
    """Turn a yt-dlp error into one short readable line."""
    text = _ANSI.sub("", str(exc)).strip()
    text = text.replace("ERROR: ", "")
    first = text.splitlines()[0] if text else exc.__class__.__name__
    return first[:200]


def existing_trailer(movie_path: str):
    """Return the local ``<name>-trailer.<ext>`` file next to the movie, if any."""
    movie = Path(movie_path)
    for ext in _VIDEO_EXTS:
        candidate = movie.with_name(f"{movie.stem}{_TRAILER_SUFFIX}{ext}")
        if candidate.exists():
            return candidate
    return None


def delete_trailer(movie_path=None, trailer_file=None) -> bool:
    """Delete the local trailer file (the recorded ``trailer_file`` and/or
    the ``<name>-trailer.<ext>`` next to the movie). Returns True if a file
    was actually removed. Never raises.
    """
    candidates = []
    if trailer_file:
        candidates.append(Path(trailer_file))
    if movie_path:
        existing = existing_trailer(movie_path)
        if existing:
            candidates.append(existing)

    removed = False
    seen = set()
    for path in candidates:
        if path in seen:
            continue
        seen.add(path)
        try:
            if path.exists():
                path.unlink()
                removed = True
                logger.info("Deleted trailer file %s", path)
        except OSError as exc:
            logger.warning("Could not delete trailer file %s: %s", path, exc)
    return removed


def download_trailer(youtube_id: str, movie_path: str):
    """Download the trailer as ``<movie stem>-trailer.mkv`` next to the movie
    so Jellyfin/Kodi/Plex play it as the local trailer.

    Returns ``(path, None)`` on success or ``(None, reason)`` on failure.
    Never raises.
    """
    try:
        movie = Path(movie_path)
        folder = movie.parent

        existing = existing_trailer(movie_path)
        if existing:
            return existing, None

        if not folder.is_dir():
            return None, f"Folder not found: {folder}"
        if not os.access(folder, os.W_OK):
            return None, f"Folder not writable: {folder}"

        max_h = _max_height()
        outtmpl = str(folder / f"{movie.stem}{_TRAILER_SUFFIX}.%(ext)s")
        opts = {
            # best quality up to max height; H.264/AAC preferred when it is
            # available at that height, otherwise VP9/AV1 (YouTube only
            # offers avc1 up to 720p for many videos). Muxed into MKV so
            # any codec combination is a valid file.
            "format": (
                f"bestvideo[height<={max_h}][vcodec^=avc1]+bestaudio[acodec^=mp4a]/"
                f"bestvideo[height<={max_h}]+bestaudio/"
                f"best[height<={max_h}]/best"
            ),
            "merge_output_format": "mkv",
            "outtmpl": outtmpl,
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "retries": 3,
            "socket_timeout": 30,
        }
        url = f"https://www.youtube.com/watch?v={youtube_id}"
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
            guessed = Path(ydl.prepare_filename(info))

        # the muxed file's real extension may differ from prepare_filename()
        path = existing_trailer(movie_path) or guessed
        if not path.exists():
            return None, "Download produced no file"

        logger.info("Downloaded trailer %s -> %s", youtube_id, path.name)
        return path, None
    except Exception as exc:  # noqa: BLE001 - never break a trailer search
        reason = _clean_error(exc)
        logger.warning("Trailer download failed (%s): %s", youtube_id, reason)
        return None, reason
