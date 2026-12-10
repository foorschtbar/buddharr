from datetime import datetime

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Integer,
    String,
    Text,
    UniqueConstraint,
)

from .database import Base


class Movie(Base):
    """A tracked title. ``kind`` is ``movie`` (Radarr) or ``series``
    (Sonarr); the table keeps the historical name for backwards
    compatibility with existing databases."""

    __tablename__ = "movies"
    __table_args__ = (
        UniqueConstraint("kind", "arr_id", name="uq_movies_kind_arr_id"),
    )

    id = Column(Integer, primary_key=True)
    # "movie" (Radarr) or "series" (Sonarr).
    kind = Column(String, nullable=False, default="movie", index=True)
    # The Radarr movie id or the Sonarr series id (unique within a kind).
    arr_id = Column(Integer, nullable=False, index=True)
    tmdb_id = Column(Integer, nullable=True, index=True)
    # The TVDB id Sonarr uses for a series (null for movies).
    tvdb_id = Column(Integer, nullable=True, index=True)
    title = Column(String, nullable=False)
    year = Column(Integer, nullable=True)
    # For movies: the movie file. For series: the series root folder.
    movie_path = Column(Text, nullable=True)
    nfo_path = Column(Text, nullable=True)

    status = Column(String, nullable=False, default="pending", index=True)
    youtube_id = Column(String, nullable=True)
    youtube_name = Column(Text, nullable=True)
    youtube_url = Column(Text, nullable=True)
    language = Column(String, nullable=True)
    official = Column(Boolean, nullable=True)
    # "tmdb" (a trailer TMDB listed) or "youtube-search" (fallback: picked
    # from a plain YouTube search for "<title> <language> trailer").
    trailer_source = Column(String, nullable=True)
    trailer_file = Column(Text, nullable=True)
    # Size of the downloaded trailer file in bytes.
    trailer_size = Column(Integer, nullable=True)
    download_error = Column(Text, nullable=True)

    last_search = Column(DateTime, nullable=True)
    error = Column(Text, nullable=True)

    # Jellyfin watch state for the configured user (maintained by the
    # Housekeeper poller; NULL = never seen / feature off).
    jf_item_id = Column(String, nullable=True)
    jf_played = Column(Boolean, nullable=True)
    jf_last_played = Column(DateTime, nullable=True)

    # When the *arr imported it (movieFile.dateAdded / series.added) and
    # the release date (digitalRelease / physicalRelease / firstAired).
    radarr_file_added = Column(DateTime, nullable=True, index=True)
    release_date = Column(DateTime, nullable=True, index=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(
        DateTime,
        default=datetime.utcnow,
        onupdate=datetime.utcnow,
        nullable=False,
    )


class Meta(Base):
    """Small key/value store for service-wide state (e.g. last Radarr sync)."""

    __tablename__ = "meta"

    key = Column(String, primary_key=True)
    value = Column(Text, nullable=True)


class WatchEvent(Base):
    """One Housekeeper cycle: a movie was marked watched in Jellyfin.

    It is deliberately a copy of the movie's identity (no foreign key to
    ``movies``): Radarr's MovieDelete webhook removes the ``movies`` row,
    but a rating still waiting for a Letterboxd retry must survive that.

    ``state``: grace -> due -> asked_rating -> asked_date -> asked_stars ->
    asked_extras -> asked_delete -> confirm_delete -> kept | deleted, or cancelled (reset to unwatched
    during the grace period).
    """

    __tablename__ = "watch_events"

    id = Column(Integer, primary_key=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(
        DateTime,
        default=datetime.utcnow,
        onupdate=datetime.utcnow,
        nullable=False,
    )

    movie_id = Column(Integer, nullable=True)
    arr_id = Column(Integer, nullable=True)
    tmdb_id = Column(Integer, nullable=True, index=True)
    title = Column(String, nullable=False)
    year = Column(Integer, nullable=True)
    jellyfin_item_id = Column(String, nullable=True)
    jellyfin_path = Column(Text, nullable=True)

    # When the watched state was noticed (the diary date for Letterboxd)
    # and when the grace period ends.
    watched_at = Column(DateTime, nullable=False)
    due_at = Column(DateTime, nullable=False)
    jf_last_played = Column(DateTime, nullable=True)

    state = Column(String, nullable=False, default="grace", index=True)
    # Half stars: 1..10 (0.5..5.0). NULL = skipped / not rated yet.
    rating = Column(Integer, nullable=True)

    tg_chat_id = Column(String, nullable=True)
    # Final text of the Telegram message without the Letterboxd line, so that
    # line can be updated once the diary entry is sent (or has failed).
    tg_text = Column(Text, nullable=True)
    tg_message_id = Column(Integer, nullable=True)

    # none | pending | sent | failed | skipped
    lb_status = Column(String, nullable=False, default="none")
    # "Just watched": mark as watched on Letterboxd without a diary date
    # (``watched_at`` then only says when the cycle was made).
    lb_no_date = Column(Boolean, nullable=True)
    # Diary date picked by the user instead of ``watched_at``.
    lb_date = Column(DateTime, nullable=True)
    # What was chosen in Telegram: "rate", "watched" or "delete".
    tg_path = Column(String, nullable=True)
    lb_attempts = Column(Integer, nullable=False, default=0)
    lb_next_try = Column(DateTime, nullable=True)
    lb_error = Column(Text, nullable=True)
    lb_film_id = Column(String, nullable=True)
    lb_rewatch = Column(Boolean, nullable=True)
    # Optional extras for the Letterboxd entry: like (heart), review text,
    # comma-separated tags.
    lb_like = Column(Boolean, nullable=True)
    lb_review = Column(Text, nullable=True)
    lb_tags = Column(Text, nullable=True)


class EventLog(Base):
    """Shared logbook for the Trailer and Housekeeper features.

    ``detail`` is a technical one-liner (e.g. ``POST /log-entries -> 429``).
    It must never contain tokens, passwords or API keys.
    """

    __tablename__ = "event_log"

    id = Column(Integer, primary_key=True)
    ts = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)
    # trailer | housekeeper
    feature = Column(String, nullable=False, index=True)
    # letterboxd | telegram | jellyfin | radarr | trailer
    source = Column(String, nullable=False, index=True)
    # ok | warn | err
    status = Column(String, nullable=False, default="ok")
    tmdb_id = Column(Integer, nullable=True)
    title = Column(String, nullable=True)
    text = Column(Text, nullable=False)
    detail = Column(Text, nullable=True)
