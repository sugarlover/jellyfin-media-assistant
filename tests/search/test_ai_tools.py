"""Pure contract tests for the opt-in AI discovery payload (Card 1)."""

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


def _item(item_id: str, name: str, media_type: str, genres: list[str]) -> dict[str, Any]:
    return {"Id": item_id, "Name": name, "Type": media_type, "Genres": genres}


def _rock_index() -> CatalogIndex:
    return CatalogIndex.build(
        [
            _item("song-rock-1", "Rock Anthem", "Audio", ["Rock"]),
            _item("song-rock-2", "Rock Ballad", "Audio", ["Rock", "Soft Rock"]),
            _item("movie-scifi-1", "Space Odyssey", "Movie", ["Science Fiction"]),
        ]
    )


class _RankingManager:
    """Duck-typed catalog manager whose search returns a real outcome."""

    def __init__(self, index: CatalogIndex) -> None:
        self.index = index
        self.search_calls: list[str] = []

    def search(self, query: str, **kwargs: Any) -> Any:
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