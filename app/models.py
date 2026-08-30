from datetime import datetime

from sqlalchemy import Boolean, Column, DateTime, Integer, String, Text

from .database import Base


class Movie(Base):
    __tablename__ = "movies"

    id = Column(Integer, primary_key=True)
    radarr_movie_id = Column(Integer, unique=True, nullable=False, index=True)
    tmdb_id = Column(Integer, nullable=True, index=True)
    title = Column(String, nullable=False)
    year = Column(Integer, nullable=True)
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
    download_error = Column(Text, nullable=True)

    last_search = Column(DateTime, nullable=True)
    error = Column(Text, nullable=True)

    # When Radarr imported the movie file (movieFile.dateAdded) and the
    # movie's release date (digitalRelease / physicalRelease / inCinemas).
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
