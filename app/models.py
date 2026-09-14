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
