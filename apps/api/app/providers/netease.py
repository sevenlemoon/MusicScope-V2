import asyncio
import logging
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from time import perf_counter
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from app.core.config import get_settings
from app.domain.enums import ConnectionStatus
from app.providers.errors import (
    ProviderAuthenticationExpired,
    ProviderNotConfigured,
    ProviderPlaybackUnavailable,
    ProviderTemporarilyUnavailable,
)
from app.providers.types import (
    AuthChallenge,
    AuthPollResult,
    Page,
    ProviderAlbum,
    ProviderArtist,
    ProviderPlaybackSource,
    ProviderPlaylist,
    ProviderTrack,
)

logger = logging.getLogger(__name__)


NETEASE_QR_CODE_STATES: dict[int, ConnectionStatus] = {
    800: ConnectionStatus.EXPIRED,
    801: ConnectionStatus.WAITING_SCAN,
    802: ConnectionStatus.WAITING_CONFIRM,
    803: ConnectionStatus.CONNECTED,
}


def netease_qr_code_to_state(code: int) -> ConnectionStatus:
    try:
        return NETEASE_QR_CODE_STATES[code]
    except KeyError as exc:
        raise ValueError("Unknown NetEase QR status code") from exc


def is_retryable_status(status_code: int) -> bool:
    return status_code == 429 or status_code >= 500


def normalize_artwork_url(value: object) -> str | None:
    if not value:
        return None
    url = str(value)
    return f"https://{url[7:]}" if url.startswith("http://") else url


def _require_collection_success(result: dict[str, object]) -> None:
    # Collection snapshots can remove local memberships. An upstream failure
    # must never be interpreted as an authoritative empty collection.
    code = str(result.get("code"))
    if code in {"301", "401"}:
        raise ProviderAuthenticationExpired("Provider session expired.")
    if code != "200":
        raise ProviderTemporarilyUnavailable("Provider collection is temporarily unavailable.")


def _collection_records(value: object) -> list[dict[str, object]]:
    if not isinstance(value, list) or any(
        not isinstance(item, dict)
        or not isinstance(item.get("id"), str | int)
        or isinstance(item.get("id"), bool)
        or not str(item["id"]).strip()
        for item in value
    ):
        raise ProviderTemporarilyUnavailable("Provider collection returned an invalid response.")
    return value


class NetEaseProvider:
    """Narrow adapter for the loopback-only enhanced NetEase API sidecar."""

    provider_id = "netease"

    def __init__(self, api_base_url: str | None = None, session_cookie: str | None = None) -> None:
        settings = get_settings()
        self.settings = settings
        self.api_base_url = (api_base_url or settings.netease_api_base_url).rstrip("/")
        host = urlsplit(self.api_base_url).hostname
        if host not in {"127.0.0.1", "localhost", "::1"}:
            raise ProviderNotConfigured("NetEase sidecar must use a loopback address.")
        self.session_cookie = session_cookie
        self.timeout = settings.netease_request_timeout_seconds
        self.playlist_page_size = settings.netease_playlist_page_size

    async def _post(self, category: str, path: str, payload: dict[str, object]) -> dict[str, object]:
        for attempt in range(1, 4):
            started = perf_counter()
            try:
                async with httpx.AsyncClient(timeout=self.timeout) as client:
                    response = await client.post(f"{self.api_base_url}{path}", json=payload)
                duration_ms = round((perf_counter() - started) * 1000)
                if response.status_code == 401:
                    logger.warning(
                        {
                            "category": category,
                            "classification": "authentication_expired",
                            "duration_ms": duration_ms,
                        }
                    )
                    raise ProviderAuthenticationExpired("Provider session expired.")
                if is_retryable_status(response.status_code) and attempt < 3:
                    logger.warning(
                        {
                            "category": category,
                            "classification": "retryable",
                            "attempt": attempt,
                            "duration_ms": duration_ms,
                        }
                    )
                    await asyncio.sleep(0.2 * attempt)
                    continue
                response.raise_for_status()
                result = response.json()
                if not isinstance(result, dict):
                    raise ProviderTemporarilyUnavailable("Provider returned an invalid response.")
                logger.info(
                    {
                        "category": category,
                        "classification": "success",
                        "attempt": attempt,
                        "duration_ms": duration_ms,
                    }
                )
                return result
            except ProviderAuthenticationExpired:
                raise
            except (httpx.TimeoutException, httpx.NetworkError, httpx.HTTPStatusError, ValueError) as exc:
                if attempt == 3:
                    raise ProviderTemporarilyUnavailable(f"Provider request failed: {category}.") from exc
                await asyncio.sleep(0.2 * attempt)
        raise ProviderTemporarilyUnavailable(f"Provider request failed: {category}.")

    def _authenticated_payload(self, **values: object) -> dict[str, object]:
        if not self.session_cookie:
            raise ProviderAuthenticationExpired("Provider session is unavailable.")
        return {"session_cookie": self.session_cookie, **values}

    async def get_lyrics(self, provider_id: str) -> dict[str, object]:
        result = await self._post(
            "lyrics", "/v1/song/lyrics", self._authenticated_payload(id=provider_id)
        )
        if str(result.get("code", 200)) != "200":
            raise ProviderTemporarilyUnavailable("Lyrics are temporarily unavailable.")
        return result

    async def create_auth_challenge(self) -> AuthChallenge:
        public_id = str(uuid4())
        result = await self._post("qr_create", "/v1/qr/create", {"challenge_id": public_id})
        expires_at = datetime.fromisoformat(str(result["expires_at"]).replace("Z", "+00:00"))
        return AuthChallenge(
            public_id=public_id,
            state=ConnectionStatus.WAITING_SCAN,
            qr_content=str(result["qr_url"]),
            qr_image_data_url=str(result["qr_image_data_url"]),
            expires_at=expires_at,
        )

    async def poll_auth_challenge(self, challenge_id: str) -> AuthPollResult:
        result = await self._post("qr_check", "/v1/qr/check", {"challenge_id": challenge_id})
        state = netease_qr_code_to_state(int(result["code"]))
        session = result.get("session_cookie")
        return AuthPollResult(
            state=state,
            session_material={"cookie": str(session)}
            if state == ConnectionStatus.CONNECTED and session
            else None,
        )

    async def cancel_auth_challenge(self, challenge_id: str) -> None:
        await self._post("qr_cancel", "/v1/qr/cancel", {"challenge_id": challenge_id})

    async def get_profile(self) -> dict[str, object]:
        result = await self._post("account", "/v1/account", self._authenticated_payload())
        profile = result.get("profile") or (result.get("data") or {}).get("profile")
        if not isinstance(profile, dict) or profile.get("userId") is None:
            raise ProviderAuthenticationExpired("Provider account profile is unavailable.")
        return {
            "provider_user_id": str(profile["userId"]),
            "nickname": str(profile.get("nickname") or "NetEase user"),
            "avatar_url": str(profile["avatarUrl"]) if profile.get("avatarUrl") else None,
        }

    async def list_playlists(self, cursor: str | None = None) -> Page[ProviderPlaylist]:
        profile = await self.get_profile()
        offset = int(cursor or 0)
        result = await self._post(
            "playlists",
            "/v1/playlists",
            self._authenticated_payload(
                uid=profile["provider_user_id"], limit=self.playlist_page_size, offset=offset
            ),
        )
        _require_collection_success(result)
        raw_items = _collection_records(result.get("playlist"))
        more = result.get("more")
        if not isinstance(more, bool) or (more and not raw_items):
            raise ProviderTemporarilyUnavailable("Playlist pagination is incomplete.")
        if any(
            item.get("creator") is not None and not isinstance(item["creator"], dict)
            or item.get("trackCount") is not None
            and (type(item["trackCount"]) is not int or item["trackCount"] < 0)
            for item in raw_items
        ):
            raise ProviderTemporarilyUnavailable("Playlist metadata is invalid.")
        items = [
            ProviderPlaylist(
                provider_id=str(item["id"]),
                name=str(item.get("name") or "Untitled playlist"),
                artwork_url=normalize_artwork_url(item.get("coverImgUrl")),
                track_count=int(item["trackCount"]) if item.get("trackCount") is not None else None,
                metadata={
                    "description": item.get("description"),
                    "creator_nickname": (item.get("creator") or {}).get("nickname"),
                    "creator_user_id": str((item.get("creator") or {}).get("userId"))
                    if (item.get("creator") or {}).get("userId") is not None
                    else None,
                    "subscribed": bool(item.get("subscribed", False)),
                    "special_type": item.get("specialType"),
                    "provider_update_time": item.get("updateTime"),
                },
            )
            for item in raw_items
        ]
        next_cursor = str(offset + len(raw_items)) if more else None
        return Page(items=items, next_cursor=next_cursor)

    async def list_collected_albums(self, cursor: str | None = None) -> Page[ProviderAlbum]:
        offset = int(cursor or 0)
        limit = 100
        result = await self._post(
            "collected_albums",
            "/v1/albums/collected",
            self._authenticated_payload(limit=limit, offset=offset),
        )
        _require_collection_success(result)
        raw_items = _collection_records(result.get("data"))
        items: list[ProviderAlbum] = []
        for raw in raw_items:
            raw_artists = raw.get("artists") or []
            if not raw_artists and isinstance(raw.get("artist"), dict):
                raw_artists = [raw["artist"]]
            artists = tuple(
                ProviderArtist(
                    provider_id=str(artist["id"]),
                    name=str(artist.get("name") or "Unknown artist"),
                    artwork_url=normalize_artwork_url(artist.get("img1v1Url")),
                )
                for artist in raw_artists
                if isinstance(artist, dict) and artist.get("id") is not None
            )
            items.append(
                ProviderAlbum(
                    provider_id=str(raw["id"]),
                    title=str(raw.get("name") or "Unknown album"),
                    artist_provider_ids=tuple(artist.provider_id for artist in artists),
                    artwork_url=normalize_artwork_url(raw.get("picUrl")),
                    artists=artists,
                )
            )
        total = result.get("count")
        has_more = result.get("hasMore", result.get("more"))
        next_offset = offset + len(raw_items)
        if isinstance(has_more, bool):
            more = has_more
        elif type(total) is int and total >= 0:
            more = next_offset < total
        else:
            raise ProviderTemporarilyUnavailable("Collected album pagination is incomplete.")
        if total is not None and (type(total) is not int or total < 0):
            raise ProviderTemporarilyUnavailable("Collected album count is invalid.")
        if more and not raw_items:
            raise ProviderTemporarilyUnavailable("Collected album pagination did not advance.")
        return Page(items=items, next_cursor=str(next_offset) if more else None, total=total)

    async def list_playlist_track_ids(self, playlist_id: str, cursor: str | None = None) -> Page[str]:
        if cursor:
            return Page(items=[])
        result = await self._post(
            "playlist_detail",
            "/v1/playlist/detail",
            self._authenticated_payload(id=playlist_id),
        )
        _require_collection_success(result)
        playlist = result.get("playlist")
        if not isinstance(playlist, dict):
            raise ProviderTemporarilyUnavailable("Playlist details returned an invalid response.")
        track_ids = [str(item["id"]) for item in _collection_records(playlist.get("trackIds"))]
        total = playlist.get("trackCount", len(track_ids))
        if type(total) is not int or total < 0:
            raise ProviderTemporarilyUnavailable("Playlist track count is invalid.")
        return Page(items=track_ids, total=total)

    async def get_tracks(self, provider_ids: Sequence[str]) -> list[ProviderTrack]:
        if not provider_ids:
            return []
        result = await self._post(
            "song_detail",
            "/v1/songs/detail",
            self._authenticated_payload(ids=",".join(provider_ids)),
        )
        return [self._normalize_track(item) for item in result.get("songs", []) if isinstance(item, dict)]

    @staticmethod
    def _normalize_track(item: dict[str, object]) -> ProviderTrack:
        raw_artists = item.get("ar") or item.get("artists") or []
        artists_by_id: dict[str, ProviderArtist] = {}
        for artist in raw_artists:
            if not isinstance(artist, dict) or artist.get("id") is None:
                continue
            provider_id = str(artist["id"])
            artists_by_id.setdefault(
                provider_id,
                ProviderArtist(
                    provider_id=provider_id,
                    name=str(artist.get("name") or "Unknown artist"),
                    artwork_url=normalize_artwork_url(artist.get("img1v1Url")),
                ),
            )
        artists = tuple(artists_by_id.values())
        raw_album = item.get("al") or item.get("album") or {}
        album = None
        if isinstance(raw_album, dict) and raw_album.get("id") is not None:
            album = ProviderAlbum(
                provider_id=str(raw_album["id"]),
                title=str(raw_album.get("name") or "Unknown album"),
                artist_provider_ids=tuple(artist.provider_id for artist in artists),
                artwork_url=normalize_artwork_url(raw_album.get("picUrl")),
            )
        return ProviderTrack(
            provider_id=str(item["id"]),
            title=str(item.get("name") or "Untitled track"),
            duration_ms=int(item["dt"]) if item.get("dt") is not None else None,
            album_provider_id=album.provider_id if album else None,
            artist_provider_ids=tuple(artist.provider_id for artist in artists),
            artwork_url=album.artwork_url if album else None,
            artists=artists,
            album=album,
        )

    async def get_artists(self, provider_ids: Sequence[str]) -> list[ProviderArtist]:
        items = []
        for provider_id in provider_ids:
            result = await self._post(
                "artist_detail", "/v1/artist/detail", self._authenticated_payload(id=provider_id)
            )
            artist = result.get("data", {}).get("artist") or result.get("artist")
            if isinstance(artist, dict):
                items.append(
                    ProviderArtist(
                        str(artist["id"]),
                        str(artist.get("name") or "Unknown artist"),
                        normalize_artwork_url(artist.get("cover") or artist.get("img1v1Url")),
                    )
                )
        return items

    async def get_albums(self, provider_ids: Sequence[str]) -> list[ProviderAlbum]:
        items = []
        for provider_id in provider_ids:
            result = await self._post(
                "album_detail", "/v1/album/detail", self._authenticated_payload(id=provider_id)
            )
            album = result.get("album")
            if isinstance(album, dict):
                items.append(
                    ProviderAlbum(
                        str(album["id"]),
                        str(album.get("name") or "Unknown album"),
                        tuple(str(a["id"]) for a in album.get("artists", []) if a.get("id") is not None),
                        normalize_artwork_url(album.get("picUrl")),
                    )
                )
        return items

    async def search_tracks(self, query: str, *, limit: int = 20) -> list[ProviderTrack]:
        result = await self._post(
            "search_tracks",
            "/v1/search/tracks",
            self._authenticated_payload(keywords=query, limit=min(max(limit, 1), 50), offset=0),
        )
        search_result = result.get("result") or {}
        songs = search_result.get("songs") if isinstance(search_result, dict) else []
        return [self._normalize_track(item) for item in songs or [] if isinstance(item, dict)]

    async def search_artists(self, query: str, *, limit: int = 20) -> list[ProviderArtist]:
        result = await self._post(
            "search_artists",
            "/v1/search/artists",
            self._authenticated_payload(keywords=query, limit=min(max(limit, 1), 50), offset=0),
        )
        search_result = result.get("result") or {}
        artists = search_result.get("artists") if isinstance(search_result, dict) else []
        return [
            ProviderArtist(
                provider_id=str(item["id"]),
                name=str(item.get("name") or "Unknown artist"),
                artwork_url=normalize_artwork_url(item.get("picUrl") or item.get("img1v1Url")),
            )
            for item in artists or []
            if isinstance(item, dict) and item.get("id") is not None
        ]

    async def get_artist_tracks(
        self, provider_id: str, *, limit: int = 30
    ) -> list[ProviderTrack]:
        result = await self._post(
            "artist_songs",
            "/v1/artists/songs",
            self._authenticated_payload(
                id=provider_id,
                limit=min(max(limit, 1), 50),
                offset=0,
                order="hot",
            ),
        )
        return [self._normalize_track(item) for item in result.get("songs", []) if isinstance(item, dict)]

    async def get_artist_albums(
        self, provider_id: str, *, limit: int = 20
    ) -> list[ProviderAlbum]:
        result = await self._post(
            "artist_albums",
            "/v1/artists/albums",
            self._authenticated_payload(
                id=provider_id,
                limit=min(max(limit, 1), 50),
                offset=0,
            ),
        )
        return [
            ProviderAlbum(
                provider_id=str(item["id"]),
                title=str(item.get("name") or "Unknown album"),
                artist_provider_ids=tuple(
                    str(artist["id"])
                    for artist in item.get("artists", [])
                    if isinstance(artist, dict) and artist.get("id") is not None
                ),
                artwork_url=normalize_artwork_url(item.get("picUrl")),
            )
            for item in result.get("hotAlbums", [])
            if isinstance(item, dict) and item.get("id") is not None
        ]

    async def get_related_artists(
        self, provider_id: str, *, limit: int = 12
    ) -> list[ProviderArtist]:
        result = await self._post(
            "related_artists",
            "/v1/artists/related",
            self._authenticated_payload(id=provider_id),
        )
        return [
            ProviderArtist(
                provider_id=str(item["id"]),
                name=str(item.get("name") or "Unknown artist"),
                artwork_url=normalize_artwork_url(item.get("picUrl") or item.get("img1v1Url")),
            )
            for item in (result.get("artists") or [])[: min(max(limit, 1), 30)]
            if isinstance(item, dict) and item.get("id") is not None
        ]

    async def resolve_playback_source(self, provider_id: str) -> ProviderPlaybackSource:
        result = await self._post(
            "playback_source",
            "/v1/song/url",
            self._authenticated_payload(
                id=provider_id,
                level=self.settings.netease_playback_level,
            ),
        )
        raw_sources = result.get("data") or []
        source = raw_sources[0] if raw_sources and isinstance(raw_sources[0], dict) else None
        if not source or not source.get("url"):
            raise ProviderPlaybackUnavailable("Playback is unavailable for the current account.")
        media_type = str(source.get("type") or source.get("encodeType") or "mpeg").casefold()
        mime_type = {
            "mp3": "audio/mpeg",
            "mpeg": "audio/mpeg",
            "flac": "audio/flac",
            "m4a": "audio/mp4",
            "aac": "audio/aac",
        }.get(media_type, "audio/mpeg")
        expires_in = int(source.get("expi") or 0)
        return ProviderPlaybackSource(
            provider="netease",
            url=str(source["url"]),
            mime_type=mime_type,
            duration_ms=int(source["time"]) if source.get("time") is not None else None,
            expires_at=datetime.now(UTC) + timedelta(seconds=max(60, expires_in - 30))
            if expires_in
            else None,
            quality=str(source.get("level")) if source.get("level") else None,
        )

    async def refresh_session(self) -> None:
        await self.get_profile()

    async def disconnect(self) -> None:
        self.session_cookie = None
