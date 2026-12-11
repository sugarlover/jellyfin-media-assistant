"""Tests for opt-in JMAAI registration and the read-only jma.discover tool."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from tests.homeassistant.ha_stubs import (
    FakeEntry,
    FakeHass,
    LLMContext,
    ToolInput,
    install_homeassistant_stubs,
)

install_homeassistant_stubs()

from custom_components.jellyfin_assist import async_setup_entry
from custom_components.jellyfin_assist.api import JellyfinConnectionInfo
from custom_components.jellyfin_assist.ai_tools import (
    JMA_AI_API_ID,
    JMA_AI_API_NAME,
    JMA_DISCOVER_TOOL_NAME,
)
from custom_components.jellyfin_assist.search import (
    DEFAULT_CATALOG_MEDIA_TYPES,
    CatalogCacheDocument,
    CatalogCacheStore,
    CatalogLoadStopReason,
    CatalogSnapshot,
)


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def entry_data() -> dict[str, Any]:
    return {
        "server_url": "http://jellyfin.local:8096",
        "api_key": "***",
        "user_id": "USER-1",
        "verify_ssl": True,
    }


def connection_info() -> JellyfinConnectionInfo:
    return JellyfinConnectionInfo(
        server_id="server",
        server_name="Jellyfin",
        server_version="10.11.11",
        user_id="USER-1",
        user_name="Example User",
    )


def write_catalog_cache(
    tmp_path: Path,
    items: tuple[dict[str, Any], ...],
    entry_id: str = "entry-1",
) -> None:
    path = tmp_path / ".storage" / "jellyfin_assist" / f"catalog-{entry_id}.json"
    snapshot = CatalogSnapshot(
        requested_types=DEFAULT_CATALOG_MEDIA_TYPES,
        items=items,
        pages=(),
        raw_item_count=len(items),
        duplicate_item_count=0,
        missing_id_count=0,
        server_overflow_item_count=0,
        stop_reason=CatalogLoadStopReason.COMPLETE,
    )
    CatalogCacheStore(path).write(
        CatalogCacheDocument(
            identity="http://jellyfin.local:8096:user-1",
            created_at=1000.0,
            snapshot=snapshot,
        )
    )


def genre_catalog_items() -> tuple[dict[str, Any], ...]:
    return (
        {"Id": "song-rock-1", "Name": "Rock Anthem", "Type": "Audio", "Genres": ["Rock"]},
        {"Id": "song-rock-2", "Name": "Rock Ballad", "Type": "Audio", "Genres": ["Rock", "Soft Rock"]},
        {"Id": "movie-scifi-1", "Name": "Space Odyssey", "Type": "Movie", "Genres": ["Science Fiction"]},
    )


def patched_validate(monkeypatch: pytest.MonkeyPatch) -> None:
    async def validate(self: Any, user_id: str) -> JellyfinConnectionInfo:
        return connection_info()

    monkeypatch.setattr(
        "custom_components.jellyfin_assist.api.JellyfinApiClient.async_validate_connection",
        validate,
    )


def setup_entry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    items: tuple[dict[str, Any], ...],
    options: dict[str, Any],
) -> tuple[Any, Any, FakeEntry]:
    patched_validate(monkeypatch)
    write_catalog_cache(tmp_path, items)
    entry = FakeEntry("entry-1", entry_data(), options=options)
    hass = FakeHass(tmp_path, session=object(), entries=[entry])
    assert run(async_setup_entry(hass, entry)) is True
    return hass, entry.runtime_data, entry


def registered_api(hass: Any) -> Any:
    return hass.data.get("llm_apis", {}).get(JMA_AI_API_ID)


def discover_tool(api: Any) -> Any:
    instance = run(api.async_get_api_instance(LLMContext()))
    tools = {tool.name: tool for tool in instance.tools}
    assert JMA_DISCOVER_TOOL_NAME in tools
    return tools[JMA_DISCOVER_TOOL_NAME]


def test_ai_api_registers_when_option_enabled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass, runtime, entry = setup_entry(
        tmp_path,
        monkeypatch,
        items=genre_catalog_items(),
        options={"enable_ai_tools": True},
    )

    api = registered_api(hass)
    assert api is not None
    assert api.name == JMA_AI_API_NAME
    assert runtime.ai_tools_unregister is not None
    assert entry.runtime_data.ai_tools_unregister is not None

    instance = run(api.async_get_api_instance(LLMContext()))
    assert [tool.name for tool in instance.tools] == [JMA_DISCOVER_TOOL_NAME]
    assert "genre_family" in instance.tools[0].description
    assert "Audio-only" in instance.tools[0].description
    assert "jma.discover" in instance.api_prompt


def test_ai_api_absent_when_option_disabled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass, runtime, _entry = setup_entry(
        tmp_path,
        monkeypatch,
        items=genre_catalog_items(),
        options={},
    )

    assert registered_api(hass) is None
    assert runtime.ai_tools_unregister is None


def test_ai_api_absent_when_option_explicitly_off(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass, runtime, _entry = setup_entry(
        tmp_path,
        monkeypatch,
        items=genre_catalog_items(),
        options={"enable_ai_tools": False},
    )

    assert registered_api(hass) is None
    assert runtime.ai_tools_unregister is None


def test_unregister_handle_removes_registered_api(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass, runtime, _entry = setup_entry(
        tmp_path,
        monkeypatch,
        items=genre_catalog_items(),
        options={"enable_ai_tools": True},
    )

    assert registered_api(hass) is not None
    runtime.ai_tools_unregister()
    assert registered_api(hass) is None


def test_discover_tool_returns_real_catalog_ids_for_genre_query(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass, runtime, entry = setup_entry(
        tmp_path,
        monkeypatch,
        items=genre_catalog_items(),
        options={"enable_ai_tools": True},
    )

    tool = discover_tool(registered_api(hass))
    result = run(
        tool.async_call(hass, ToolInput(JMA_DISCOVER_TOOL_NAME, {"query": "rock"}), LLMContext())
    )

    assert result["available"] is True
    assert result["similarity"] == "genre_family"
    assert result["query"] == "rock"
    assert result["count"] == len(result["items"])
    assert 0 < result["count"] <= 20
    ids = {item["id"] for item in result["items"]}
    # Never fabricate: every returned id resolves in the live catalog index.
    index = entry.runtime_data.catalog_manager.index
    assert index is not None
    assert all(index.get(item_id) is not None for item_id in ids)
    # The genre query surfaces the rock songs and not the unrelated movie.
    assert ids & {"song-rock-1", "song-rock-2"}
    assert "movie-scifi-1" not in ids
    for item in result["items"]:
        assert set(item) == {"id", "name", "type", "genre", "year"}


def test_discover_tool_returns_empty_items_for_nonsense_query(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass, _runtime, _entry = setup_entry(
        tmp_path,
        monkeypatch,
        items=genre_catalog_items(),
        options={"enable_ai_tools": True},
    )

    tool = discover_tool(registered_api(hass))
    result = run(
        tool.async_call(
            hass,
            ToolInput(JMA_DISCOVER_TOOL_NAME, {"query": "xyzzy quux frobnicator"}),
            LLMContext(),
        )
    )

    assert result["available"] is True
    assert result["count"] == 0
    assert result["items"] == []


def test_discover_tool_reports_unavailable_for_empty_index(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass, _runtime, _entry = setup_entry(
        tmp_path,
        monkeypatch,
        items=(),
        options={"enable_ai_tools": True},
    )

    tool = discover_tool(registered_api(hass))
    result = run(
        tool.async_call(hass, ToolInput(JMA_DISCOVER_TOOL_NAME, {"query": "rock"}), LLMContext())
    )

    assert result["available"] is False
    assert result["count"] == 0
    assert result["items"] == []


def test_discover_tool_requires_query(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass, _runtime, _entry = setup_entry(
        tmp_path,
        monkeypatch,
        items=genre_catalog_items(),
        options={"enable_ai_tools": True},
    )

    tool = discover_tool(registered_api(hass))
    result = run(tool.async_call(hass, ToolInput(JMA_DISCOVER_TOOL_NAME, {}), LLMContext()))

    assert result["available"] is True
    assert result["error"] == "query is required"
    assert result["items"] == []