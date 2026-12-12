"""Tests for opt-in JMAAI registration and the read-only jma.discover tool."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from tests.homeassistant.ha_stubs import (
    FakeEntry,
    FakeHass,
    HomeAssistantError,
    LLMContext,
    ToolInput,
    install_homeassistant_stubs,
)

install_homeassistant_stubs()

from custom_components.jellyfin_assist import async_setup_entry, async_unload_entry
from custom_components.jellyfin_assist.api import JellyfinConnectionInfo
from custom_components.jellyfin_assist.ai_tools import (
    JMA_AI_API_ID,
    JMA_AI_API_NAME,
    JMA_DISCOVER_TOOL_NAME,
    JMA_PLAY_TOOL_NAME,
    JMA_QUEUE_TOOL_NAME,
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


def structured_catalog_items() -> tuple[dict[str, Any], ...]:
    """Fixture for the Card 1R structured-discovery tool tests.

    Several Science Fiction movies (so a genre+media_type call is meaningful),
    a Series with the variant genre name, and an Audio song, all carrying a
    ProductionYear so the year filter has real data.
    """
    return (
        {
            "Id": "movie-sf-1",
            "Name": "Arrival",
            "Type": "Movie",
            "Genres": ["Science Fiction", "Drama"],
            "ProductionYear": 2016,
        },
        {
            "Id": "movie-sf-2",
            "Name": "Solaris",
            "Type": "Movie",
            "Genres": ["Science Fiction"],
            "ProductionYear": 1968,
        },
        {
            "Id": "movie-sf-3",
            "Name": "Matrix",
            "Type": "Movie",
            "Genres": ["Science Fiction", "Action"],
            "ProductionYear": 1999,
        },
        {
            "Id": "series-sf-1",
            "Name": "Battlestar",
            "Type": "Series",
            "Genres": ["Sci-Fi & Fantasy"],
            "ProductionYear": 2004,
        },
        {
            "Id": "song-rock-1",
            "Name": "Rock Anthem",
            "Type": "Audio",
            "Genres": ["Rock"],
            "ProductionYear": 1975,
        },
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
    assert [tool.name for tool in instance.tools] == [
        JMA_DISCOVER_TOOL_NAME,
        JMA_PLAY_TOOL_NAME,
        JMA_QUEUE_TOOL_NAME,
    ]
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


# --- Card 1R: structured catalog discovery through the registered tool. ---


def test_discover_tool_structured_genre_filter_returns_real_ids(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mirrors the failed live gate: a genre-style call now returns real IDs."""
    hass, runtime, entry = setup_entry(
        tmp_path,
        monkeypatch,
        items=structured_catalog_items(),
        options={"enable_ai_tools": True},
    )

    tool = discover_tool(registered_api(hass))
    result = run(
        tool.async_call(
            hass,
            ToolInput(
                JMA_DISCOVER_TOOL_NAME,
                {
                    "query": "Sci-Fi movies",
                    "genre": "Sci-Fi",
                    "media_type": "movie",
                    "limit": 5,
                },
            ),
            LLMContext(),
        )
    )

    assert result["available"] is True
    # Structured path reports its own honest similarity and echoes filters.
    assert result["similarity"] == "genre_filter"
    assert result["filters"] == {"genre": "Sci-Fi", "media_type": "movie"}
    # Query is echoed for context, not title-matched.
    assert result["query"] == "Sci-Fi movies"
    assert 0 < result["count"] <= 5
    ids = {item["id"] for item in result["items"]}
    assert ids <= {"movie-sf-1", "movie-sf-2", "movie-sf-3"}
    # Never fabricate: every returned id resolves in the live catalog index.
    index = entry.runtime_data.catalog_manager.index
    assert index is not None
    assert all(index.get(item_id) is not None for item_id in ids)
    for item in result["items"]:
        assert set(item) == {"id", "name", "type", "genre", "year"}
        assert item["type"] == "Movie"
        assert isinstance(item["year"], int)


def test_discover_tool_structured_media_type_only_reports_exact_filter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass, _runtime, _entry = setup_entry(
        tmp_path,
        monkeypatch,
        items=structured_catalog_items(),
        options={"enable_ai_tools": True},
    )

    tool = discover_tool(registered_api(hass))
    result = run(
        tool.async_call(
            hass,
            ToolInput(JMA_DISCOVER_TOOL_NAME, {"media_type": "audio"}),
            LLMContext(),
        )
    )

    assert result["available"] is True
    # No genre filter -> exact_filter similarity, not genre_filter.
    assert result["similarity"] == "exact_filter"
    assert result["filters"] == {"media_type": "audio"}
    assert {item["id"] for item in result["items"]} == {"song-rock-1"}


def test_discover_tool_coerces_malformed_args_without_raising(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HA dispatches tools without validating parameters; coerce, never raise."""
    hass, _runtime, _entry = setup_entry(
        tmp_path,
        monkeypatch,
        items=structured_catalog_items(),
        options={"enable_ai_tools": True},
    )

    tool = discover_tool(registered_api(hass))
    result = run(
        tool.async_call(
            hass,
            ToolInput(
                JMA_DISCOVER_TOOL_NAME,
                {
                    "genre": "Sci-Fi",
                    "media_type": "movie",
                    "year": "not-a-year",  # invalid -> dropped, not a filter
                    "limit": "xyz",  # invalid -> default
                },
            ),
            LLMContext(),
        )
    )

    assert isinstance(result, dict)
    assert result["available"] is True
    # The invalid year is ignored and the invalid limit falls back to the
    # default, so all three Science Fiction movies are still returned.
    assert result["count"] == 3
    assert all(item["type"] == "Movie" for item in result["items"])


# --- Card 3: toggle lifecycle, D10 rollback, and registration hardening. ---


def test_duplicate_registration_raises_homeassistant_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """code-reviewer carry-forward: the real HA registry rejects a duplicate
    API id with HomeAssistantError (homeassistant/helpers/llm.py raises
    ``HomeAssistantError(f"API {api.id} is already registered")``), not
    ValueError — the test stub must mirror the real exception. This pins the
    D10 hazard through the component's own error path: a reload that skips
    unload fails setup with the real exception, which is why
    ``async_unload_entry`` must invoke the stored unregister handle first
    (asserted in the lifecycle tests below)."""
    hass, _runtime, entry = setup_entry(
        tmp_path,
        monkeypatch,
        items=genre_catalog_items(),
        options={"enable_ai_tools": True},
    )

    with pytest.raises(HomeAssistantError, match="already registered"):
        run(async_setup_entry(hass, entry))


def test_unload_invokes_stored_unregister_handle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC10 (D10): unloading the config entry invokes the stored unregister
    handle exactly once; the JMAAI provider leaves the LLM registry and the
    consumed handle is cleared so a repeated unload cannot KeyError."""
    hass, runtime, entry = setup_entry(
        tmp_path,
        monkeypatch,
        items=genre_catalog_items(),
        options={"enable_ai_tools": True},
    )

    assert registered_api(hass) is not None  # before: registered
    calls: list[int] = []
    real_unregister = runtime.ai_tools_unregister
    assert real_unregister is not None

    def spy_unregister() -> None:
        calls.append(1)
        real_unregister()

    runtime.ai_tools_unregister = spy_unregister

    assert run(async_unload_entry(hass, entry)) is True

    assert calls == [1]  # the stored handle was invoked exactly once
    assert registered_api(hass) is None  # after: provider absent
    assert runtime.ai_tools_unregister is None  # consumed handle cleared


def test_reload_with_option_on_reregisters_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """code-reviewer carry-forward made explicit: with ``enable_ai_tools``
    still ON, an entry reload (unload + setup) must succeed. Before D10 was
    wired, ``async_unload_entry`` was a no-op, so the second setup died with
    the real registry's 'API jma_ai is already registered' HomeAssistantError."""
    hass, _runtime, entry = setup_entry(
        tmp_path,
        monkeypatch,
        items=genre_catalog_items(),
        options={"enable_ai_tools": True},
    )

    assert registered_api(hass) is not None
    assert run(async_unload_entry(hass, entry)) is True
    assert registered_api(hass) is None

    # Reload: same entry, option still ON.
    assert run(async_setup_entry(hass, entry)) is True

    api = registered_api(hass)
    assert api is not None
    instance = run(api.async_get_api_instance(LLMContext()))
    assert [tool.name for tool in instance.tools] == [
        JMA_DISCOVER_TOOL_NAME,
        JMA_PLAY_TOOL_NAME,
        JMA_QUEUE_TOOL_NAME,
    ]
    assert entry.runtime_data.ai_tools_unregister is not None


def test_toggle_off_reload_leaves_no_stale_provider(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC7/AC10 rollback path: enable_ai_tools ON -> option OFF -> reload.
    The unload step releases the provider through the stored handle, and the
    OFF setup does not re-register, so a stale JMAAI provider cannot survive
    a disable (D5/D10: rollback by config)."""
    hass, _runtime, entry = setup_entry(
        tmp_path,
        monkeypatch,
        items=genre_catalog_items(),
        options={"enable_ai_tools": True},
    )

    assert registered_api(hass) is not None

    # Simulate the options flow writing enable_ai_tools=False, then reload.
    entry.options = {"enable_ai_tools": False}
    assert run(async_unload_entry(hass, entry)) is True
    assert registered_api(hass) is None

    assert run(async_setup_entry(hass, entry)) is True
    assert registered_api(hass) is None
    assert entry.runtime_data.ai_tools_unregister is None


def test_double_unload_is_safe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real unregister pops without a default (KeyError on a second
    pop); clearing the stored handle after the first invocation keeps a
    repeated unload safe."""
    hass, _runtime, entry = setup_entry(
        tmp_path,
        monkeypatch,
        items=genre_catalog_items(),
        options={"enable_ai_tools": True},
    )

    assert run(async_unload_entry(hass, entry)) is True
    assert run(async_unload_entry(hass, entry)) is True
    assert registered_api(hass) is None


def test_unload_with_ai_tools_off_is_a_safe_noop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Toggle OFF: nothing was ever registered and no handle was stored;
    unload succeeds without touching the registry."""
    hass, runtime, entry = setup_entry(
        tmp_path,
        monkeypatch,
        items=genre_catalog_items(),
        options={},
    )

    assert registered_api(hass) is None
    assert runtime.ai_tools_unregister is None
    assert run(async_unload_entry(hass, entry)) is True
    assert registered_api(hass) is None


def test_unload_without_runtime_data_is_safe(tmp_path: Path) -> None:
    """Defensive: unload before setup completed (runtime_data still None,
    e.g. after a failed setup) must not crash — mirrors test_setup.py's
    test_unload_is_supported contract."""
    entry = FakeEntry("entry-1", entry_data(), options={"enable_ai_tools": True})
    hass = FakeHass(tmp_path, session=object(), entries=[entry])
    entry.runtime_data = None

    assert run(async_unload_entry(hass, entry)) is True