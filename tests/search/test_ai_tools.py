"""Pure contract tests for the opt-in AI discovery payload (Card 1 + Card 1R).

Card 1R adds the structured catalog discovery path (genre/media_type/artist/
year/limit filters over ``CatalogIndex.records``) that corrects the live-gate
failure where genre-style free-text queries returned nothing through the
title-matching search engine.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from custom_components.jellyfin_assist.ai_tools import (
    JMA_DISCOVER_MAX_ITEMS,
    build_discover_payload,
    discover_item_fields,
    discover_payload_from_manager,
    discover_records_from_outcome,
)
from custom_components.jellyfin_assist.search import CatalogUnavailableError
from custom_components.jellyfin_assist.search.catalog_index import CatalogIndex


def _item(
    item_id: str,
    name: str,
    media_type: str,
    genres: list[str],
    *,
    year: int | None = None,
    artists: list[str] | None = None,
    album_artist: str | None = None,
    album_artists: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "Id": item_id,
        "Name": name,
        "Type": media_type,
        "Genres": genres,
    }
    if year is not None:
        item["ProductionYear"] = year
    if artists is not None:
        item["Artists"] = artists
    if album_artist is not None:
        item["AlbumArtist"] = album_artist
    if album_artists is not None:
        item["AlbumArtists"] = album_artists
    return item


def _structured_catalog() -> CatalogIndex:
    """Fixture catalog for the Card 1R structured discovery tests.

    Mirrors live-catalog shapes: Movies tagged "Science Fiction", Series
    tagged with the variant name "Sci-Fi & Fantasy", Audio songs with string
    ``Artists``, a MusicAlbum with a string ``AlbumArtist`` plus dict-form
    ``AlbumArtists``, and an Episode. Build order is the deterministic
    discovery order (record ``position``).
    """
    return CatalogIndex.build(
        [
            _item("movie-scifi-1", "Arrival", "Movie", ["Science Fiction", "Drama"], year=2016),
            _item("movie-scifi-2", "Solaris", "Movie", ["Science Fiction"], year=1968),
            _item("movie-scifi-3", "Matrix", "Movie", ["Science Fiction", "Action"], year=1999),
            _item("movie-scifi-4", "Interstellar", "Movie", ["Science Fiction", "Drama"], year=2014),
            _item("movie-scifi-5", "Contact", "Movie", ["Science Fiction", "Drama"], year=1997),
            _item("movie-scifi-6", "Moon", "Movie", ["Science Fiction"], year=2009),
            _item("movie-scifi-7", "Alien", "Movie", ["Science Fiction", "Horror"], year=1979),
            _item("movie-scifi-8", "District 9", "Movie", ["Science Fiction"], year=2009),
            _item("movie-scifi-9", "Solaris Prime", "Movie", ["Science Fiction"], year=2021),
            _item("movie-comedy-1", "Absolutely Anything", "Movie", ["Comedy", "Fantasy"], year=2015),
            _item("movie-comedy-2", "Airplane", "Movie", ["Comedy"], year=1980),
            _item("series-scifi-1", "Battlestar Galactica", "Series", ["Sci-Fi & Fantasy"], year=2004),
            _item("series-scifi-2", "The Expanse", "Series", ["Sci-Fi & Fantasy", "Drama"], year=2015),
            _item("audio-rock-1", "Thunder Road", "Audio", ["Rock"], year=1975, artists=["Zeta Band"]),
            _item("audio-rock-2", "Highway Song", "Audio", ["Rock", "Classic Rock"], year=1983, artists=["Zeta Band"]),
            _item(
                "audio-soundtrack-1",
                "Theme From A Dream",
                "Audio",
                ["Soundtrack"],
                year=1982,
                album_artist="Solo Artist",
                album_artists=[{"Id": "artist-solo-1", "Name": "Solo Artist"}],
            ),
            _item("album-rock-1", "Zeta Band: The Best", "MusicAlbum", ["Rock"], year=2001, album_artist="Zeta Band"),
            _item("episode-1", "Pilot", "Episode", ["Drama"], year=2005),
        ]
    )


def _rock_index() -> CatalogIndex:
    return CatalogIndex.build(
        [
            _item("song-rock-1", "Rock Anthem", "Audio", ["Rock"]),
            _item("song-rock-2", "Rock Ballad", "Audio", ["Rock", "Soft Rock"]),
            _item("movie-scifi-1", "Space Odyssey", "Movie", ["Science Fiction"]),
        ]
    )


class _RankingManager:
    """Stub catalog manager exposing a real index and a recording search()."""

    def __init__(self, index: Any) -> None:
        self.index = index
        self.search_calls: list[str] = []

    def search(self, query: str):
        self.search_calls.append(query)
        return SimpleNamespace(outcome=self.index.search(query))


class _ErrorManager:
    """Duck-typed catalog manager whose search always raises."""

    def __init__(self, index: CatalogIndex | None, error: Exception | None = None) -> None:
        self.index = index
        self.error = error
        self.search_calls: list[str] = []

    def search(self, query: str, **kwargs: Any) -> Any:
        self.search_calls.append(query)
        if self.error is not None:
            raise self.error
        raise AssertionError("search should not have been called")


def test_discover_item_fields_maps_flat_catalog_fields() -> None:
    index = CatalogIndex.build([_item("song-1", "Static", "Audio", ["Hip-Hop", "Rap"])])
    record = index.get("song-1")
    assert record is not None

    fields = discover_item_fields(record)

    assert fields == {
        "id": "song-1",
        "name": "Static",
        "type": "Audio",
        "genre": ["Hip-Hop", "Rap"],
        "year": None,
    }


def test_discover_payload_unavailable_shape_has_no_items() -> None:
    payload = build_discover_payload(query="rock", available=False)

    assert payload == {
        "available": False,
        "similarity": "genre_family",
        "query": "rock",
        "count": 0,
        "items": [],
    }


def test_discover_payload_requires_query_when_available() -> None:
    payload = build_discover_payload(query="  ", available=True)

    assert payload["available"] is True
    assert payload["error"] == "query is required"
    assert payload["count"] == 0
    assert payload["items"] == []


def test_discover_payload_caps_items_at_maximum() -> None:
    items = [
        _item(f"song-{n}", f"Song {n}", "Audio", ["Rock"])
        for n in range(JMA_DISCOVER_MAX_ITEMS + 5)
    ]
    index = CatalogIndex.build(items)

    payload = build_discover_payload(
        query="rock", available=True, items=index.records
    )

    assert payload["count"] == JMA_DISCOVER_MAX_ITEMS
    assert len(payload["items"]) == JMA_DISCOVER_MAX_ITEMS


def test_discover_records_follow_ranked_order_without_duplicates() -> None:
    items = [
        _item(f"song-{n}", f"Rock Song {n}", "Audio", ["Rock"])
        for n in range(30)
    ]
    index = CatalogIndex.build(items)
    outcome = index.search("rock")

    records = discover_records_from_outcome(outcome, limit=JMA_DISCOVER_MAX_ITEMS)

    assert len(records) == JMA_DISCOVER_MAX_ITEMS
    ids = [record.item_id for record in records]
    assert len(set(ids)) == len(ids)
    assert all(item_id.startswith("song-") for item_id in ids)


def test_discover_payload_returns_flat_fields_for_genre_query() -> None:
    manager = _RankingManager(_rock_index())

    payload = discover_payload_from_manager(manager, "rock")

    assert payload["available"] is True
    assert payload["similarity"] == "genre_family"
    assert payload["query"] == "rock"
    ids = {item["id"] for item in payload["items"]}
    assert ids == {"song-rock-1", "song-rock-2"}
    assert payload["count"] == 2
    for item in payload["items"]:
        assert set(item) == {"id", "name", "type", "genre", "year"}
    first = next(item for item in payload["items"] if item["id"] == "song-rock-1")
    assert first == {
        "id": "song-rock-1",
        "name": "Rock Anthem",
        "type": "Audio",
        "genre": ["Rock"],
        "year": None,
    }


def test_discover_payload_empty_for_nonsense_query() -> None:
    manager = _RankingManager(_rock_index())

    payload = discover_payload_from_manager(manager, "xyzzy quux frobnicator")

    assert payload["available"] is True
    assert payload["count"] == 0
    assert payload["items"] == []


def test_discover_reports_unavailable_without_manager() -> None:
    payload = discover_payload_from_manager(None, "rock")

    assert payload["available"] is False
    assert payload["items"] == []


def test_discover_reports_unavailable_for_empty_index() -> None:
    manager = _ErrorManager(index=CatalogIndex.build([]))

    payload = discover_payload_from_manager(manager, "rock")

    assert payload["available"] is False
    assert manager.search_calls == []


def test_discover_reports_unavailable_when_search_unavailable() -> None:
    manager = _ErrorManager(
        index=_rock_index(),
        error=CatalogUnavailableError("catalog index is not available"),
    )

    payload = discover_payload_from_manager(manager, "rock")

    assert payload["available"] is False
    assert manager.search_calls == ["rock"]


def test_discover_never_raises_on_unexpected_search_error() -> None:
    manager = _ErrorManager(index=_rock_index(), error=RuntimeError("boom"))

    payload = discover_payload_from_manager(manager, "rock")

    assert payload["available"] is False
    assert payload["error"] == "catalog search failed"
    assert payload["items"] == []


# ---------------------------------------------------------------------------
# Card 1R — structured catalog discovery (corrects the failed live gate).
# ---------------------------------------------------------------------------


def test_structured_discovery_sci_fi_movies_mirror_failed_live_gate() -> None:
    """The corrected live-gate call: genre + media_type + limit returns real IDs.

    The live gate called ``jma.discover("Sci-Fi movies")`` and got nothing
    because the title-matching search engine cannot answer genre queries.
    The structured path filters ``CatalogIndex.records`` directly instead.
    """
    manager = _RankingManager(_structured_catalog())

    payload = discover_payload_from_manager(
        manager, "Sci-Fi movies", genre="Sci-Fi", media_type="movie", limit=5
    )

    assert payload["available"] is True
    assert payload["count"] == 5
    assert len(payload["items"]) == 5
    sf_movie_ids = {f"movie-scifi-{n}" for n in range(1, 10)}
    assert {item["id"] for item in payload["items"]} <= sf_movie_ids
    for item in payload["items"]:
        assert set(item) == {"id", "name", "type", "genre", "year"}
        assert item["type"] == "Movie"
        assert "Science Fiction" in item["genre"]
        assert isinstance(item["year"], int)
    # The structured path filters the index directly; title search must not run.
    assert manager.search_calls == []


def test_structured_discovery_echoes_query_and_applied_filters() -> None:
    manager = _RankingManager(_structured_catalog())

    payload = discover_payload_from_manager(
        manager, "top sci-fi", genre="Sci-Fi", media_type="movie", limit=3
    )

    # Query is echoed for context, never title-matched on the structured path.
    assert payload["query"] == "top sci-fi"
    # D6 honesty: explicit genre filtering reports its own similarity value.
    assert payload["similarity"] == "genre_filter"
    assert payload["filters"] == {"genre": "Sci-Fi", "media_type": "movie"}
    assert payload["count"] == 3
    assert manager.search_calls == []


def test_structured_discovery_without_filters_requires_query() -> None:
    manager = _RankingManager(_structured_catalog())

    payload = discover_payload_from_manager(manager, "")

    assert payload["available"] is True
    assert payload["error"] == "query is required"
    assert payload["count"] == 0
    assert payload["items"] == []
    assert manager.search_calls == []


def test_structured_discovery_genre_variant_equivalence() -> None:
    """Sci-Fi / sci-fi / SCIENCE FICTION / Sci Fi all resolve to the 9 SF movies."""
    manager = _RankingManager(_structured_catalog())

    for requested in ("Sci-Fi", "sci-fi", "SCIENCE FICTION", "Science Fiction", "Sci Fi"):
        payload = discover_payload_from_manager(
            manager, genre=requested, media_type="movie", limit=20
        )
        assert payload["count"] == 9, requested
        assert {item["id"] for item in payload["items"]} == {
            f"movie-scifi-{n}" for n in range(1, 10)
        }, requested


def test_structured_discovery_series_genre_variant() -> None:
    manager = _RankingManager(_structured_catalog())

    payload = discover_payload_from_manager(manager, genre="Sci-Fi", media_type="series")

    assert payload["count"] == 2
    assert {item["id"] for item in payload["items"]} == {"series-scifi-1", "series-scifi-2"}
    assert all("Sci-Fi & Fantasy" in item["genre"] for item in payload["items"])


def test_structured_discovery_audio_and_album_genre() -> None:
    manager = _RankingManager(_structured_catalog())

    payload = discover_payload_from_manager(manager, genre="Rock")
    assert payload["count"] == 3
    assert {item["id"] for item in payload["items"]} == {
        "audio-rock-1",
        "audio-rock-2",
        "album-rock-1",
    }

    audio_only = discover_payload_from_manager(manager, genre="Rock", media_type="audio")
    assert audio_only["count"] == 2

    album_only = discover_payload_from_manager(manager, genre="Rock", media_type="album")
    assert album_only["count"] == 1
    assert album_only["items"][0]["id"] == "album-rock-1"


def test_structured_discovery_artist_filter() -> None:
    manager = _RankingManager(_structured_catalog())

    payload = discover_payload_from_manager(manager, artist="zeta band")
    assert payload["count"] == 3
    assert {item["id"] for item in payload["items"]} == {
        "audio-rock-1",
        "audio-rock-2",
        "album-rock-1",
    }
    # Exact-filter similarity: no genre involved.
    assert payload["similarity"] == "exact_filter"

    # Dict-form AlbumArtists and string AlbumArtist both resolve.
    solo = discover_payload_from_manager(manager, artist="Solo Artist")
    assert solo["count"] == 1
    assert solo["items"][0]["id"] == "audio-soundtrack-1"

    # Conjunctive with media_type excludes the album.
    combo = discover_payload_from_manager(manager, artist="Zeta Band", media_type="audio")
    assert combo["count"] == 2

    # Exact-name equality only: no partial-artist matching.
    partial = discover_payload_from_manager(manager, artist="Zeta")
    assert partial["count"] == 0


def test_structured_discovery_year_filter() -> None:
    manager = _RankingManager(_structured_catalog())

    payload = discover_payload_from_manager(manager, year=1999)
    assert payload["count"] == 1
    assert payload["items"][0]["id"] == "movie-scifi-3"
    assert payload["similarity"] == "exact_filter"

    # String years coerce.
    coerced = discover_payload_from_manager(manager, year="2016")
    assert coerced["count"] == 1
    assert coerced["items"][0]["id"] == "movie-scifi-1"

    # Conjunctive genre + year.
    combo = discover_payload_from_manager(manager, genre="Sci-Fi", year=2016)
    assert combo["count"] == 1
    assert combo["items"][0]["id"] == "movie-scifi-1"
    assert combo["similarity"] == "genre_filter"

    # An invalid year is not a filter: falls back to the required-query error.
    invalid = discover_payload_from_manager(manager, year="not-a-year")
    assert invalid["error"] == "query is required"


def test_structured_discovery_default_limit_is_ten() -> None:
    manager = _RankingManager(_structured_catalog())

    # 11 matches (9 movies + 2 series); the default limit caps at 10.
    payload = discover_payload_from_manager(manager, genre="Sci-Fi")

    assert payload["count"] == 10
    assert payload["items"][0]["id"] == "movie-scifi-1"


def test_structured_discovery_limit_capped_and_invalid_values_handled() -> None:
    items = [
        _item(f"movie-cap-{n}", f"Cap Movie {n}", "Movie", ["Science Fiction"])
        for n in range(25)
    ]
    manager = _RankingManager(CatalogIndex.build(items))

    capped = discover_payload_from_manager(manager, genre="Sci-Fi", limit=50)
    assert capped["count"] == JMA_DISCOVER_MAX_ITEMS

    clamped = discover_payload_from_manager(manager, genre="Sci-Fi", limit=0)
    assert clamped["count"] == 1

    fallback = discover_payload_from_manager(manager, genre="Sci-Fi", limit="abc")
    assert fallback["count"] == 10  # JMA_DISCOVER_DEFAULT_LIMIT

    bool_limit = discover_payload_from_manager(manager, genre="Sci-Fi", limit=True)
    assert bool_limit["count"] == 10


def test_structured_discovery_limit_one_is_deterministic_first_match() -> None:
    manager = _RankingManager(_structured_catalog())

    payload = discover_payload_from_manager(manager, genre="Sci-Fi", limit=1)

    assert payload["count"] == 1
    # Deterministic position order: the first record in the index comes first.
    assert payload["items"][0]["id"] == "movie-scifi-1"


def test_structured_discovery_unknown_genre_returns_empty_without_error() -> None:
    manager = _RankingManager(_structured_catalog())

    payload = discover_payload_from_manager(manager, genre="Quantum Entanglement")

    assert payload["available"] is True
    assert payload["count"] == 0
    assert payload["items"] == []
    assert "error" not in payload
    assert manager.search_calls == []


def test_structured_discovery_unknown_media_type_returns_empty() -> None:
    manager = _RankingManager(_structured_catalog())

    payload = discover_payload_from_manager(manager, media_type="podcast")

    assert payload["available"] is True
    assert payload["count"] == 0


def test_structured_discovery_media_type_aliases() -> None:
    manager = _RankingManager(_structured_catalog())

    tv = discover_payload_from_manager(manager, media_type="TV Show")
    assert {item["id"] for item in tv["items"]} == {"series-scifi-1", "series-scifi-2"}

    film = discover_payload_from_manager(manager, media_type="film", limit=20)
    # Explicit limit so the default-10 cap does not hide the 11th movie.
    assert film["count"] == 11  # 9 Science Fiction + 2 Comedy movies
    assert all(item["type"] == "Movie" for item in film["items"])

    song = discover_payload_from_manager(manager, media_type="song")
    assert {item["id"] for item in song["items"]} == {
        "audio-rock-1",
        "audio-rock-2",
        "audio-soundtrack-1",
    }

    album = discover_payload_from_manager(manager, media_type="musicalbum")
    assert album["count"] == 1
    assert album["items"][0]["id"] == "album-rock-1"

    episode = discover_payload_from_manager(manager, media_type="episode")
    assert episode["count"] == 1
    assert episode["items"][0]["id"] == "episode-1"


def test_structured_discovery_unavailable_without_manager() -> None:
    payload = discover_payload_from_manager(None, genre="Sci-Fi", media_type="movie")

    assert payload["available"] is False
    assert payload["count"] == 0
    assert payload["items"] == []
    assert payload["filters"] == {"genre": "Sci-Fi", "media_type": "movie"}
    assert payload["similarity"] == "genre_filter"


def test_structured_discovery_unavailable_for_empty_index() -> None:
    manager = _RankingManager(CatalogIndex.build([]))

    payload = discover_payload_from_manager(manager, genre="Sci-Fi")

    assert payload["available"] is False
    assert payload["count"] == 0
    assert payload["items"] == []
    assert manager.search_calls == []


class _ExplodingRecord:
    """Record whose item access fails, proving the structured path never raises."""

    @property
    def item(self) -> dict[str, Any]:
        raise RuntimeError("boom")


class _PlainIndex:
    """Minimal index stub exposing a plain records list."""

    def __init__(self, records: list[Any]) -> None:
        self.records = records


def test_structured_discovery_never_raises_on_record_failure() -> None:
    manager = _RankingManager(_PlainIndex([_ExplodingRecord()]))

    payload = discover_payload_from_manager(manager, genre="Sci-Fi")

    assert payload["available"] is False
    assert payload["error"] == "catalog search failed"
    assert payload["items"] == []
    assert payload["filters"] == {"genre": "Sci-Fi"}


def test_live_gate_genre_query_title_path_empty_structured_path_returns_items() -> None:
    """Documents the Card 1R correction end to end.

    The live gate called ``jma.discover("Sci-Fi movies")`` (title path only)
    and got nothing; that behavior is preserved exactly. The corrected tool
    call adds structured filters and returns real movie IDs.
    """
    manager = _RankingManager(_structured_catalog())

    title_payload = discover_payload_from_manager(manager, "Sci-Fi movies")
    assert title_payload["count"] == 0  # old broken behavior, preserved exactly
    assert title_payload["similarity"] == "genre_family"

    structured_payload = discover_payload_from_manager(
        manager, "Sci-Fi movies", genre="Sci-Fi", media_type="movie", limit=5
    )
    assert structured_payload["count"] == 5
    assert structured_payload["items"][0]["id"] == "movie-scifi-1"


def test_title_path_unchanged_for_query_only_calls() -> None:
    manager = _RankingManager(_structured_catalog())

    payload = discover_payload_from_manager(manager, "Thunder Road")

    assert manager.search_calls == ["Thunder Road"]
    assert payload["available"] is True
    assert payload["similarity"] == "genre_family"
    assert "filters" not in payload
    assert payload["count"] == 1
    assert payload["items"][0]["id"] == "audio-rock-1"


def test_title_path_honors_explicit_limit() -> None:
    manager = _RankingManager(_rock_index())

    payload = discover_payload_from_manager(manager, "rock", limit=2)

    assert manager.search_calls == ["rock"]
    assert payload["count"] == 2
    assert payload["similarity"] == "genre_family"
    assert "filters" not in payload