"""Catalog and media lookups for Apple Music."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import parse_qs, urlsplit

from music_assistant_models.enums import MediaType
from music_assistant_models.errors import (
    MediaNotFoundError,
    MusicAssistantError,
    ResourceTemporarilyUnavailable,
)
from music_assistant_models.media_items import (
    Album,
    Artist,
    Playlist,
    SearchResults,
    Track,
)

from music_assistant.controllers.cache import use_cache
from music_assistant.helpers.track_filter import filter_tracks

from .constants import ARTWORK_CACHE_EXPIRATION, PARSED_ITEM_CACHE_CHECKSUM
from .helpers.utils import is_catalog_id, is_library_id, translate_media_type_to_apple_type
from .parsers import (
    format_artwork_url,
    parse_album,
    parse_artist,
    parse_playlist,
    parse_station_as_playlist,
    parse_track,
)

if TYPE_CHECKING:
    from .provider import AppleMusicProvider


class AppleMusicMediaManager:
    """Handles catalog reads and search for Apple Music."""

    def __init__(self, provider: AppleMusicProvider) -> None:
        """Initialize media manager."""
        self.provider = provider
        self.mass = provider.mass
        self.instance_id = provider.instance_id
        self.domain = provider.domain
        self.api = provider.api_client
        self.logger = provider.logger

    @use_cache(cache_checksum="apple_catalogue_search_v2")
    async def search(
        self,
        search_query: str,
        media_types: list[MediaType] | None,
        limit: int = 5,
    ) -> SearchResults:
        """Return up to the requested number of genuine catalogue items per type."""
        searchresult = SearchResults()
        if not media_types or limit <= 0:
            return searchresult
        searchtypes = []
        if MediaType.ARTIST in media_types:
            searchtypes.append("artists")
        if MediaType.ALBUM in media_types:
            searchtypes.append("albums")
        if MediaType.TRACK in media_types:
            searchtypes.append("songs")
        if MediaType.PLAYLIST in media_types:
            searchtypes.append("playlists")
        if not searchtypes:
            return searchresult
        endpoint = f"catalog/{self.provider._storefront}/search"
        search_query = search_query.replace("'", "")
        page_size = min(limit, 25)
        response = await self.api.get_data(
            endpoint, term=search_query, types=",".join(searchtypes), limit=page_size
        )
        groups = self._search_groups(response)
        for searchtype in searchtypes:
            if searchtype not in groups:
                continue
            items = await self._collect_search_type(
                endpoint, search_query, searchtype, groups[searchtype], limit, page_size
            )
            if searchtype == "artists":
                searchresult.artists = [parse_artist(self.provider, item) for item in items]
            elif searchtype == "albums":
                searchresult.albums = [
                    cast("Album", parse_album(self.provider, item)) for item in items
                ]
            elif searchtype == "songs":
                searchresult.tracks = [parse_track(self.provider, item) for item in items]
            elif searchtype == "playlists":
                searchresult.playlists = [parse_playlist(self.provider, item) for item in items]
        return searchresult

    async def catalogue_search_page(
        self, search_query: str, searchtype: str, continuation: str | None = None
    ) -> dict[str, Any]:
        """Read one genuine Apple page without imposing a total result cap."""
        parsers = {
            "artists": parse_artist,
            "albums": parse_album,
            "songs": parse_track,
            "playlists": parse_playlist,
        }
        if searchtype not in parsers:
            raise ResourceTemporarilyUnavailable("Unsupported Apple catalogue type")
        term = search_query.strip().replace("/", " ").replace("'", "")
        if not term.strip() or len(term) > 200:
            raise ResourceTemporarilyUnavailable("Invalid Apple catalogue query")
        endpoint = f"catalog/{self.provider._storefront}/search"
        offset = 0
        page_size = 25
        if continuation is not None:
            if not isinstance(continuation, str) or len(continuation) > 2048:
                raise ResourceTemporarilyUnavailable("Invalid Apple catalogue continuation")
            offset = self._search_next_offset(continuation, endpoint, term, searchtype, 0)
            params = parse_qs(urlsplit(continuation).query)
            if "limit" in params:
                page_size = int(params["limit"][0])
        kwargs = {"offset": offset} if continuation is not None else {}
        response = await self.api.get_data(
            endpoint, term=term, types=searchtype, limit=page_size, **kwargs
        )
        groups = self._search_groups(response)
        if searchtype not in groups:
            if continuation is not None:
                raise ResourceTemporarilyUnavailable("Missing Apple catalogue continuation")
            return {"items": [], "continuation": None, "more": False}
        group = groups[searchtype]
        if not isinstance(group, dict) or not isinstance(group.get("data"), list):
            raise ResourceTemporarilyUnavailable("Invalid Apple catalogue search page")
        items = []
        seen: set[str] = set()
        for item in group["data"]:
            if not isinstance(item, dict) or item.get("type") != searchtype:
                raise ResourceTemporarilyUnavailable("Invalid Apple catalogue search item")
            item_id = item.get("id")
            if not isinstance(item_id, str) or not item_id:
                raise ResourceTemporarilyUnavailable("Missing Apple catalogue search identity")
            if item_id not in seen:
                seen.add(item_id)
                parsed = parsers[searchtype](self.provider, item)
                if parsed is not None:
                    items.append(parsed.to_dict())
        next_path = group.get("next")
        if next_path is not None:
            if not isinstance(next_path, str) or len(next_path) > 2048:
                raise ResourceTemporarilyUnavailable("Invalid Apple catalogue continuation")
            self._search_next_offset(next_path, endpoint, term, searchtype, offset)
        return {"items": items, "continuation": next_path, "more": next_path is not None}

    async def catalogue_artist_release_page(
        self, artist_id: str, view: str, continuation: str | None = None
    ) -> dict[str, Any]:
        """Read the artist's actual Apple-authored release relationship view."""
        if view not in {"full-albums", "singles", "compilation-albums", "appears-on-albums"}:
            raise ResourceTemporarilyUnavailable("Unsupported Apple artist release view")
        if re.fullmatch(r"[0-9]{1,20}", artist_id) is None:
            raise ResourceTemporarilyUnavailable("Apple catalogue artist identity required")
        endpoint = f"catalog/{self.provider._storefront}/artists/{artist_id}/view/{view}"
        offset = 0
        page_size = 25
        if continuation is not None:
            offset, page_size = self._artist_view_cursor(continuation, endpoint, 0)
        kwargs = {"offset": offset} if continuation is not None else {}
        response = await self.api.get_data(endpoint, limit=page_size, **kwargs)
        if not isinstance(response.get("data"), list):
            raise ResourceTemporarilyUnavailable("Incomplete Apple artist release view")
        items = []
        seen: set[str] = set()
        for item in response["data"]:
            if not isinstance(item, dict) or item.get("type") != "albums":
                raise ResourceTemporarilyUnavailable("Invalid Apple artist release")
            item_id = item.get("id")
            if not isinstance(item_id, str) or not item_id:
                raise ResourceTemporarilyUnavailable("Missing Apple artist release identity")
            if item_id not in seen:
                seen.add(item_id)
                parsed = parse_album(self.provider, item)
                if parsed is not None:
                    items.append(parsed.to_dict())
        next_path = response.get("next")
        if next_path is not None:
            self._artist_view_cursor(next_path, endpoint, offset)
        return {"items": items, "continuation": next_path, "more": next_path is not None}

    @staticmethod
    def _artist_view_cursor(
        continuation: object, endpoint: str, previous_offset: int
    ) -> tuple[int, int]:
        """Admit only a relative, advancing link for this artist and view."""
        error = "Invalid Apple artist release continuation"
        if not isinstance(continuation, str) or len(continuation) > 2048:
            raise ResourceTemporarilyUnavailable(error)
        try:
            url = urlsplit(continuation)
            params = parse_qs(url.query, keep_blank_values=True, strict_parsing=True)
        except ValueError as err:
            raise ResourceTemporarilyUnavailable(error) from err
        if (
            url.scheme
            or url.netloc
            or url.fragment
            or url.path != f"/v1/{endpoint}"
            or set(params) - {"offset", "limit"}
        ):
            raise ResourceTemporarilyUnavailable(error)
        offsets = params.get("offset", [])
        limits = params.get("limit", ["25"])
        if (
            len(offsets) != 1
            or re.fullmatch(r"[0-9]{1,12}", offsets[0]) is None
            or len(limits) != 1
            or re.fullmatch(r"[0-9]{1,3}", limits[0]) is None
            or not 1 <= int(limits[0]) <= 100
        ):
            raise ResourceTemporarilyUnavailable(error)
        offset = int(offsets[0])
        if offset <= previous_offset:
            raise ResourceTemporarilyUnavailable(error)
        return offset, int(limits[0])

    async def catalogue_station_metadata(
        self, surface: str, station_id: str | None = None, continuation: str | None = None
    ) -> dict[str, Any]:
        """Expose documented station metadata, not playback or stream credentials."""
        fixed: dict[str, str] = {}
        if surface == "live" and station_id is None:
            endpoint = f"catalog/{self.provider._storefront}/stations"
            fixed = {"filter[featured]": "apple-music-live-radio"}
        elif surface == "recent" and station_id is None:
            endpoint = "me/recent/radio-stations"
        elif (
            surface == "detail"
            and station_id is not None
            and re.fullmatch(r"ra\.[A-Za-z0-9_-][A-Za-z0-9._-]{0,195}", station_id)
            and continuation is None
        ):
            endpoint = f"catalog/{self.provider._storefront}/stations/{station_id}"
        else:
            raise ResourceTemporarilyUnavailable("Invalid Apple station metadata request")
        kwargs: dict[str, Any] = dict(fixed)
        offset = 0
        if continuation is not None:
            paging = self._relationship_cursor(continuation, endpoint, fixed, 0)
            offset = paging["offset"]
            kwargs.update(paging)
        response = await self.api.get_data(endpoint, **kwargs)
        if not isinstance(response.get("data"), list):
            raise ResourceTemporarilyUnavailable("Incomplete Apple station metadata")
        items = []
        seen: set[str] = set()
        for row in response["data"]:
            if not isinstance(row, dict) or row.get("type") != "stations":
                raise ResourceTemporarilyUnavailable("Invalid Apple station metadata")
            item_id = row.get("id")
            attrs = row.get("attributes")
            if (
                not isinstance(item_id, str)
                or not item_id.startswith("ra.")
                or not isinstance(attrs, dict)
                or not isinstance(attrs.get("name"), str)
                or not attrs["name"].strip()
                or (station_id is not None and item_id != station_id)
            ):
                raise ResourceTemporarilyUnavailable("Missing Apple station identity or name")
            if item_id in seen:
                continue
            seen.add(item_id)
            notes = attrs.get("editorialNotes")
            description = None
            if isinstance(notes, dict):
                description = next(
                    (
                        notes[key]
                        for key in ("standard", "short", "tagline")
                        if isinstance(notes.get(key), str) and notes[key].strip()
                    ),
                    None,
                )
            item = parse_station_as_playlist(self.provider, row).to_dict()
            # Export only presentation fields; no Apple playParams, stationHash or DRM data.
            items.append(
                {
                    "item": item,
                    "station_id": item_id,
                    "description": description,
                    "is_live": attrs["isLive"] if type(attrs.get("isLive")) is bool else None,
                    "catalogue_url": attrs.get("url")
                    if isinstance(attrs.get("url"), str)
                    else None,
                }
            )
        next_path = response.get("next")
        if next_path is not None:
            if surface == "detail":
                raise ResourceTemporarilyUnavailable("Unexpected Apple station detail continuation")
            self._relationship_cursor(next_path, endpoint, fixed, offset)
        return {"items": items, "continuation": next_path, "more": next_path is not None}

    @staticmethod
    def _relationship_cursor(
        continuation: object,
        endpoint: str,
        fixed: dict[str, str],
        previous_offset: int,
        *,
        error: str = "Invalid Apple station continuation",
    ) -> dict[str, int]:
        """Validate Apple relationship paging against fixed endpoint and query parameters."""
        if not isinstance(continuation, str) or len(continuation) > 2048:
            raise ResourceTemporarilyUnavailable(error)
        try:
            url = urlsplit(continuation)
            params = parse_qs(url.query, keep_blank_values=True, strict_parsing=True)
        except ValueError as err:
            raise ResourceTemporarilyUnavailable(error) from err
        if (
            url.scheme
            or url.netloc
            or url.fragment
            or url.path != f"/v1/{endpoint}"
            or set(params) - (set(fixed) | {"offset", "limit"})
            or any(params.get(key, [value]) != [value] for key, value in fixed.items())
        ):
            raise ResourceTemporarilyUnavailable(error)
        offsets = params.get("offset", [])
        if len(offsets) != 1 or re.fullmatch(r"[0-9]{1,12}", offsets[0]) is None:
            raise ResourceTemporarilyUnavailable(error)
        offset = int(offsets[0])
        if offset <= previous_offset:
            raise ResourceTemporarilyUnavailable(error)
        result = {"offset": offset}
        if "limit" in params:
            limits = params["limit"]
            if (
                len(limits) != 1
                or re.fullmatch(r"[0-9]{1,3}", limits[0]) is None
                or not 1 <= int(limits[0]) <= 100
            ):
                raise ResourceTemporarilyUnavailable(error)
            result["limit"] = int(limits[0])
        return result

    @staticmethod
    def _search_groups(response: dict[str, Any]) -> dict[str, Any]:
        """Do not cache missing/malformed response envelopes as empty search results."""
        groups = response.get("results")
        if not isinstance(groups, dict):
            raise ResourceTemporarilyUnavailable("Invalid Apple catalogue search response")
        return groups

    async def _collect_search_type(
        self,
        endpoint: str,
        term: str,
        searchtype: str,
        group: Any,
        limit: int,
        page_size: int,
    ) -> list[dict[str, Any]]:
        """Follow only an advancing Apple-issued continuation for the selected type."""
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        offset = 0
        # Bound extra requests even if Apple keeps returning duplicates or empty pages.
        for _ in range(9):
            if not isinstance(group, dict) or not isinstance(group.get("data"), list):
                raise ResourceTemporarilyUnavailable("Invalid Apple catalogue search page")
            for item in group["data"]:
                if not isinstance(item, dict) or item.get("type") != searchtype:
                    raise ResourceTemporarilyUnavailable("Invalid Apple catalogue search item")
                item_id = item.get("id")
                if not isinstance(item_id, str) or not item_id:
                    raise ResourceTemporarilyUnavailable("Missing Apple catalogue search identity")
                if item_id not in seen:
                    seen.add(item_id)
                    items.append(item)
                    if len(items) == limit:
                        return items
            next_path = group.get("next")
            if next_path is None:
                return items
            offset = self._search_next_offset(next_path, endpoint, term, searchtype, offset)
            if _ == 8:
                break
            response = await self.api.get_data(
                endpoint, term=term, types=searchtype, limit=page_size, offset=offset
            )
            groups = self._search_groups(response)
            # A promised continuation must not silently turn into a missing group.
            if searchtype not in groups:
                raise ResourceTemporarilyUnavailable("Missing Apple catalogue continuation")
            group = groups[searchtype]
        raise ResourceTemporarilyUnavailable("Apple catalogue search page budget exhausted")

    @staticmethod
    def _search_next_offset(
        next_path: object, endpoint: str, term: str, searchtype: str, previous_offset: int
    ) -> int:
        """Validate the same storefront, search term, type and forward-only offset."""
        error = "Invalid Apple catalogue search continuation"
        if not isinstance(next_path, str):
            raise ResourceTemporarilyUnavailable(error)
        try:
            url = urlsplit(next_path)
            params = parse_qs(url.query, keep_blank_values=True, strict_parsing=True)
        except ValueError as err:
            raise ResourceTemporarilyUnavailable(error) from err
        if (
            url.scheme
            or url.netloc
            or url.fragment
            or url.path != f"/v1/{endpoint}"
            or set(params) - {"term", "types", "offset", "limit"}
            or params.get("term") != [term]
            or params.get("types") != [searchtype]
        ):
            raise ResourceTemporarilyUnavailable(error)
        offsets = params.get("offset", [])
        if len(offsets) != 1 or re.fullmatch(r"[0-9]{1,12}", offsets[0]) is None:
            raise ResourceTemporarilyUnavailable(error)
        offset = int(offsets[0])
        if offset <= previous_offset:
            raise ResourceTemporarilyUnavailable(error)
        if "limit" in params:
            limits = params["limit"]
            if (
                len(limits) != 1
                or re.fullmatch(r"[0-9]{1,2}", limits[0]) is None
                or not 1 <= int(limits[0]) <= 25
            ):
                raise ResourceTemporarilyUnavailable(error)
        return offset

    @use_cache(cache_checksum=PARSED_ITEM_CACHE_CHECKSUM)
    async def get_artist(self, prov_artist_id: str) -> Artist:
        """Get full artist details by id."""
        endpoint = f"catalog/{self.provider._storefront}/artists/{prov_artist_id}"
        response = await self.api.get_data(endpoint, extend="editorialNotes")
        return cast("Artist", parse_artist(self.provider, response["data"][0]))

    @use_cache(cache_checksum=PARSED_ITEM_CACHE_CHECKSUM)
    async def get_album(self, prov_album_id: str) -> Album:
        """Get full album details by id."""
        if is_library_id(prov_album_id):
            endpoint = f"me/library/albums/{prov_album_id}"
            response = await self.api.get_data(endpoint, include="catalog,artists")
        else:
            endpoint = f"catalog/{self.provider._storefront}/albums/{prov_album_id}"
            response = await self.api.get_data(endpoint, include="artists")
        rating_response = await self.api.get_ratings([prov_album_id], MediaType.ALBUM)
        is_favourite = rating_response.get(prov_album_id)
        return cast("Album", parse_album(self.provider, response["data"][0], is_favourite))

    @use_cache(cache_checksum=PARSED_ITEM_CACHE_CHECKSUM)
    async def get_track(self, prov_track_id: str) -> Track:
        """Get full track details by id."""
        endpoint = f"catalog/{self.provider._storefront}/songs/{prov_track_id}"
        response = await self.api.get_data(endpoint, include="artists,albums")
        rating_response = await self.api.get_ratings([prov_track_id], MediaType.TRACK)
        is_favourite = rating_response.get(prov_track_id)
        return parse_track(self.provider, response["data"][0], is_favourite)

    async def get_playlist(
        self,
        prov_playlist_id: str,
        is_favourite: bool = False,
        can_edit_hint: bool | None = None,
        library_id_override: str | None = None,
    ) -> Playlist:
        """Get full playlist details by id."""
        return await self._get_regular_playlist(
            prov_playlist_id,
            is_favourite,
            can_edit_hint=can_edit_hint,
            library_id_override=library_id_override,
        )

    @use_cache(ARTWORK_CACHE_EXPIRATION, cache_checksum=PARSED_ITEM_CACHE_CHECKSUM)
    async def get_artwork_url(self, media_type: str, prov_item_id: str) -> str | None:
        """
        Return the current artwork URL for the given item, if any.

        Blobstore artwork URLs are presigned with a limited lifetime, so they are
        resolved on demand (and cached well below the signature lifetime) instead
        of being persisted anywhere.

        :param media_type: The media type value of the artwork token (album/track/...).
        :param prov_item_id: The provider item id of the item the artwork belongs to.
        """
        try:
            apple_type = translate_media_type_to_apple_type(MediaType(media_type))
        except ValueError, MusicAssistantError:
            return None
        # playlists use globalId ("pl.") catalog ids; all other types use the
        # library id format to tell library and catalog items apart
        if media_type == MediaType.PLAYLIST.value:
            in_library = not is_catalog_id(prov_item_id)
        else:
            in_library = is_library_id(prov_item_id)
        if in_library:
            endpoint = f"me/library/{apple_type}/{prov_item_id}"
        else:
            endpoint = f"catalog/{self.provider._storefront}/{apple_type}/{prov_item_id}"
        response = await self.api.get_data(endpoint, include="catalog")
        item_obj = response["data"][0]
        attributes = item_obj.get("attributes") or {}
        if not attributes.get("artwork"):
            # library items may only carry artwork on their catalog counterpart
            catalog_data = item_obj.get("relationships", {}).get("catalog", {}).get("data") or []
            if catalog_data:
                attributes = catalog_data[0].get("attributes") or {}
        return format_artwork_url(attributes)

    @use_cache(cache_checksum=PARSED_ITEM_CACHE_CHECKSUM)
    async def _get_regular_playlist(
        self,
        prov_playlist_id: str,
        is_favourite: bool = False,
        can_edit_hint: bool | None = None,
        library_id_override: str | None = None,
    ) -> Playlist:
        """Fetch and cache details for a regular (non-station) playlist."""
        if not is_catalog_id(prov_playlist_id):
            endpoint = f"me/library/playlists/{prov_playlist_id}"
        else:
            endpoint = f"catalog/{self.provider._storefront}/playlists/{prov_playlist_id}"
        response = await self.api.get_data(endpoint)
        return parse_playlist(
            self.provider,
            response["data"][0],
            is_favourite,
            can_edit_hint=can_edit_hint,
            library_id_override=library_id_override,
        )

    @use_cache(
        cache_checksum=f"{PARSED_ITEM_CACHE_CHECKSUM}:complete-album-tracks-v2",
        allow_expired_cache=True,
    )
    async def get_album_tracks(self, prov_album_id: str) -> list[Track]:
        """Get every available album track in provider order."""
        if is_library_id(prov_album_id):
            endpoint = f"me/library/albums/{prov_album_id}/tracks"
            include = "catalog,artists"
        else:
            endpoint = f"catalog/{self.provider._storefront}/albums/{prov_album_id}/tracks"
            include = "artists"
        rows = await self._album_track_rows(endpoint, include)
        album = await self.get_album(prov_album_id)
        track_ids = [track_obj["id"] for track_obj in rows if "id" in track_obj]
        rating_response = await self.api.get_ratings(track_ids, MediaType.TRACK)
        tracks = []
        for track_obj in rows:
            if "id" not in track_obj:
                continue
            track = parse_track(self.provider, track_obj, rating_response.get(track_obj["id"]))
            track.album = album
            tracks.append(track)
        return tracks

    async def _album_track_rows(self, endpoint: str, include: str) -> list[dict[str, Any]]:
        """Follow Apple's actual album relationship continuation, not a guessed stride."""
        rows: list[dict[str, Any]] = []
        offset = 0
        limit = 100
        while True:
            response = await self.api.get_data(
                endpoint, include=include, limit=limit, offset=offset
            )
            page = response.get("data")
            if not isinstance(page, list) or (offset and not page):
                raise ResourceTemporarilyUnavailable("Incomplete Apple album track page")
            if any(
                not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"]
                for row in page
            ):
                raise ResourceTemporarilyUnavailable("Invalid Apple album track identity")
            rows.extend(page)
            continuation = response.get("next")
            if continuation is None:
                return rows
            if not page:
                raise ResourceTemporarilyUnavailable("Empty Apple album continuation page")
            paging = self._relationship_cursor(
                continuation,
                endpoint,
                {"include": include},
                offset,
                error="Invalid Apple album track continuation",
            )
            offset = paging["offset"]
            limit = paging.get("limit", limit)

    async def get_playlist_tracks(self, prov_playlist_id: str, page: int = 0) -> list[Track]:
        """Get all playlist tracks for given playlist id."""
        if prov_playlist_id.startswith("ra."):
            if page > 0:
                return []
            return await self._get_station_tracks(prov_playlist_id)
        return await self._get_playlist_tracks_cached(prov_playlist_id, page)

    @use_cache(3600 * 3, cache_checksum=PARSED_ITEM_CACHE_CHECKSUM)
    async def _get_playlist_tracks_cached(
        self, prov_playlist_id: str, page: int = 0
    ) -> list[Track]:
        """Fetch and cache tracks for a regular (non-station) playlist."""
        if is_catalog_id(prov_playlist_id):
            endpoint = f"catalog/{self.provider._storefront}/playlists/{prov_playlist_id}/tracks"
        else:
            endpoint = f"me/library/playlists/{prov_playlist_id}/tracks"
        result: list[Track] = []
        page_size = 100
        offset = page * page_size
        response = await self.api.get_data(
            endpoint, include="artists,catalog", limit=page_size, offset=offset
        )
        if not response or "data" not in response:
            return result
        playlist_track_ids = [track["id"] for track in response["data"] if track and track["id"]]
        rating_response = await self.api.get_ratings(playlist_track_ids, MediaType.TRACK)
        for index, track in enumerate(response["data"]):
            if track and track["id"]:
                is_favourite = rating_response.get(track["id"])
                parsed_track = parse_track(self.provider, track, is_favourite)
                parsed_track.position = offset + index + 1
                result.append(parsed_track)
        return result

    async def _get_station_tracks(self, station_id: str) -> list[Track]:
        """Fetch the next batch of tracks for a radio station."""
        tracks = await self._fetch_station_tracks(station_id)
        if not tracks:
            # Apple may rotate station IDs for personal stations; try to resolve the current one.
            fresh_id = await self.provider.recommendation_manager.resolve_station_id(station_id)
            if fresh_id and fresh_id != station_id:
                self.logger.debug(
                    "Station ID %s appears stale, retrying with refreshed ID %s",
                    station_id,
                    fresh_id,
                )
                tracks = await self._fetch_station_tracks(fresh_id)
        return filter_tracks(tracks)

    async def _fetch_station_tracks(self, station_id: str) -> list[Track]:
        """Fetch tracks for a station ID from the Apple Music API."""
        response = await self.api.post_data(
            f"me/stations/next-tracks/{station_id}", include="artists"
        )
        tracks = response.get("data", [])
        if not tracks:
            self.logger.debug(
                "No tracks returned for station_id=%s; errors=%s",
                station_id,
                response.get("errors"),
            )
            return []
        track_ids = [t["id"] for t in tracks if t and t.get("id")]
        rating_response = await self.api.get_ratings(track_ids, MediaType.TRACK)
        return [
            parse_track(self.provider, t, rating_response.get(t["id"]))
            for t in tracks
            if t and t.get("id")
        ]

    @use_cache(3600 * 24 * 7, cache_checksum=PARSED_ITEM_CACHE_CHECKSUM, allow_expired_cache=True)
    async def get_artist_albums(self, prov_artist_id: str) -> list[Album]:
        """Get a list of all albums for the given artist."""
        endpoint = f"catalog/{self.provider._storefront}/artists/{prov_artist_id}/albums"
        try:
            response = await self.api.get_all_items(endpoint)
        except MediaNotFoundError:
            self.logger.info("No albums found for artist %s", prov_artist_id)
            return []
        album_ids = [album["id"] for album in response if album["id"]]
        rating_response = await self.api.get_ratings(album_ids, MediaType.ALBUM)
        albums = []
        for album in response:
            if not album["id"]:
                continue
            parsed = parse_album(self.provider, album, rating_response.get(album["id"]))
            if parsed:
                albums.append(cast("Album", parsed))
        return albums

    @use_cache(3600 * 24 * 7, cache_checksum=PARSED_ITEM_CACHE_CHECKSUM, allow_expired_cache=True)
    async def get_artist_toptracks(self, prov_artist_id: str) -> list[Track]:
        """Get a list of 10 most popular tracks for the given artist."""
        endpoint = f"catalog/{self.provider._storefront}/artists/{prov_artist_id}/view/top-songs"
        try:
            response = await self.api.get_data(endpoint)
        except MediaNotFoundError:
            self.logger.info("No top tracks found for artist %s", prov_artist_id)
            return []
        track_ids = [track["id"] for track in response["data"] if track["id"]]
        rating_response = await self.api.get_ratings(track_ids, MediaType.TRACK)
        return [
            parse_track(self.provider, track, rating_response.get(track["id"]))
            for track in response["data"]
            if track["id"]
        ]
