"""Exercise native Apple catalogue pagination without any authenticated service."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock, call
from urllib.parse import urlencode

import pytest
from music_assistant_models.enums import MediaType
from music_assistant_models.errors import InvalidProviderID, ResourceTemporarilyUnavailable

from music_assistant.controllers.music import MusicController
from music_assistant.providers.apple_music.api_client import AppleMusicAPIClient
from music_assistant.providers.apple_music.media import AppleMusicMediaManager

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Coroutine

ENDPOINT = "catalog/au/search"
TERM = "Pink Floyd & Fleetwood Mac"


def _item(kind: str, item_id: str) -> dict[str, Any]:
    """Build a synthetic catalogue identity with minimal parseable metadata."""
    return {
        "id": item_id,
        "type": kind,
        "attributes": {
            "name": f"Fixture {item_id}",
            "artistName": "Fixture Artist",
            "playParams": {"id": item_id},
        },
    }


def _next(kind: str, offset: int) -> str:
    """Return the documented same-search, single-type relative continuation."""
    return f"/v1/{ENDPOINT}?" + urlencode({"offset": offset, "term": TERM, "types": kind})


def _group(kind: str, ids: list[str], offset: int | None = None) -> dict[str, Any]:
    """Build a paginated result group."""
    group: dict[str, Any] = {"data": [_item(kind, item_id) for item_id in ids]}
    if offset is not None:
        group["next"] = _next(kind, offset)
    return group


@pytest.fixture
async def manager() -> AsyncGenerator[AppleMusicMediaManager]:
    """Run the real media manager and parsers with mocked API and cache."""
    provider = Mock()
    provider.domain = "apple_music"
    provider.instance_id = "apple_music--a05-fixture"
    provider._storefront = "au"
    provider.api_client.get_data = AsyncMock()
    provider.mass.cache.get_with_freshness = AsyncMock(return_value=(None, False, False))
    provider.mass.cache.set = AsyncMock()
    tasks: list[asyncio.Task[Any]] = []

    def _create_task(target: Coroutine[Any, Any, Any], **_kwargs: Any) -> asyncio.Task[Any]:
        task = asyncio.create_task(target)
        tasks.append(task)
        return task

    provider.mass.create_task = Mock(side_effect=_create_task)
    yield AppleMusicMediaManager(provider)
    await asyncio.gather(*tasks, return_exceptions=True)


async def test_catalogue_search_per_type_continuation_and_order(
    manager: AppleMusicMediaManager,
) -> None:
    """Follow only each type's own next link, retain order and unique identities."""
    artist_ids = ["158038"]
    album_ids = [str(1000 + index) for index in range(25)]
    song_ids = [str(2000 + index) for index in range(25)]
    next_albums = ["1665303755", "1065975633", "1065973975"]
    next_songs = ["3000", "3001", "3002", "3003", "3004", "3005"]
    manager.api.get_data.side_effect = [
        {
            "results": {
                "artists": _group("artists", artist_ids),
                "albums": _group("albums", album_ids, 25),
                "songs": _group("songs", song_ids, 25),
                "playlists": _group("playlists", ["pl.fixture"]),
            }
        },
        {"results": {"albums": _group("albums", [album_ids[-1], *next_albums])}},
        {"results": {"songs": _group("songs", next_songs, 50)}},
    ]
    result = await manager.search(
        TERM, [MediaType.ARTIST, MediaType.ALBUM, MediaType.TRACK, MediaType.PLAYLIST], 30
    )
    assert [item.item_id for item in result.artists] == artist_ids
    assert [item.item_id for item in result.albums] == [*album_ids, *next_albums]
    assert [item.item_id for item in result.tracks] == [*song_ids, *next_songs[:5]]
    assert [item.item_id for item in result.playlists] == ["pl.fixture"]
    assert manager.api.get_data.await_args_list == [
        call(ENDPOINT, term=TERM, types="artists,albums,songs,playlists", limit=25),
        call(ENDPOINT, term=TERM, types="albums", limit=25, offset=25),
        call(ENDPOINT, term=TERM, types="songs", limit=25, offset=25),
    ]


async def test_catalogue_search_no_extra_request_when_full(
    manager: AppleMusicMediaManager,
) -> None:
    """A filled small request never follows its next link."""
    manager.api.get_data.return_value = {
        "results": {"artists": _group("artists", ["158038", "2"], 2)}
    }
    result = await manager.search(TERM, [MediaType.ARTIST], 2)
    assert [item.item_id for item in result.artists] == ["158038", "2"]
    manager.api.get_data.assert_awaited_once_with(ENDPOINT, term=TERM, types="artists", limit=2)


@pytest.mark.parametrize(
    "next_path",
    [
        "https://example.invalid/v1/catalog/au/search?offset=25",
        "//example.invalid/v1/catalog/au/search?offset=25",
        "/v1/catalog/us/search?offset=25",
        "/v1/me/library/search?offset=25",
        "/v1/catalog/au/search?offset=0&term=Pink+Floyd+%26+Fleetwood+Mac&types=albums",
        "/v1/catalog/au/search?offset=25&term=another&types=albums",
        "/v1/catalog/au/search?offset=25&term=Pink+Floyd+%26+Fleetwood+Mac&types=songs",
        "/v1/catalog/au/search?offset=25&offset=26&term=Pink+Floyd+%26+Fleetwood+Mac&types=albums",
    ],
)
async def test_catalogue_search_rejects_invalid_continuation(
    manager: AppleMusicMediaManager, next_path: str
) -> None:
    """Malformed or cross-scope continuation must not be fetched or cached."""
    manager.api.get_data.return_value = {
        "results": {"albums": {"data": [_item("albums", "1")], "next": next_path}}
    }
    with pytest.raises(ResourceTemporarilyUnavailable, match="Invalid Apple catalogue"):
        await manager.search(TERM, [MediaType.ALBUM], 50)
    manager.api.get_data.assert_awaited_once()
    manager.mass.cache.set.assert_not_awaited()


@pytest.mark.parametrize("continuation", [{}, {"results": {}}, {"results": {"albums": {}}}])
async def test_catalogue_search_missing_promised_page_is_not_cached(
    manager: AppleMusicMediaManager, continuation: dict[str, Any]
) -> None:
    """A broken continuation is retryable rather than a successful truncated list."""
    manager.api.get_data.side_effect = [
        {"results": {"albums": _group("albums", ["1"], 25)}},
        continuation,
    ]
    with pytest.raises(ResourceTemporarilyUnavailable):
        await manager.search(TERM, [MediaType.ALBUM], 50)
    assert manager.api.get_data.await_count == 2
    manager.mass.cache.set.assert_not_awaited()


async def test_catalogue_search_provider_failure_is_not_cached(
    manager: AppleMusicMediaManager,
) -> None:
    """An API failure on a later page cannot poison a successful cache entry."""
    manager.api.get_data.side_effect = [
        {"results": {"albums": _group("albums", ["1"], 25)}},
        ResourceTemporarilyUnavailable("fixture transport failure"),
    ]
    with pytest.raises(ResourceTemporarilyUnavailable, match="fixture transport failure"):
        await manager.search(TERM, [MediaType.ALBUM], 50)
    manager.mass.cache.set.assert_not_awaited()


async def test_catalogue_search_bounds_repeated_duplicate_pages(
    manager: AppleMusicMediaManager,
) -> None:
    """An endless series of advancing but duplicate pages cannot run indefinitely."""
    manager.api.get_data.side_effect = [
        {"results": {"albums": _group("albums", ["1"], offset)}} for offset in range(25, 250, 25)
    ]
    with pytest.raises(ResourceTemporarilyUnavailable, match="page budget exhausted"):
        await manager.search(TERM, [MediaType.ALBUM], 50)
    assert manager.api.get_data.await_count == 9
    manager.mass.cache.set.assert_not_awaited()


async def test_catalogue_search_zero_limit_skips_api(manager: AppleMusicMediaManager) -> None:
    """An empty requested result needs no remote call."""
    result = await manager.search(TERM, [MediaType.ALBUM], 0)
    assert result.albums == []
    manager.api.get_data.assert_not_awaited()


async def test_catalogue_search_returns_existing_bridge_limit(
    manager: AppleMusicMediaManager,
) -> None:
    """The existing HA request for 50 albums consumes exactly two full pages."""
    first = [str(index) for index in range(1000, 1025)]
    second = [str(index) for index in range(1025, 1050)]
    manager.api.get_data.side_effect = [
        {"results": {"albums": _group("albums", first, 25)}},
        {"results": {"albums": _group("albums", second, 50)}},
    ]
    result = await manager.search(TERM, [MediaType.ALBUM], 50)
    assert [item.item_id for item in result.albums] == first + second
    assert manager.api.get_data.await_args_list == [
        call(ENDPOINT, term=TERM, types="albums", limit=25),
        call(ENDPOINT, term=TERM, types="albums", limit=25, offset=25),
    ]


async def test_album_tracks_follows_all_native_pages(
    manager: AppleMusicMediaManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Album tracks follow the actual next offset even on short pages."""
    album_id = "1665303755"
    endpoint = f"catalog/au/albums/{album_id}/tracks"
    first = [str(index) for index in range(1000, 1050)]
    second = [str(index) for index in range(1050, 1102)]
    client = AppleMusicAPIClient(manager.provider)
    get_data = AsyncMock(
        side_effect=[
            {
                "data": [_item("songs", item_id) for item_id in first],
                "next": f"/v1/{endpoint}?offset=50",
            },
            {"data": [_item("songs", item_id) for item_id in second]},
            {"data": [_item("albums", album_id)]},
        ]
    )
    get_ratings = AsyncMock(return_value={})
    monkeypatch.setattr(client, "get_data", get_data)
    monkeypatch.setattr(client, "get_ratings", get_ratings)
    monkeypatch.setattr(manager, "api", client)

    tracks = await manager.get_album_tracks(album_id)

    assert [track.item_id for track in tracks] == first + second
    assert get_data.await_args_list == [
        call(endpoint, include="artists", limit=100, offset=0),
        call(endpoint, include="artists", limit=100, offset=50),
        call(f"catalog/au/albums/{album_id}", include="artists"),
    ]
    assert get_ratings.await_args_list == [
        call([album_id], MediaType.ALBUM),
        call(first + second, MediaType.TRACK),
    ]


async def test_catalogue_consumer_can_continue_past_fifty(
    manager: AppleMusicMediaManager,
) -> None:
    """The caller follows the provider's next link, including after 50 results."""
    pages = [[str(n) for n in range(start, min(start + 25, 62))] for start in (0, 25, 50)]
    manager.api.get_data.side_effect = [
        {"results": {"albums": _group("albums", pages[0], 25)}},
        {"results": {"albums": _group("albums", pages[1], 50)}},
        {"results": {"albums": _group("albums", pages[2])}},
    ]
    continuation = None
    ids = []
    for index in range(3):
        result = await manager.catalogue_search_page(TERM, "albums", continuation)
        ids.extend(row["item_id"] for row in result["items"])
        continuation = result["continuation"]
        assert result["more"] is (index < 2)
    assert ids == [item_id for page in pages for item_id in page]
    assert continuation is None
    assert manager.api.get_data.await_args_list == [
        call(ENDPOINT, term=TERM, types="albums", limit=25),
        call(ENDPOINT, term=TERM, types="albums", limit=25, offset=25),
        call(ENDPOINT, term=TERM, types="albums", limit=25, offset=50),
    ]


async def test_catalogue_consumer_rejects_cross_type_or_query_continuation(
    manager: AppleMusicMediaManager,
) -> None:
    """Do not fetch a continuation for a different search or media category."""
    for term, kind in ((TERM, "songs"), ("another query", "albums")):
        with pytest.raises(ResourceTemporarilyUnavailable):
            await manager.catalogue_search_page(term, kind, _next("albums", 25))
    manager.api.get_data.assert_not_awaited()


async def test_catalogue_consumer_missing_and_nonadvancing_pages(
    manager: AppleMusicMediaManager,
) -> None:
    """Never report a broken continuation as successful exhaustion."""
    manager.api.get_data.side_effect = [
        {"results": {}},
        {"results": {"albums": _group("albums", ["1"], 25)}},
    ]
    for _ in range(2):
        with pytest.raises(ResourceTemporarilyUnavailable):
            await manager.catalogue_search_page(TERM, "albums", _next("albums", 25))


async def test_catalogue_command_requires_visible_apple_instance() -> None:
    """The new command must reject hidden and non-Apple provider instances."""
    controller = MusicController.__new__(MusicController)
    controller.mass = Mock()
    controller.get_active_provider_instances = Mock(  # type: ignore[method-assign]
        return_value=["apple_music--visible", "other"]
    )
    provider = Mock()
    provider.domain = "apple_music"
    provider.media_manager.catalogue_search_page = AsyncMock(
        return_value={"items": [], "continuation": None, "more": False}
    )
    controller.mass.get_provider.return_value = provider
    with pytest.raises(InvalidProviderID):
        await controller.apple_catalogue_search_page("apple_music--hidden", TERM, "albums")
    controller.mass.get_provider.assert_not_called()
    result = await controller.apple_catalogue_search_page("apple_music--visible", TERM, "albums")
    assert result["more"] is False
    provider.media_manager.catalogue_search_page.assert_awaited_once_with(TERM, "albums", None)
    provider.domain = "other"
    with pytest.raises(InvalidProviderID):
        await controller.apple_catalogue_search_page("other", TERM, "albums")
    assert provider.media_manager.catalogue_search_page.await_count == 1


@pytest.mark.parametrize(
    "view", ["full-albums", "singles", "compilation-albums", "appears-on-albums"]
)
async def test_catalogue_artist_release_view(manager: AppleMusicMediaManager, view: str) -> None:
    """Use the exact authored view and continue without title-based classification."""
    endpoint = f"catalog/au/artists/158038/view/{view}"
    continuation = f"/v1/{endpoint}?offset=25&limit=25"
    manager.api.get_data.side_effect = [
        {"data": [_item("albums", "1665303755")], "next": continuation},
        {"data": [_item("albums", "1065975633")]},
    ]
    first = await manager.catalogue_artist_release_page("158038", view)
    assert first["items"][0]["item_id"] == "1665303755"
    assert first["continuation"] == continuation
    second = await manager.catalogue_artist_release_page("158038", view, continuation)
    assert second["items"][0]["item_id"] == "1065975633"
    assert second["more"] is False
    assert manager.api.get_data.await_args_list == [
        call(endpoint, limit=25),
        call(endpoint, limit=25, offset=25),
    ]


async def test_artist_release_view_rejects_cross_artist_or_view(
    manager: AppleMusicMediaManager,
) -> None:
    """A continuation cannot navigate to a different artist or release relationship."""
    for artist_id, view in (("123", "full-albums"), ("158038", "singles")):
        with pytest.raises(ResourceTemporarilyUnavailable):
            await manager.catalogue_artist_release_page(
                artist_id, view, "/v1/catalog/au/artists/158038/view/full-albums?offset=25"
            )
    manager.api.get_data.assert_not_awaited()


async def test_station_metadata_uses_documented_live_filter(
    manager: AppleMusicMediaManager,
) -> None:
    """Station metadata does not expose Apple playback credentials or fabricate details."""
    station = {
        "type": "stations",
        "id": "ra.123",
        "attributes": {
            "name": "Fixture Live",
            "isLive": True,
            "editorialNotes": {"short": "Authored note"},
            "playParams": {"stationHash": "not-exported"},
            "url": "https://music.apple.com/au/station/fixture/ra.123",
        },
    }
    manager.api.get_data.return_value = {"data": [station]}
    page = await manager.catalogue_station_metadata("live")
    assert page["items"][0]["station_id"] == "ra.123"
    assert page["items"][0]["is_live"] is True
    assert page["items"][0]["description"] == "Authored note"
    assert "not-exported" not in str(page)
    manager.api.get_data.assert_awaited_once_with(
        "catalog/au/stations", **{"filter[featured]": "apple-music-live-radio"}
    )


async def test_recent_stations_follow_apple_default_page_size(
    manager: AppleMusicMediaManager,
) -> None:
    """A native recent continuation retains Apple's default rather than inventing a limit."""
    station = {"type": "stations", "id": "ra.123", "attributes": {"name": "Fixture"}}
    continuation = "/v1/me/recent/radio-stations?offset=10"
    manager.api.get_data.side_effect = [
        {"data": [station], "next": continuation},
        {"data": []},
    ]
    first = await manager.catalogue_station_metadata("recent")
    assert first["items"][0]["description"] is None
    assert first["items"][0]["is_live"] is None
    assert first["continuation"] == continuation
    second = await manager.catalogue_station_metadata("recent", continuation=continuation)
    assert second["more"] is False
    assert manager.api.get_data.await_args_list == [
        call("me/recent/radio-stations"),
        call("me/recent/radio-stations", offset=10),
    ]


async def test_library_album_tracks_follow_native_offset(
    manager: AppleMusicMediaManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Library album relationships preserve their include and next offset."""
    endpoint = "me/library/albums/l.fixture/tracks"
    manager.api.get_data.side_effect = [
        {
            "data": [_item("library-songs", "i.first")],
            "next": f"/v1/{endpoint}?offset=1&limit=25&include=catalog%2Cartists",
        },
        {"data": [_item("library-songs", "i.second")]},
    ]
    monkeypatch.setattr(manager, "get_album", AsyncMock(return_value=None))
    manager.api.get_ratings = AsyncMock(return_value={})
    tracks = await manager.get_album_tracks("l.fixture")
    assert [track.item_id for track in tracks] == ["i.first", "i.second"]
    assert manager.api.get_data.await_args_list == [
        call(endpoint, include="catalog,artists", limit=100, offset=0),
        call(endpoint, include="catalog,artists", limit=25, offset=1),
    ]


@pytest.mark.parametrize(
    "next_path",
    [
        "/v1/catalog/au/albums/123/tracks?offset=0",
        "/v1/catalog/au/albums/456/tracks?offset=1",
        "/v1/catalog/au/albums/123/tracks?offset=1&include=catalog",
        "",
    ],
)
async def test_album_tracks_reject_invalid_continuation(
    manager: AppleMusicMediaManager, next_path: str
) -> None:
    """A malformed or nonadvancing cursor must not return a truncated album."""
    manager.api.get_data.return_value = {
        "data": [_item("songs", "1")],
        "next": next_path,
    }
    with pytest.raises(ResourceTemporarilyUnavailable):
        await manager.get_album_tracks("123")
    manager.api.get_data.assert_awaited_once()


@pytest.mark.parametrize("missing_page", [{}, {"data": []}])
async def test_album_tracks_reject_missing_promised_page(
    manager: AppleMusicMediaManager, missing_page: dict[str, Any]
) -> None:
    """Never cache incomplete results after a promised continuation."""
    manager.api.get_data.side_effect = [
        {
            "data": [_item("songs", "1")],
            "next": "/v1/catalog/au/albums/123/tracks?offset=1",
        },
        missing_page,
    ]
    with pytest.raises(ResourceTemporarilyUnavailable):
        await manager.get_album_tracks("123")
    assert manager.api.get_data.await_count == 2


async def test_recent_station_command_requires_visible_provider() -> None:
    """Personal history uses only the effective caller's authorised Apple instance."""
    controller = MusicController.__new__(MusicController)
    controller.mass = Mock()
    controller.get_active_provider_instances = Mock(  # type: ignore[method-assign]
        return_value=["apple_music--visible", "other"]
    )
    provider = Mock()
    provider.domain = "apple_music"
    provider.media_manager.catalogue_station_metadata = AsyncMock(
        return_value={"items": [], "more": False, "continuation": None}
    )
    controller.mass.get_provider.return_value = provider
    with pytest.raises(InvalidProviderID):
        await controller.apple_station_metadata("apple_music--hidden", "recent")
    controller.mass.get_provider.assert_not_called()
    await controller.apple_station_metadata("apple_music--visible", "recent")
    provider.media_manager.catalogue_station_metadata.assert_awaited_once_with(
        "recent", None, None
    )
    provider.domain = "other"
    with pytest.raises(InvalidProviderID):
        await controller.apple_station_metadata("other", "recent")
    assert provider.media_manager.catalogue_station_metadata.await_count == 1
