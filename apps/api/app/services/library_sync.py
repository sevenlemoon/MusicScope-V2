import asyncio
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from threading import Lock
from time import perf_counter
from typing import ClassVar, TypeVar
from uuid import UUID

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.secrets import ProviderSecretCipher
from app.domain.enums import ConnectionStatus, EntityType, SyncStatus
from app.domain.models import (
    Album,
    AlbumArtist,
    Artist,
    ExternalIdentity,
    MusicConnection,
    Playlist,
    PlaylistTrack,
    SavedAlbum,
    SyncState,
    Track,
    TrackArtist,
    utc_now,
)
from app.providers.errors import (
    ProviderAuthenticationExpired,
    ProviderError,
    ProviderTemporarilyUnavailable,
)
from app.providers.netease import NetEaseProvider
from app.providers.types import ProviderAlbum, ProviderArtist, ProviderPlaylist, ProviderTrack
from app.services.identity_resolution import bind_external_identity
from app.services.music_connections import MusicConnectionService

T = TypeVar("T")


def unique_in_order(values: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(value for value in values if value))


def batched(values: Sequence[T], size: int) -> Iterator[Sequence[T]]:
    if size < 1:
        raise ValueError("Batch size must be positive")
    for start in range(0, len(values), size):
        yield values[start : start + size]


@dataclass(frozen=True)
class SyncResult:
    status: str
    playlists: int
    track_memberships: int
    tracks: int
    artists: int
    albums: int
    artwork_count: int
    timings_ms: dict[str, int]
    partial_failures: int


class SyncAlreadyRunning(RuntimeError):
    """A refresh already owns this account in the single API process."""


class SyncConnectionChanged(RuntimeError):
    """The user disconnected the account while remote data was being fetched."""


class LibrarySyncService:
    # The desktop starts one API process. Never hold a database transaction while
    # waiting for the provider; a short process guard also covers album-only sync.
    _active: ClassVar[set[UUID]] = set()
    _active_lock: ClassVar[Lock] = Lock()
    _progress: ClassVar[dict[str, dict[str, object]]] = {}

    def __init__(
        self,
        session: Session,
        *,
        provider_factory: Callable[[str], NetEaseProvider] | None = None,
        cipher: ProviderSecretCipher | None = None,
        batch_size: int | None = None,
        concurrency: int | None = None,
    ) -> None:
        self.session = session
        self.settings = get_settings()
        self.provider_factory = provider_factory or (lambda cookie: NetEaseProvider(session_cookie=cookie))
        self.cipher = cipher
        self.batch_size = batch_size or self.settings.netease_song_batch_size
        self.concurrency = concurrency or self.settings.netease_song_concurrency
        self._identity_cache: dict[
            tuple[EntityType, str], Album | Artist | Playlist | Track
        ] = {}
        self._album_artist_cache: dict[UUID, set[UUID]] = {}
        self._track_artist_cache: dict[UUID, list[UUID]] = {}

    @classmethod
    def active_progress(cls, connection_id: str) -> dict[str, object] | None:
        return cls._progress.get(connection_id)

    def _publish_progress(
        self,
        connection: MusicConnection,
        state: SyncState,
        *,
        safe_error: str | None = None,
    ) -> None:
        public_status = {
            SyncStatus.PENDING.value: "READY",
            SyncStatus.RUNNING.value: "SYNCING",
            SyncStatus.COMPLETED.value: "SYNCED",
        }.get(state.status, state.status)
        self._progress[str(connection.id)] = {
            "status": public_status,
            "processed_items": state.processed_items,
            "total_items": state.total_items,
            "checkpoint": dict(state.checkpoint),
            "safe_error": safe_error,
        }

    def _prepare_caches(self) -> None:
        for entity_type, model in (
            (EntityType.ALBUM, Album),
            (EntityType.ARTIST, Artist),
            (EntityType.PLAYLIST, Playlist),
            (EntityType.TRACK, Track),
        ):
            rows = self.session.execute(
                select(ExternalIdentity.provider_id, model)
                .join(model, model.id == ExternalIdentity.entity_id)
                .where(
                    ExternalIdentity.provider == "netease",
                    ExternalIdentity.entity_type == entity_type.value,
                )
            )
            for provider_id, entity in rows:
                self._identity_cache[(entity_type, provider_id)] = entity
        for album_id, artist_id in self.session.execute(
            select(AlbumArtist.album_id, AlbumArtist.artist_id)
        ):
            self._album_artist_cache.setdefault(album_id, set()).add(artist_id)
        for track_id, artist_id in self.session.execute(
            select(TrackArtist.track_id, TrackArtist.artist_id).order_by(
                TrackArtist.track_id, TrackArtist.position
            )
        ):
            self._track_artist_cache.setdefault(track_id, []).append(artist_id)

    def _sync_state(self, connection: MusicConnection) -> SyncState:
        state = self.session.scalar(
            select(SyncState).where(SyncState.connection_id == connection.id, SyncState.scope == "library")
        )
        if state is None:
            state = SyncState(connection_id=connection.id, scope="library")
            self.session.add(state)
            self.session.flush()
        return state

    @classmethod
    def _claim(cls, connection_id: UUID) -> None:
        with cls._active_lock:
            if connection_id in cls._active:
                raise SyncAlreadyRunning("This account is already synchronizing.")
            cls._active.add(connection_id)

    @classmethod
    def _release(cls, connection_id: UUID) -> None:
        with cls._active_lock:
            cls._active.discard(connection_id)
        cls._progress.pop(str(connection_id), None)

    def _connected(self, connection_id: UUID) -> MusicConnection:
        self.session.expire_all()
        connection = self.session.scalar(
            select(MusicConnection).where(MusicConnection.id == connection_id).with_for_update()
        )
        if connection is None or connection.status != ConnectionStatus.CONNECTED.value:
            raise SyncConnectionChanged("The account was disconnected during synchronization.")
        return connection

    async def sync(self, connection: MusicConnection) -> SyncResult:
        """Fetch without DB locks, then atomically reconcile the successful snapshot.

        This operation owns its transaction boundaries, including persisted failure
        state. The caller must not bundle unrelated pending writes into this session.
        """
        connection_id = connection.id
        self._claim(connection_id)
        try:
            return await self._sync(connection, connection_id)
        finally:
            self._release(connection_id)

    async def _sync(self, connection: MusicConnection, connection_id: UUID) -> SyncResult:
        total_started = perf_counter()
        timings: dict[str, int] = {}
        partial_failures = 0
        try:
            cookie = MusicConnectionService(self.session, cipher=self.cipher).decrypt_session(connection)
            provider = self.provider_factory(cookie)
            state = self._sync_state(connection)
            state.status = SyncStatus.RUNNING.value
            state.processed_items = 0
            state.total_items = None
            state.last_error_code = None
            state.last_error_message = None
            state.started_at = utc_now()
            state.completed_at = None
            state.checkpoint = {"stage": "playlists", "playlists_processed": 0}
            self._publish_progress(connection, state)
            self.session.commit()
            # Use plain values for live progress: accessing expired ORM objects
            # after commit would silently reopen a transaction during network I/O.
            progress = self._progress[str(connection_id)]

            started = perf_counter()
            playlists: list[ProviderPlaylist] = []
            cursor: str | None = None
            seen_cursors: set[str] = set()
            expected_playlists: int | None = None
            for _ in range(100):
                page = await provider.list_playlists(cursor)
                playlists.extend(page.items)
                if page.total is not None:
                    expected_playlists = max(expected_playlists or 0, page.total)
                cursor = page.next_cursor
                if cursor is None:
                    break
                if cursor in seen_cursors:
                    raise ProviderTemporarilyUnavailable("Playlist pagination did not advance.")
                seen_cursors.add(cursor)
            else:
                raise ProviderTemporarilyUnavailable("Playlist pagination exceeded its limit.")
            playlists = list({item.provider_id: item for item in playlists}.values())
            playlist_list_complete = expected_playlists is None or len(playlists) >= expected_playlists
            if not playlist_list_complete:
                partial_failures += 1
            timings["playlist_retrieval"] = round((perf_counter() - started) * 1000)

            started = perf_counter()
            track_ids_by_playlist: dict[str, list[str]] = {}
            complete_playlists: set[str] = set()
            all_track_ids: list[str] = []
            for index, playlist in enumerate(playlists, start=1):
                try:
                    page = await provider.list_playlist_track_ids(playlist.provider_id)
                    track_ids_by_playlist[playlist.provider_id] = page.items
                    all_track_ids.extend(page.items)
                    if page.next_cursor is None and (page.total is None or len(page.items) >= page.total):
                        complete_playlists.add(playlist.provider_id)
                    else:
                        partial_failures += 1
                except ProviderAuthenticationExpired:
                    raise
                except ProviderError:
                    partial_failures += 1
                progress["checkpoint"] = {
                    "stage": "track_ids",
                    "playlists_processed": index,
                    "playlists_total": len(playlists),
                    "track_memberships_found": len(all_track_ids),
                }
            timings["track_id_retrieval"] = round((perf_counter() - started) * 1000)

            unique_track_ids = unique_in_order(all_track_ids)
            progress["total_items"] = len(unique_track_ids)
            progress["checkpoint"] = {
                "stage": "song_details", "tracks_processed": 0, "tracks_total": len(unique_track_ids),
            }
            started = perf_counter()
            semaphore = asyncio.Semaphore(self.concurrency)

            async def fetch_batch(ids: list[str]) -> list[ProviderTrack]:
                async with semaphore:
                    return await provider.get_tracks(ids)

            tasks = [
                asyncio.create_task(fetch_batch(list(ids)))
                for ids in batched(unique_track_ids, self.batch_size)
            ]
            provider_tracks: list[ProviderTrack] = []
            try:
                for completed in asyncio.as_completed(tasks):
                    try:
                        tracks = await completed
                    except ProviderAuthenticationExpired:
                        raise
                    except ProviderError:
                        partial_failures += 1
                        continue
                    provider_tracks.extend(tracks)
                    progress["processed_items"] = len(provider_tracks)
                    progress["checkpoint"] = {
                        "stage": "song_details",
                        "tracks_processed": len(provider_tracks),
                        "tracks_total": len(unique_track_ids),
                    }
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            timings["song_detail_retrieval"] = round((perf_counter() - started) * 1000)

            collected_started = perf_counter()
            collected: list[ProviderAlbum] | None = None
            try:
                collected = await self._fetch_collected_albums(provider)
            except ProviderAuthenticationExpired:
                raise
            except ProviderError:
                # An unavailable provider list must not erase a prior snapshot.
                partial_failures += 1
            timings["collected_album_retrieval"] = round((perf_counter() - collected_started) * 1000)

            # No await from here to commit: account changes are checked against
            # current DB state, and all snapshot writes succeed or roll back together.
            started = perf_counter()
            connection = self._connected(connection_id)
            state = self._sync_state(connection)
            self._identity_cache.clear()
            self._album_artist_cache.clear()
            self._track_artist_cache.clear()
            self._prepare_caches()
            canonical_playlists = {
                item.provider_id: self._upsert_playlist(connection, item) for item in playlists
            }
            canonical_tracks: dict[str, Track] = {}
            for index, provider_track in enumerate(provider_tracks, start=1):
                canonical_tracks[provider_track.provider_id] = self._upsert_track(provider_track)
                if index % 100 == 0 or index == len(provider_tracks):
                    progress["checkpoint"] = {
                        "stage": "database_reconciliation",
                        "tracks_processed": index,
                        "tracks_total": len(provider_tracks),
                    }
            self.session.flush()
            for provider_playlist_id, provider_track_ids in track_ids_by_playlist.items():
                playlist = canonical_playlists[provider_playlist_id]
                resolved_ids = [
                    canonical_tracks[provider_id].id
                    for provider_id in provider_track_ids
                    if provider_id in canonical_tracks
                ]
                is_complete = provider_playlist_id in complete_playlists and len(resolved_ids) == len(
                    provider_track_ids
                )
                self._reconcile_playlist(playlist, resolved_ids, complete=is_complete)
                if not is_complete:
                    partial_failures += 1
            if playlist_list_complete:
                self._reconcile_owned_playlists(connection, {p.id for p in canonical_playlists.values()})
            if collected is not None:
                album_ids = {self._upsert_album(album).id for album in collected}
                self.session.flush()
                self._reconcile_saved_albums(connection, album_ids)

            connection.last_sync_at = utc_now()
            timings["database_reconciliation"] = round((perf_counter() - started) * 1000)
            timings["total"] = round((perf_counter() - total_started) * 1000)
            state.status = SyncStatus.PARTIAL.value if partial_failures else SyncStatus.COMPLETED.value
            state.processed_items = len(provider_tracks)
            state.total_items = len(unique_track_ids)
            state.completed_at = utc_now()
            state.checkpoint = {
                "stage": "complete",
                "playlists_processed": len(playlists),
                "playlists_total": len(playlists),
                "tracks_processed": len(provider_tracks),
                "tracks_total": len(unique_track_ids),
                "track_memberships": len(all_track_ids),
                "timings_ms": timings,
                "partial_failures": partial_failures,
            }
            self.session.flush()
            result = self._result(connection, state, timings, partial_failures)
            self.session.commit()
            return result
        except (Exception, asyncio.CancelledError) as exc:
            self.session.rollback()
            connection = self.session.get(MusicConnection, connection_id)
            if connection is not None:
                state = self._sync_state(connection)
                expired = isinstance(exc, ProviderAuthenticationExpired)
                # A delayed provider error must never undo a user's disconnect.
                if expired:
                    self.session.execute(
                        update(MusicConnection).where(
                            MusicConnection.id == connection_id,
                            MusicConnection.status == ConnectionStatus.CONNECTED.value,
                        ).values(status=ConnectionStatus.EXPIRED.value)
                    )
                state.status = SyncStatus.SESSION_EXPIRED.value if expired else SyncStatus.FAILED.value
                state.completed_at = utc_now()
                state.last_error_code = "provider_session_expired" if expired else "sync_failed"
                state.last_error_message = (
                    "Reconnect NetEase Cloud Music to continue synchronization." if expired else
                    "Library synchronization failed safely. Existing data was preserved."
                )
                self.session.commit()
            raise

    def _reconcile_owned_playlists(self, connection: MusicConnection, playlist_ids: set[UUID]) -> None:
        # Keep canonical playlists, identities and tracks available to historical
        # studio results; only remove this account's stale library membership.
        statement = update(Playlist).where(Playlist.owner_connection_id == connection.id)
        if playlist_ids:
            statement = statement.where(Playlist.id.not_in(playlist_ids))
        self.session.execute(statement.values(owner_connection_id=None))

    def _upsert_playlist(self, connection: MusicConnection, item: ProviderPlaylist) -> Playlist:
        cache_key = (EntityType.PLAYLIST, item.provider_id)
        entity = self._identity_cache.get(cache_key)
        if entity is None:
            entity = Playlist(name=item.name, owner_connection_id=connection.id)
            self.session.add(entity)
            self.session.flush()
            bind_external_identity(
                self.session,
                provider="netease",
                entity_type=EntityType.PLAYLIST,
                provider_id=item.provider_id,
                entity=entity,
                source_payload={"provider_update_time": item.metadata.get("provider_update_time")},
            )
            self._identity_cache[cache_key] = entity
        if not isinstance(entity, Playlist):
            raise RuntimeError("Playlist identity resolved to the wrong canonical type.")
        entity.owner_connection_id = connection.id
        entity.name = item.name
        entity.description = item.metadata.get("description") or None
        entity.artwork_url = item.artwork_url
        entity.track_count = item.track_count
        entity.metadata_json = dict(item.metadata)
        return entity

    def _upsert_artist(self, item: ProviderArtist) -> Artist:
        cache_key = (EntityType.ARTIST, item.provider_id)
        entity = self._identity_cache.get(cache_key)
        if entity is None:
            entity = Artist(name=item.name)
            self.session.add(entity)
            self.session.flush()
            bind_external_identity(
                self.session,
                provider="netease",
                entity_type=EntityType.ARTIST,
                provider_id=item.provider_id,
                entity=entity,
            )
            self._identity_cache[cache_key] = entity
        if not isinstance(entity, Artist):
            raise RuntimeError("Artist identity resolved to the wrong canonical type.")
        entity.name = item.name
        if item.artwork_url:
            entity.artwork_url = item.artwork_url
        return entity

    def _upsert_album(self, item: ProviderAlbum) -> Album:
        cache_key = (EntityType.ALBUM, item.provider_id)
        entity = self._identity_cache.get(cache_key)
        if entity is None:
            entity = Album(title=item.title)
            self.session.add(entity)
            self.session.flush()
            bind_external_identity(
                self.session,
                provider="netease",
                entity_type=EntityType.ALBUM,
                provider_id=item.provider_id,
                entity=entity,
            )
            self._identity_cache[cache_key] = entity
        if not isinstance(entity, Album):
            raise RuntimeError("Album identity resolved to the wrong canonical type.")
        entity.title = item.title
        entity.artwork_url = item.artwork_url
        existing_artists = self._album_artist_cache.setdefault(entity.id, set())
        for artist in item.artists:
            canonical_artist = self._upsert_artist(artist)
            if canonical_artist.id not in existing_artists:
                self.session.add(
                    AlbumArtist(
                        album_id=entity.id,
                        artist_id=canonical_artist.id,
                        position=len(existing_artists),
                    )
                )
                existing_artists.add(canonical_artist.id)
        return entity

    def _reconcile_saved_albums(self, connection: MusicConnection, album_ids: set[UUID]) -> None:
        existing = set(
            self.session.scalars(
                select(SavedAlbum.album_id).where(SavedAlbum.connection_id == connection.id)
            )
        )
        removed = existing - album_ids
        if removed:
            self.session.execute(
                delete(SavedAlbum).where(
                    SavedAlbum.connection_id == connection.id,
                    SavedAlbum.album_id.in_(removed),
                )
            )
        for album_id in album_ids - existing:
            self.session.add(SavedAlbum(connection_id=connection.id, album_id=album_id))

    async def _fetch_collected_albums(self, provider: NetEaseProvider) -> list[ProviderAlbum]:
        collected: list[ProviderAlbum] = []
        cursor = None
        expected: int | None = None
        seen_cursors: set[str] = set()
        for _ in range(100):
            page = await provider.list_collected_albums(cursor)
            collected.extend(page.items)
            if page.total is not None:
                expected = max(expected or 0, page.total)
            cursor = page.next_cursor
            if cursor is None:
                break
            if cursor in seen_cursors:
                raise ProviderTemporarilyUnavailable("Collected album pagination did not advance.")
            seen_cursors.add(cursor)
        else:
            raise ProviderTemporarilyUnavailable("Collected album pagination exceeded its limit.")
        collected = list({album.provider_id: album for album in collected}.values())
        if expected is not None and len(collected) < expected:
            raise ProviderTemporarilyUnavailable("Collected album list is incomplete.")
        return collected

    async def sync_collected_albums_only(self, connection: MusicConnection) -> int:
        connection_id = connection.id
        self._claim(connection_id)
        try:
            cookie = MusicConnectionService(self.session, cipher=self.cipher).decrypt_session(connection)
            provider = self.provider_factory(cookie)
            self.session.commit()
            collected = await self._fetch_collected_albums(provider)
            connection = self._connected(connection_id)
            self._identity_cache.clear()
            self._album_artist_cache.clear()
            self._track_artist_cache.clear()
            self._prepare_caches()
            album_ids = {self._upsert_album(album).id for album in collected}
            self.session.flush()
            self._reconcile_saved_albums(connection, album_ids)
            self.session.commit()
            return len(album_ids)
        except (Exception, asyncio.CancelledError):
            self.session.rollback()
            raise
        finally:
            self._release(connection_id)

    def _upsert_track(self, item: ProviderTrack) -> Track:
        provider_artists = {artist.provider_id: artist for artist in item.artists}
        artists = [self._upsert_artist(artist) for artist in provider_artists.values()]
        album = self._upsert_album(item.album) if item.album else None
        cache_key = (EntityType.TRACK, item.provider_id)
        entity = self._identity_cache.get(cache_key)
        if entity is None:
            entity = Track(title=item.title)
            self.session.add(entity)
            self.session.flush()
            bind_external_identity(
                self.session,
                provider="netease",
                entity_type=EntityType.TRACK,
                provider_id=item.provider_id,
                entity=entity,
            )
            self._identity_cache[cache_key] = entity
        if not isinstance(entity, Track):
            raise RuntimeError("Track identity resolved to the wrong canonical type.")
        entity.title = item.title
        entity.duration_ms = item.duration_ms
        entity.album_id = album.id if album else None
        entity.artwork_url = item.artwork_url or (album.artwork_url if album else None)
        artist_ids = [artist.id for artist in artists]
        if self._track_artist_cache.get(entity.id, []) != artist_ids:
            self.session.execute(delete(TrackArtist).where(TrackArtist.track_id == entity.id))
            for position, artist in enumerate(artists):
                self.session.add(TrackArtist(track_id=entity.id, artist_id=artist.id, position=position))
            self._track_artist_cache[entity.id] = artist_ids
        if album:
            existing_album_artists = self._album_artist_cache.setdefault(album.id, set())
            next_position = len(existing_album_artists)
            for artist in artists:
                if artist.id not in existing_album_artists:
                    self.session.add(
                        AlbumArtist(
                            album_id=album.id,
                            artist_id=artist.id,
                            position=next_position,
                        )
                    )
                    existing_album_artists.add(artist.id)
                    next_position += 1
        return entity

    def _reconcile_playlist(self, playlist: Playlist, track_ids: list[object], *, complete: bool) -> None:
        existing = list(
            self.session.scalars(
                select(PlaylistTrack)
                .where(PlaylistTrack.playlist_id == playlist.id)
                .order_by(PlaylistTrack.position)
            )
        )
        if complete:
            if [item.track_id for item in existing] == track_ids:
                return
            self.session.execute(delete(PlaylistTrack).where(PlaylistTrack.playlist_id == playlist.id))
            self.session.flush()
            for position, track_id in enumerate(track_ids):
                self.session.add(PlaylistTrack(playlist_id=playlist.id, track_id=track_id, position=position))
            return
        existing_ids = {item.track_id for item in existing}
        next_position = max((item.position for item in existing), default=-1) + 1
        for track_id in track_ids:
            if track_id not in existing_ids:
                self.session.add(
                    PlaylistTrack(
                        playlist_id=playlist.id,
                        track_id=track_id,
                        position=next_position,
                    )
                )
                next_position += 1

    def _result(
        self,
        connection: MusicConnection,
        state: SyncState,
        timings: dict[str, int],
        partial_failures: int,
    ) -> SyncResult:
        playlist_ids = select(Playlist.id).where(Playlist.owner_connection_id == connection.id)
        track_ids = select(PlaylistTrack.track_id).where(PlaylistTrack.playlist_id.in_(playlist_ids))
        artist_ids = select(TrackArtist.artist_id).where(TrackArtist.track_id.in_(track_ids))
        album_ids = select(Track.album_id).where(Track.id.in_(track_ids), Track.album_id.is_not(None))
        playlists = (
            self.session.scalar(
                select(func.count())
                .select_from(Playlist)
                .where(Playlist.owner_connection_id == connection.id)
            )
            or 0
        )
        tracks = (
            self.session.scalar(select(func.count(func.distinct(Track.id))).where(Track.id.in_(track_ids)))
            or 0
        )
        artists = (
            self.session.scalar(select(func.count(func.distinct(Artist.id))).where(Artist.id.in_(artist_ids)))
            or 0
        )
        albums = (
            self.session.scalar(select(func.count(func.distinct(Album.id))).where(Album.id.in_(album_ids)))
            or 0
        )
        artwork = (
            self.session.scalar(
                select(func.count(func.distinct(Track.id))).where(
                    Track.id.in_(track_ids), Track.artwork_url.is_not(None)
                )
            )
            or 0
        )
        memberships = (
            self.session.scalar(
                select(func.count())
                .select_from(PlaylistTrack)
                .where(PlaylistTrack.playlist_id.in_(playlist_ids))
            )
            or 0
        )
        return SyncResult(
            state.status, playlists, memberships, tracks, artists, albums, artwork, timings, partial_failures
        )
