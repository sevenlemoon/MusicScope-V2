"""Historical recommendation/live-event mappings retained for existing databases.

No current product route uses these features. Keep table definitions and Alembic
history intact until a separate data migration is explicitly planned.
"""

from datetime import date, datetime, time
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    Time,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, validates

from app.core.database import Base
from app.core.redaction import contains_sensitive_fields
from app.domain.model_base import TimestampMixin


class RecommendationProfile(TimestampMixin, Base):
    __tablename__ = "recommendation_profiles"
    __table_args__ = (UniqueConstraint("user_id", "profile_type", name="uq_user_profile_type"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    profile_type: Mapped[str] = mapped_column(String(32), nullable=False)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    signals: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    window_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    window_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class RecommendationProfileArtist(Base):
    __tablename__ = "recommendation_profile_artists"
    __table_args__ = (
        UniqueConstraint("profile_id", "artist_id", name="uq_profile_artist"),
        Index("ix_profile_artist_affinity", "profile_id", "affinity"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    profile_id: Mapped[UUID] = mapped_column(
        ForeignKey("recommendation_profiles.id", ondelete="CASCADE"), index=True
    )
    artist_id: Mapped[UUID] = mapped_column(ForeignKey("artists.id", ondelete="CASCADE"), index=True)
    affinity: Mapped[float] = mapped_column(Float, nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    distinct_tracks: Mapped[int] = mapped_column(Integer, nullable=False)
    distinct_playlists: Mapped[int] = mapped_column(Integer, nullable=False)
    weighted_memberships: Mapped[float] = mapped_column(Float, nullable=False)
    repeated_memberships: Mapped[int] = mapped_column(Integer, nullable=False)
    represented_albums: Mapped[int] = mapped_column(Integer, nullable=False)
    collaboration_tracks: Mapped[int] = mapped_column(Integer, nullable=False)
    evidence: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)


class RecommendationProfileAlbum(Base):
    __tablename__ = "recommendation_profile_albums"
    __table_args__ = (
        UniqueConstraint("profile_id", "album_id", name="uq_profile_album"),
        Index("ix_profile_album_affinity", "profile_id", "affinity"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    profile_id: Mapped[UUID] = mapped_column(
        ForeignKey("recommendation_profiles.id", ondelete="CASCADE"), index=True
    )
    album_id: Mapped[UUID] = mapped_column(ForeignKey("albums.id", ondelete="CASCADE"), index=True)
    affinity: Mapped[float] = mapped_column(Float, nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    distinct_tracks: Mapped[int] = mapped_column(Integer, nullable=False)
    distinct_playlists: Mapped[int] = mapped_column(Integer, nullable=False)
    weighted_memberships: Mapped[float] = mapped_column(Float, nullable=False)
    artist_affinity: Mapped[float] = mapped_column(Float, nullable=False)
    evidence: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)


class RecommendationRelationship(Base):
    __tablename__ = "recommendation_relationships"
    __table_args__ = (
        UniqueConstraint("profile_id", "source_artist_id", "target_artist_id", name="uq_profile_artist_edge"),
        Index("ix_recommendation_relationship_weight", "profile_id", "weight"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    profile_id: Mapped[UUID] = mapped_column(
        ForeignKey("recommendation_profiles.id", ondelete="CASCADE"), index=True
    )
    source_artist_id: Mapped[UUID] = mapped_column(ForeignKey("artists.id", ondelete="CASCADE"), index=True)
    target_artist_id: Mapped[UUID] = mapped_column(ForeignKey("artists.id", ondelete="CASCADE"), index=True)
    weight: Mapped[float] = mapped_column(Float, nullable=False)
    playlist_count: Mapped[int] = mapped_column(Integer, nullable=False)
    collaboration_count: Mapped[int] = mapped_column(Integer, nullable=False)
    evidence: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)


class RecommendationFeedback(TimestampMixin, Base):
    __tablename__ = "recommendation_feedback"
    __table_args__ = (
        Index(
            "uq_user_recommendation_feedback",
            "user_id",
            "entity_type",
            "identity_key",
            unique=True,
        ),
        CheckConstraint(
            "entity_type IN ('track', 'artist', 'album')",
            name="recommendation_feedback_entity_type",
        ),
        CheckConstraint(
            "feedback_type IN ('LIKE', 'DISLIKE', 'NOT_INTERESTED')",
            name="recommendation_feedback_type",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    track_id: Mapped[UUID | None] = mapped_column(ForeignKey("tracks.id", ondelete="CASCADE"), index=True)
    entity_type: Mapped[str] = mapped_column(String(32), default="track", nullable=False)
    entity_id: Mapped[UUID | None] = mapped_column(index=True)
    provider: Mapped[str | None] = mapped_column(String(32))
    provider_id: Mapped[str | None] = mapped_column(String(200))
    identity_key: Mapped[str] = mapped_column(String(280), nullable=False)
    strategy: Mapped[str] = mapped_column(String(40), nullable=False)
    feedback_type: Mapped[str] = mapped_column(String(32), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(80))
    context: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)


class RecommendationCandidate(TimestampMixin, Base):
    __tablename__ = "recommendation_candidates"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "category", "identity_key", name="uq_user_candidate_category_identity"
        ),
        Index("ix_recommendation_candidate_pool", "user_id", "category", "score"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    profile_id: Mapped[UUID] = mapped_column(
        ForeignKey("recommendation_profiles.id", ondelete="CASCADE"), index=True
    )
    category: Mapped[str] = mapped_column(String(40), nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(32), nullable=False)
    canonical_entity_id: Mapped[UUID | None] = mapped_column(index=True)
    provider: Mapped[str | None] = mapped_column(String(32))
    provider_id: Mapped[str | None] = mapped_column(String(200))
    identity_key: Mapped[str] = mapped_column(String(280), nullable=False)
    score: Mapped[float] = mapped_column(Float, nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    strategy: Mapped[str] = mapped_column(String(48), nullable=False)
    seed_key: Mapped[str | None] = mapped_column(String(280))
    distance: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    generated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    @validates("payload")
    def validate_candidate_payload(self, _key: str, value: dict[str, Any]) -> dict[str, Any]:
        if contains_sensitive_fields(value):
            raise ValueError("Recommendation candidates cannot contain provider secrets.")
        return value


class RecommendationCandidateRefresh(TimestampMixin, Base):
    __tablename__ = "recommendation_candidate_refreshes"
    __table_args__ = (
        UniqueConstraint("user_id", "provider", name="uq_user_candidate_refresh_provider"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    generated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    candidate_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    request_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    failure_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    safe_error_code: Mapped[str | None] = mapped_column(String(80))


class ConcertEvent(TimestampMixin, Base):
    __tablename__ = "concert_events"
    __table_args__ = (
        Index("ix_concert_events_artist_date", "artist_id", "start_date"),
        Index("ix_concert_events_location_date", "country", "city", "start_date"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    artist_id: Mapped[UUID | None] = mapped_column(ForeignKey("artists.id", ondelete="SET NULL"))
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    primary_artist_name: Mapped[str | None] = mapped_column(String(300))
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    start_time: Mapped[time | None] = mapped_column(Time)
    timezone: Mapped[str | None] = mapped_column(String(100))
    venue_name: Mapped[str | None] = mapped_column(String(300))
    venue_address: Mapped[str | None] = mapped_column(String(500))
    city: Mapped[str | None] = mapped_column(String(160))
    region: Mapped[str | None] = mapped_column(String(160))
    country: Mapped[str | None] = mapped_column(String(120))
    latitude: Mapped[float | None] = mapped_column(Float)
    longitude: Mapped[float | None] = mapped_column(Float)
    artwork_url: Mapped[str | None] = mapped_column(String(1000))
    event_url: Mapped[str] = mapped_column(String(1000), nullable=False)
    ticket_url: Mapped[str | None] = mapped_column(String(1000))
    status: Mapped[str | None] = mapped_column(String(40))
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_refreshed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    source_metadata: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)


class ConcertEventSource(TimestampMixin, Base):
    __tablename__ = "concert_event_sources"
    __table_args__ = (
        UniqueConstraint("provider", "provider_event_id", name="uq_concert_source_provider_event"),
        Index("ix_concert_event_sources_event", "event_id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    event_id: Mapped[UUID] = mapped_column(
        ForeignKey("concert_events.id", ondelete="CASCADE"), index=True
    )
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    provider_event_id: Mapped[str] = mapped_column(String(200), nullable=False)
    event_url: Mapped[str] = mapped_column(String(1000), nullable=False)
    ticket_url: Mapped[str | None] = mapped_column(String(1000))
    status: Mapped[str | None] = mapped_column(String(40))
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_refreshed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    source_payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)


class ConcertPerformer(Base):
    __tablename__ = "concert_performers"
    __table_args__ = (
        UniqueConstraint("event_id", "position", name="uq_concert_performer_position"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    event_id: Mapped[UUID] = mapped_column(
        ForeignKey("concert_events.id", ondelete="CASCADE"), index=True
    )
    artist_id: Mapped[UUID | None] = mapped_column(ForeignKey("artists.id", ondelete="SET NULL"))
    name: Mapped[str] = mapped_column(String(300), nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    provider_identities: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)


class LiveRecommendation(TimestampMixin, Base):
    __tablename__ = "live_recommendations"
    __table_args__ = (
        UniqueConstraint("user_id", "event_id", name="uq_user_live_event"),
        Index("ix_live_recommendation_rank", "user_id", "rank"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    event_id: Mapped[UUID] = mapped_column(
        ForeignKey("concert_events.id", ondelete="CASCADE"), index=True
    )
    artist_id: Mapped[UUID | None] = mapped_column(ForeignKey("artists.id", ondelete="SET NULL"))
    rank: Mapped[int] = mapped_column(Integer, nullable=False)
    score: Mapped[float] = mapped_column(Float, nullable=False)
    evidence: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    generated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class UserLivePreference(TimestampMixin, Base):
    __tablename__ = "user_live_preferences"
    __table_args__ = (
        UniqueConstraint("user_id", name="user_live_preferences_user_id_key"),
        Index("ix_user_live_preferences_user_id", "user_id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE")
    )
    country: Mapped[str | None] = mapped_column(String(2))
    city: Mapped[str | None] = mapped_column(String(160))


class LiveSearchCache(TimestampMixin, Base):
    __tablename__ = "live_search_cache"
    __table_args__ = (
        UniqueConstraint("cache_key", name="live_search_cache_cache_key_key"),
        Index("ix_live_search_cache_cache_key", "cache_key"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    cache_key: Mapped[str] = mapped_column(String(64), nullable=False)
    query: Mapped[str] = mapped_column(String(300), nullable=False)
    status: Mapped[str] = mapped_column(String(40), nullable=False)
    match_payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    provider_states: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    event_ids: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    generated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ArtistSearchAlias(TimestampMixin, Base):
    __tablename__ = "artist_search_aliases"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "normalized_alias", "canonical_name", name="uq_artist_search_alias"
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    user_id: Mapped[UUID | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    artist_id: Mapped[UUID | None] = mapped_column(ForeignKey("artists.id", ondelete="CASCADE"), index=True)
    alias: Mapped[str] = mapped_column(String(300), nullable=False)
    normalized_alias: Mapped[str] = mapped_column(String(300), nullable=False, index=True)
    canonical_name: Mapped[str] = mapped_column(String(300), nullable=False)
    source: Mapped[str] = mapped_column(String(40), nullable=False)
    verified: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class MusicMemory(TimestampMixin, Base):
    __tablename__ = "music_memories"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    target_type: Mapped[str] = mapped_column(String(32), nullable=False)
    target_id: Mapped[UUID] = mapped_column(nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
