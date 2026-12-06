import asyncio
import base64
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine, func, select, update
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.database import Base
from app.core.secrets import ProviderSecretCipher
from app.domain.enums import ConnectionStatus
from app.domain.models import (
    Album,
    Artist,
    ExternalIdentity,
    MusicConnection,
    MusicConnectionSecret,
    Playlist,
    PlaylistTrack,
    SavedAlbum,
    SyncState,
    Track,
    TrackArtist,
    User,
)
from app.providers.errors import ProviderAuthenticationExpired, ProviderTemporarilyUnavailable
from app.providers.netease import NetEaseProvider
from app.providers.types import Page, ProviderAlbum, ProviderArtist, ProviderPlaylist, ProviderTrack
from app.services.library_sync import LibrarySyncService, SyncAlreadyRunning, SyncConnectionChanged
from app.services.music_connections import MusicConnectionService


def make_cipher() -> ProviderSecretCipher:
    key = base64.urlsafe_b64encode(b"s" * 32).decode()
    return ProviderSecretCipher(
        Settings(_env_file=None, secret_encryption_key=key, secret_encryption_key_version=1)
    )


class FakeLibraryProvider:
    def __init__(
        self,
        *,
        fail_track_id: str | None = None,
        reported_track_count_adjustment: int = 0,
    ) -> None:
        self.fail_track_id = fail_track_id
        self.reported_track_count_adjustment = reported_track_count_adjustment
        self.playlist_offsets: list[str | None] = []
        self.album_offsets: list[str | None] = []
        self.track_batches: list[list[str]] = []
        self.tracks = {
            "t1": self._track("t1", "One", ("a1", "a2", "a2"), "al1"),
            "t2": self._track("t2", "Two", ("a2",), "al1"),
            "t3": self._track("t3", "Three", ("a3",), "al2"),
        }

    @staticmethod
    def _track(track_id: str, title: str, artist_ids: tuple[str, ...], album_id: str) -> ProviderTrack:
        artists = tuple(
            ProviderArtist(value, f"Artist {value}", f"https://p1.music.126.net/{value}.jpg")
            for value in artist_ids
        )
        album = ProviderAlbum(
            album_id,
            f"Album {album_id}",
            artist_ids,
            f"https://p1.music.126.net/{album_id}.jpg",
        )
        return ProviderTrack(
            provider_id=track_id,
            title=title,
            duration_ms=180000,
            album_provider_id=album_id,
            artist_provider_ids=artist_ids,
            artwork_url=album.artwork_url,
            artists=artists,
            album=album,
        )

    async def get_profile(self) -> dict[str, object]:
        return {"provider_user_id": "u1", "nickname": "Listener", "avatar_url": None}

    async def list_playlists(self, cursor: str | None = None) -> Page[ProviderPlaylist]:
        self.playlist_offsets.append(cursor)
        if cursor is None:
            return Page([ProviderPlaylist("p1", "First", "https://p1.music.126.net/p1.jpg", 2)], "1")
        return Page([ProviderPlaylist("p2", "Second", None, 2)])

    async def list_playlist_track_ids(self, playlist_id: str, cursor: str | None = None) -> Page[str]:
        del cursor
        ids = ["t1", "t2"] if playlist_id == "p1" else ["t1", "t3"]
        return Page(ids, total=len(ids) + self.reported_track_count_adjustment)

    async def list_collected_albums(self, cursor: str | None = None) -> Page[ProviderAlbum]:
        self.album_offsets.append(cursor)
        return Page([ProviderAlbum("al1", "Album al1", (), "https://p1.music.126.net/al1.jpg")])

    async def get_tracks(self, provider_ids: list[str]) -> list[ProviderTrack]:
        self.track_batches.append(list(provider_ids))
        if self.fail_track_id and self.fail_track_id in provider_ids:
            raise ProviderTemporarilyUnavailable("batch failed")
        return [self.tracks[value] for value in provider_ids]


@pytest.fixture
def db_connection(tmp_path: Path) -> tuple[Session, MusicConnection, ProviderSecretCipher]:
    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'library.db'}", connect_args={"timeout": 0.2})
    Base.metadata.create_all(engine)
    cipher = make_cipher()
    with Session(engine) as session:
        user = User()
        session.add(user)
        session.flush()
        connection = MusicConnection(
            user_id=user.id,
            provider="netease",
            provider_user_id="u1",
            status=ConnectionStatus.CONNECTED.value,
        )
        session.add(connection)
        session.flush()
        session.add(
            MusicConnectionSecret(
                connection_id=connection.id,
                encrypted_session=cipher.encrypt(
                    {"cookie": "provider-session-sentinel"}, context=f"music-connection:{connection.id}"
                ),
                key_version=1,
            )
        )
        session.flush()
        yield session, connection, cipher


def counts(db: Session) -> tuple[int, int, int, int, int, int]:
    return tuple(
        db.scalar(select(func.count()).select_from(model)) or 0
        for model in (Playlist, Track, Artist, Album, ExternalIdentity, PlaylistTrack)
    )


def test_paginated_sync_is_batched_multi_artist_deduplicated_and_idempotent(
    db_connection: tuple[Session, MusicConnection, ProviderSecretCipher],
) -> None:
    db, connection, cipher = db_connection
    provider = FakeLibraryProvider()
    service = LibrarySyncService(
        db,
        provider_factory=lambda cookie: provider,
        cipher=cipher,
        batch_size=2,
        concurrency=2,
    )
    first = asyncio.run(service.sync(connection))
    first_counts = counts(db)
    second = asyncio.run(service.sync(connection))
    second_counts = counts(db)

    assert provider.playlist_offsets[:2] == [None, "1"]
    assert all(len(batch) <= 2 for batch in provider.track_batches)
    assert first.status == "COMPLETED"
    assert first.track_memberships == 4
    assert first.tracks == 3
    assert first.artists == 3
    assert first.albums == 2
    assert first_counts == second_counts
    assert second.tracks == 3
    assert db.scalar(select(func.count()).select_from(SavedAlbum)) == 1
    assert LibrarySyncService.active_progress(str(connection.id)) is None
    assert db.scalar(select(SyncState.status)) == "COMPLETED"
    assert (
        db.scalar(
            select(func.count())
            .select_from(TrackArtist)
            .where(
                TrackArtist.track_id
                == select(ExternalIdentity.entity_id)
                .where(ExternalIdentity.provider_id == "t1")
                .scalar_subquery()
            )
        )
        == 2
    )


def test_complete_track_ids_win_when_provider_reported_count_is_stale_lower(
    db_connection: tuple[Session, MusicConnection, ProviderSecretCipher],
) -> None:
    db, connection, cipher = db_connection
    provider = FakeLibraryProvider(reported_track_count_adjustment=-1)
    result = asyncio.run(
        LibrarySyncService(
            db,
            provider_factory=lambda cookie: provider,
            cipher=cipher,
            batch_size=2,
            concurrency=2,
        ).sync(connection)
    )

    assert result.status == "COMPLETED"
    assert result.partial_failures == 0
    assert result.track_memberships == 4


def test_partial_batch_failure_preserves_successful_data(
    db_connection: tuple[Session, MusicConnection, ProviderSecretCipher],
) -> None:
    db, connection, cipher = db_connection
    provider = FakeLibraryProvider(fail_track_id="t3")
    result = asyncio.run(
        LibrarySyncService(
            db, provider_factory=lambda cookie: provider, cipher=cipher, batch_size=1, concurrency=2
        ).sync(connection)
    )
    assert result.status == "PARTIAL"
    assert result.partial_failures > 0
    assert db.scalar(select(func.count()).select_from(Track)) == 2
    assert db.scalar(select(func.count()).select_from(PlaylistTrack)) >= 2


def test_collected_album_outage_preserves_last_good_snapshot(
    db_connection: tuple[Session, MusicConnection, ProviderSecretCipher],
) -> None:
    db, connection, cipher = db_connection
    provider = FakeLibraryProvider()
    service = LibrarySyncService(db, provider_factory=lambda _cookie: provider, cipher=cipher)
    assert asyncio.run(service.sync(connection)).status == "COMPLETED"
    saved_before = set(db.scalars(select(SavedAlbum.album_id)))

    async def unavailable(_cursor: str | None = None) -> Page[ProviderAlbum]:
        raise ProviderTemporarilyUnavailable("temporary provider outage")

    provider.list_collected_albums = unavailable  # type: ignore[method-assign]
    result = asyncio.run(service.sync(connection))
    assert result.status == "PARTIAL"
    assert set(db.scalars(select(SavedAlbum.album_id))) == saved_before


def test_collected_album_only_refresh_is_lightweight_and_reconciles_membership(
    db_connection: tuple[Session, MusicConnection, ProviderSecretCipher],
) -> None:
    db, connection, cipher = db_connection
    provider = FakeLibraryProvider()
    service = LibrarySyncService(db, provider_factory=lambda _cookie: provider, cipher=cipher)
    assert asyncio.run(service.sync_collected_albums_only(connection)) == 1
    assert provider.playlist_offsets == [] and provider.track_batches == []
    assert db.scalar(select(func.count()).select_from(SavedAlbum)) == 1
    assert db.scalar(select(func.count()).select_from(Track)) == 0

    async def empty(_cursor: str | None = None) -> Page[ProviderAlbum]:
        return Page([])

    provider.list_collected_albums = empty  # type: ignore[method-assign]
    assert asyncio.run(service.sync_collected_albums_only(connection)) == 0
    assert db.scalar(select(func.count()).select_from(SavedAlbum)) == 0
    assert db.scalar(select(func.count()).select_from(Album)) == 1


def test_complete_playlist_snapshot_unlinks_removed_lists_without_deleting_shared_data(db_connection):
    db, connection, cipher = db_connection
    provider = FakeLibraryProvider()
    service = LibrarySyncService(db, provider_factory=lambda _cookie: provider, cipher=cipher)
    asyncio.run(service.sync(connection))
    before = counts(db)

    async def empty(_cursor=None):
        return Page([])

    provider.list_playlists = empty
    result = asyncio.run(service.sync(connection))
    assert result.status == "COMPLETED"
    assert result.playlists == result.tracks == 0
    assert counts(db) == before
    assert all(owner is None for owner in db.scalars(select(Playlist.owner_connection_id)))

    provider.list_playlists = FakeLibraryProvider().list_playlists
    assert asyncio.run(service.sync(connection)).playlists == 2
    assert counts(db) == before


@pytest.mark.parametrize("incomplete", [False, True])
def test_failed_or_incomplete_playlist_snapshot_preserves_prior_membership(db_connection, incomplete):
    db, connection, cipher = db_connection
    provider = FakeLibraryProvider()
    service = LibrarySyncService(db, provider_factory=lambda _cookie: provider, cipher=cipher)
    asyncio.run(service.sync(connection))
    before = counts(db)

    async def missing_page(cursor=None):
        if cursor is None:
            return Page([ProviderPlaylist("p1", "First", None, 2)], None if incomplete else "1", total=2)
        raise ProviderTemporarilyUnavailable("page unavailable")

    provider.list_playlists = missing_page
    if incomplete:
        assert asyncio.run(service.sync(connection)).status == "PARTIAL"
    else:
        with pytest.raises(ProviderTemporarilyUnavailable):
            asyncio.run(service.sync(connection))
        assert db.scalar(select(SyncState.status)) == "FAILED"
    assert counts(db) == before
    assert db.scalar(select(func.count()).select_from(Playlist).where(
        Playlist.owner_connection_id == connection.id,
    )) == 2


def test_sparse_song_artists_preserve_enriched_portraits(db_connection):
    db, connection, cipher = db_connection
    provider = FakeLibraryProvider()
    service = LibrarySyncService(db, provider_factory=lambda _cookie: provider, cipher=cipher)
    asyncio.run(service.sync(connection))
    portraits = dict(db.execute(select(Artist.id, Artist.artwork_url)).all())
    provider.tracks = {
        key: replace(track, artists=tuple(replace(artist, artwork_url=None) for artist in track.artists))
        for key, track in provider.tracks.items()
    }
    asyncio.run(service.sync(connection))
    assert dict(db.execute(select(Artist.id, Artist.artwork_url)).all()) == portraits


@pytest.mark.parametrize("detail_failure", [False, True])
def test_invalid_real_adapter_response_cannot_erase_existing_memberships(db_connection, detail_failure):
    db, connection, cipher = db_connection
    provider = FakeLibraryProvider()
    service = LibrarySyncService(db, provider_factory=lambda _cookie: provider, cipher=cipher)
    asyncio.run(service.sync(connection))
    memberships = set(db.execute(select(PlaylistTrack.playlist_id, PlaylistTrack.track_id)).all())
    owners = dict(db.execute(select(Playlist.id, Playlist.owner_connection_id)).all())
    adapter = NetEaseProvider(session_cookie="test-session")
    adapter.get_profile = AsyncMock(return_value={"provider_user_id": "u1"})
    adapter._post = AsyncMock(return_value={"code": 200})
    if detail_failure:
        provider.list_playlist_track_ids = adapter.list_playlist_track_ids
        assert asyncio.run(service.sync(connection)).status == "PARTIAL"
    else:
        provider.list_playlists = adapter.list_playlists
        with pytest.raises(ProviderTemporarilyUnavailable):
            asyncio.run(service.sync(connection))
    assert set(db.execute(select(PlaylistTrack.playlist_id, PlaylistTrack.track_id)).all()) == memberships
    assert dict(db.execute(select(Playlist.id, Playlist.owner_connection_id)).all()) == owners


def test_every_remote_stage_releases_transaction_for_an_independent_writer(db_connection):
    db, connection, cipher = db_connection
    provider = FakeLibraryProvider()
    stages = []

    def checked(name, method):
        async def call(*args, **kwargs):
            assert not db.in_transaction(), f"transaction held during {name}"
            with Session(db.get_bind()) as writer:
                writer.execute(update(User).values(display_name=name))
                writer.commit()
            stages.append(name)
            await asyncio.sleep(0)
            return await method(*args, **kwargs)
        return call

    for name in ("list_playlists", "list_playlist_track_ids", "get_tracks", "list_collected_albums"):
        setattr(provider, name, checked(name, getattr(provider, name)))
    service = LibrarySyncService(db, provider_factory=lambda _cookie: provider, cipher=cipher)
    assert asyncio.run(service.sync(connection)).status == "COMPLETED"
    assert set(stages) == {"list_playlists", "list_playlist_track_ids", "get_tracks", "list_collected_albums"}
    assert asyncio.run(service.sync_collected_albums_only(connection)) == 1


def test_concurrent_sync_and_album_refresh_are_rejected_then_retry_succeeds(db_connection):
    db, connection, cipher = db_connection
    connection_id = connection.id
    provider = FakeLibraryProvider()
    original = provider.list_playlists

    async def scenario():
        entered = asyncio.Event()
        resume = asyncio.Event()

        async def slow(cursor=None):
            entered.set()
            await resume.wait()
            return await original(cursor)

        provider.list_playlists = slow
        task = asyncio.create_task(LibrarySyncService(
            db, provider_factory=lambda _cookie: provider, cipher=cipher,
        ).sync(connection))
        await entered.wait()
        assert LibrarySyncService.active_progress(str(connection_id))["status"] == "SYNCING"
        try:
            with Session(db.get_bind()) as other_db:
                other_connection = other_db.get(MusicConnection, connection_id)
                other = LibrarySyncService(other_db, provider_factory=lambda _cookie: provider, cipher=cipher)
                with pytest.raises(SyncAlreadyRunning):
                    await other.sync(other_connection)
                with pytest.raises(SyncAlreadyRunning):
                    await other.sync_collected_albums_only(other_connection)
                other_db.rollback()
        finally:
            resume.set()
        assert (await task).status == "COMPLETED"
        assert LibrarySyncService.active_progress(str(connection_id)) is None
        assert (await LibrarySyncService(db, provider_factory=lambda _cookie: provider, cipher=cipher)
                .sync(connection)).status == "COMPLETED"

    asyncio.run(scenario())


@pytest.mark.parametrize("provider_expired", [False, True])
def test_disconnect_during_fetch_cannot_be_undone_or_publish_new_snapshot(db_connection, provider_expired):
    db, connection, cipher = db_connection
    connection_id = connection.id
    provider = FakeLibraryProvider()
    service = LibrarySyncService(db, provider_factory=lambda _cookie: provider, cipher=cipher)
    asyncio.run(service.sync(connection))
    before = counts(db)
    disconnected = False

    async def disconnect_during_fetch(cursor=None):
        nonlocal disconnected
        if not disconnected:
            with Session(db.get_bind()) as writer:
                current = writer.get(MusicConnection, connection_id)
                MusicConnectionService(writer).disconnect(current)
                writer.commit()
            disconnected = True
        if provider_expired:
            raise ProviderAuthenticationExpired("expired while disconnected")
        return Page([])

    provider.list_playlists = disconnect_during_fetch
    expected = ProviderAuthenticationExpired if provider_expired else SyncConnectionChanged
    with pytest.raises(expected):
        asyncio.run(service.sync(connection))
    assert counts(db) == before
    db.expire_all()
    assert db.get(MusicConnection, connection_id).status == "DISCONNECTED"
    assert LibrarySyncService.active_progress(str(connection_id)) is None


def test_cancelled_sync_preserves_snapshot_releases_guard_and_persists_failure(db_connection):
    db, connection, cipher = db_connection
    provider = FakeLibraryProvider()
    service = LibrarySyncService(db, provider_factory=lambda _cookie: provider, cipher=cipher)
    asyncio.run(service.sync(connection))
    before = counts(db)
    original = provider.list_playlists

    async def scenario():
        entered = asyncio.Event()

        async def suspended(cursor=None):
            entered.set()
            await asyncio.Event().wait()

        provider.list_playlists = suspended
        task = asyncio.create_task(service.sync(connection))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert db.scalar(select(SyncState.status)) == "FAILED"
        assert counts(db) == before
        provider.list_playlists = original
        assert (await service.sync(connection)).status == "COMPLETED"

    asyncio.run(scenario())
