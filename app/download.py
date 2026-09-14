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


def _trailer_target(path: str, is_series: bool):
    """Return ``(folder, stem)`` for the ``<stem>-trailer.<ext>`` file.

    Movies get the trailer next to the movie file; series get it in the
    series root folder, named after that folder.
    """
    p = Path(path)
    if is_series:
        return p, p.name
    return p.parent, p.stem


def existing_trailer(path: str, is_series: bool = False):
    """Return the local ``<stem>-trailer.<ext>`` file (next to the movie
    file, or in the series folder), if any."""
    folder, stem = _trailer_target(path, is_series)
    for ext in _VIDEO_EXTS:
        candidate = folder / f"{stem}{_TRAILER_SUFFIX}{ext}"
        if candidate.exists():
            return candidate
    return None


def file_size(path) -> int | None:
    """Size of a file in bytes, or None if it cannot be read."""
    if not path:
        return None
    try:
        return Path(path).stat().st_size
    except OSError:
        return None


def delete_trailer(movie_path=None, trailer_file=None, is_series: bool = False) -> bool:
    """Delete the local trailer file (the recorded ``trailer_file`` and/or
    the ``<stem>-trailer.<ext>``). Returns True if a file was actually
    removed. Never raises.
    """
    candidates = []
    if trailer_file:
        candidates.append(Path(trailer_file))
    if movie_path:
        existing = existing_trailer(movie_path, is_series)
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


def youtube_search_enabled() -> bool:
    """Fallback YouTube search when TMDB lists no trailer. Default on."""
    return os.environ.get(
        "YOUTUBE_SEARCH_FALLBACK", "true"
    ).strip().lower() not in ("0", "false", "no", "off")


def search_trailers(query: str, limit: int = 5, exclude=None):
    """Plain YouTube search (``ytsearch``). Returns a ranked list of
    ``(video_id, title)`` (best first, at most ``limit``) or ``[]``.
    Never raises.

    Ranking prefers titles containing "trailer" and a trailer-ish duration
    over long fan uploads; YouTube's own relevance order is the tie-break.
    Several are returned so the caller can try the next when one turns out
    to be private / region-locked / removed. ``exclude`` is an iterable of
    video ids to drop (e.g. a TMDB pick that already failed).
    """
    skip = set(exclude or ())
    try:
        opts = {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "skip_download": True,
            "extract_flat": True,
            "socket_timeout": 30,
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"ytsearch10:{query}", download=False)

        entries = [
            e
            for e in (info or {}).get("entries", []) or []
            if e and e.get("id") and e["id"] not in skip
        ]
        if not entries:
            return []

        def score(item):
            order, entry = item
            title = (entry.get("title") or "").lower()
            duration = entry.get("duration") or 0
            value = -order  # keep YouTube's relevance order as the base
            if "trailer" in title:
                value += 20
            if "teaser" in title:
                value += 6
            if 15 <= duration <= 360:      # typical trailer length
                value += 12
            elif duration > 1200:          # 20 min+ is not a trailer
                value -= 30
            return value

        ranked = sorted(enumerate(entries), key=score, reverse=True)
        return [
            (e["id"], e.get("title") or query) for _, e in ranked[:limit]
        ]
    except Exception as exc:  # noqa: BLE001 - never break a trailer search
        logger.warning(
            "YouTube search failed (%r): %s", query, _clean_error(exc)
        )
        return []


def download_trailer(youtube_id: str, media_path: str, is_series: bool = False):
    """Download the trailer as ``<stem>-trailer.mkv`` (next to the movie
    file, or in the series root folder) so Jellyfin/Kodi/Plex play it as
    the local trailer.

    Returns ``(path, None)`` on success or ``(None, reason)`` on failure.
    Never raises.
    """
    try:
        folder, stem = _trailer_target(media_path, is_series)

        existing = existing_trailer(media_path, is_series)
        if existing:
            return existing, None

        if not folder.is_dir():
            return None, f"Folder not found: {folder}"
        if not os.access(folder, os.W_OK):
            return None, f"Folder not writable: {folder}"

        max_h = _max_height()
        outtmpl = str(folder / f"{stem}{_TRAILER_SUFFIX}.%(ext)s")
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
        path = existing_trailer(media_path, is_series) or guessed
        if not path.exists():
            return None, "Download produced no file"

        logger.info("Downloaded trailer %s -> %s", youtube_id, path.name)
        return path, None
    except Exception as exc:  # noqa: BLE001 - never break a trailer search
        reason = _clean_error(exc)
        logger.warning("Trailer download failed (%s): %s", youtube_id, reason)
        return None, reason
