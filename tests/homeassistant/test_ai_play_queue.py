"""Tests for Card 2: the ``jma.play`` and ``jma.queue`` AI tools (TDD).

Acceptance criteria covered (card t_a3944768, plan rev-4, gate PASSED on
Card 1R ``d380df3``):

* AC2  two-stage ID validation (D7): valid / missing / stale; a missing or
       stale id yields ``valid=false`` + ``missing_ids``/``stale_ids`` and
       ZERO queue-service calls (validation precedes any queue mutation).
* AC3  shortfall counts (D8): fixture catalog sized 12, requested 15 ->
       ``requested=15, actual=12, shortfall=3``; exactly 12 items played.
* AC4  player rules (D11): match / ambiguous (``candidates[]``, never guess)
       / not-found, reusing the ``player_matching`` fixture vocabulary.
* AC5  queue actions: success; ``queue_client is None`` -> 503; repeat
       on/off; shuffle-then-repeat ordering with post-op snapshot.
* AC9  genre_family chain: resolve player -> queue_get -> current item id ->
       ``async_get_native_item`` re-query -> ``ids_for_genre`` -> validation
       -> orchestrator; output carries ``similarity="genre_family"``.
* AC11 player-less play resolves the player FIRST via the resolve service;
       resolution failure -> ``valid=false`` + resolution error and ZERO
       orchestrator/queue calls.
* Registration: the play/queue tools join the Card 1 ``JMAAI`` API and stay
       behind the opt-in ``enable_ai_tools`` option (D5).

All tool paths must return JSON and never raise into the conversation loop.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from custom_components.jellyfin_assist import ai_tools as ai_tools_module
from custom_components.jellyfin_assist import orchestration as orchestration_module
from custom_components.jellyfin_assist.ai_tools import (
    JMA_AI_API_ID,
    JMA_DISCOVER_TOOL_NAME,
)

# Card 2 constants (RED: ImportError until the Card 2 code lands).
from custom_components.jellyfin_assist.ai_tools import (
    JMA_PLAY_TOOL_NAME,
    JMA_QUEUE_TOOL_NAME,
)
from custom_components.jellyfin_assist.const import (
    CONF_DEFAULT_MEDIA_PLAYER,
    CONF_ENABLE_AI_TOOLS,
    CONF_PLAYBACK_TARGETS,
)
from custom_components.jellyfin_assist.__init__ import async_setup_entry

from .ha_stubs import (
    FakeEntry,
    FakeHass,
    FakeState,
    LLMContext,
    ToolInput,
    install_homeassistant_stubs,
)

install_homeassistant_stubs()

# Imported after the stubs are installed (advancement imports homeassistant).
from custom_components.jellyfin_assist.advancement import (  # noqa: E402
    _async_handle_album_completion,
    _async_mark_album_completion,
)


def run(coro: Any) -> Any:
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# Fixtures (mirrors of tests/homeassistant/test_ai_tools.py)
# ---------------------------------------------------------------------------

BEDROOM_TV = "media_player.bedroom_tv"
BEDROOM_SPEAKER = "media_player.bedroom_speaker"
PLAYER_STATES = [
    FakeState(BEDROOM_TV, friendly_name="Bedroom TV"),
    FakeState(BEDROOM_SPEAKER, friendly_name="Bedroom Speaker"),
]


def entry_data() -> dict[str, Any]:
    return {
        "server_url": "http://jellyfin.local:8096",
        "user_id": "USER-1",
        "verify_ssl": True,
        "api_key": "test-api-key",
    }


def connection_info() -> Any:
    from custom_components.jellyfin_assist.api import JellyfinConnectionInfo

    return JellyfinConnectionInfo(
        server_id="server",
        server_name="Jellyfin",
        server_version="10.11.11",
        user_id="USER-1",
        user_name="Example User",
    )


def patched_validate(monkeypatch: pytest.MonkeyPatch) -> None:
    from custom_components.jellyfin_assist import api as api_module

    monkeypatch.setattr(
        api_module.JellyfinApiClient,
        "async_validate_connection",
        lambda self, user_id="": asyncio.sleep(0, result=connection_info()),
    )


def write_catalog_cache(tmp_path: Any, items: tuple[dict[str, Any], ...], entry_id: str = "entry-1") -> None:
    from custom_components.jellyfin_assist.search.catalog_cache import (
        CatalogCacheDocument,
        CatalogCacheStore,
        CatalogSnapshot,
    )
    from custom_components.jellyfin_assist.search.catalog_loader import (
        CatalogLoadStopReason,
    )
    from custom_components.jellyfin_assist.search import DEFAULT_CATALOG_MEDIA_TYPES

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


def song_fixtures(
    count: int,
    *,
    genre: str = "Rock",
    prefix: str = "rock-song",
):
    """Build a catalog of ``count`` audio songs plus native re-query items."""

    catalog_items: list[dict[str, Any]] = []
    native_items: dict[str, dict[str, Any]] = {}
    for number in range(1, count + 1):
        item_id = f"{prefix}-{number}"
        name = f"{prefix.replace('-', ' ').title()} {number}"
        catalog_items.append(
            {
                "Id": item_id,
                "Name": name,
                "Type": "Audio",
                "Genres": [genre],
                "ProductionYear": 1990 + (number % 5),
            }
        )
        native_items[item_id] = {
            "Id": item_id,
            "Name": name,
            "Type": "Audio",
            "Genres": [genre],
            "ProductionYear": 1990 + (number % 5),
            "Artists": ["Test Artist"],
        }
    return tuple(catalog_items), native_items


def play_options(
    *,
    default_media_player: str = BEDROOM_TV,
    targets: tuple[str, ...] = (BEDROOM_TV, BEDROOM_SPEAKER),
) -> dict[str, Any]:
    return {
        CONF_ENABLE_AI_TOOLS: True,
        CONF_DEFAULT_MEDIA_PLAYER: default_media_player,
        CONF_PLAYBACK_TARGETS: list(targets),
    }


def setup_play_entry(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
    *,
    items: tuple[dict[str, Any], ...],
    options: dict[str, Any] | None = None,
    states: list[Any] | None = None,
    queue_client: Any = ...,
    item_client: Any = ...,
):
    """Real ``async_setup_entry`` against FakeHass, with fakes injected.

    ``queue_client``/``item_client`` default to permissive fakes; pass
    ``None`` explicitly to leave the real attribute in place or override.
    """

    patched_validate(monkeypatch)
    write_catalog_cache(tmp_path, items)
    entry = FakeEntry(
        "entry-1",
        entry_data(),
        options=play_options() if options is None else options,
    )
    hass = FakeHass(
        tmp_path,
        session=object(),
        entries=[entry],
        states=list(PLAYER_STATES) if states is None else states,
    )
    assert run(async_setup_entry(hass, entry)) is True
    runtime = entry.runtime_data
    if queue_client is not ...:
        monkeypatch.setattr(
            runtime, "queue_client", FakeQueueClient() if queue_client is None else queue_client
        )
    if item_client is not ...:
        monkeypatch.setattr(
            runtime, "client", FakeItemClient({}) if item_client is None else item_client
        )
    return hass, runtime, entry


# ---------------------------------------------------------------------------
# Test doubles (shapes verified against the real store/client contracts)
# ---------------------------------------------------------------------------


class FakeQueueClient:
    """NativeQueueStore stand-in returning the real ``_response`` envelope."""

    def __init__(self, *, items=None, current=None, repeat_item=False, repeat_queue=False):
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.queue = list(items or [])
        self.current = dict(current) if current else None
        self.repeat_item = bool(repeat_item)
        self.repeat_queue = bool(repeat_queue)

    def _content(self, **extra: Any) -> dict[str, Any]:
        body: dict[str, Any] = {
            "success": True,
            "status": "ok",
            "player": BEDROOM_TV,
            "count": len(self.queue),
            "current_index": self.queue.index(self.current) if self.current in self.queue else None,
            "current": dict(self.current) if self.current else None,
            "previous": None,
            "last_completed": None,
            "next": self.queue[self.queue.index(self.current) + 1]
            if self.current in self.queue
            and self.queue.index(self.current) + 1 < len(self.queue)
            else None,
            "queue": [dict(item) for item in self.queue],
            "items": [dict(item) for item in self.queue],
            "history": [],
            "repeat_item": self.repeat_item,
            "repeat_queue": self.repeat_queue,
        }
        body.update(extra)
        return body

    def _response(self, content: dict[str, Any], *, status: int = 200) -> dict[str, Any]:
        return {
            "status": status,
            "content": dict(content),
            "headers": {"Server": "jellyfin-assist-native-queue/1"},
        }

    async def async_get(self, *, player: str) -> dict[str, Any]:
        self.calls.append(("get", {"player": player}))
        return self._response(self._content())

    async def async_add(self, *, player: str, item: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(("add", {"player": player, "item": dict(item)}))
        self.queue.append(dict(item))
        return self._response(self._content())

    async def async_clear(self, *, player: str) -> dict[str, Any]:
        self.calls.append(("clear", {"player": player}))
        cleared = len(self.queue)
        self.queue = []
        self.current = None
        return self._response(self._content(cleared_count=cleared, status="cleared"))

    async def async_shuffle(self, *, player: str) -> dict[str, Any]:
        self.calls.append(("shuffle", {"player": player}))
        if not self.queue:
            return self._response(self._content(status="empty", success=False))
        original = [dict(item) for item in self.queue]
        self.queue = list(reversed(self.queue))
        return self._response(
            self._content(
                status="shuffled",
                order_changed=True,
                shuffled_count=len(self.queue),
                original_queue=original,
            )
        )

    async def async_settings(
        self,
        *,
        player: str,
        repeat_item: bool = False,
        repeat_queue: bool = False,
    ) -> dict[str, Any]:
        self.calls.append(
            (
                "settings",
                {"player": player, "repeat_item": bool(repeat_item), "repeat_queue": bool(repeat_queue)},
            )
        )
        if repeat_item:
            self.repeat_item = True
            self.repeat_queue = False
        elif repeat_queue:
            self.repeat_queue = True
            self.repeat_item = False
        else:
            self.repeat_item = False
            self.repeat_queue = False
        return self._response(
            self._content(
                status="settings_updated",
                message="Queue settings updated.",
            )
        )


class FakeItemClient:
    """JellyfinApiClient stand-in for ``async_get_item`` (D7 stage 2)."""

    def __init__(
        self,
        items: dict[str, dict[str, Any]],
        *,
        search_items: list[dict[str, Any]] | None = None,
    ):
        self.items = {item_id: dict(item) for item_id, item in items.items()}
        self.search_items = [dict(item) for item in (search_items or [])]
        self.calls: list[tuple[str, str]] = []
        self.search_calls: list[dict[str, Any]] = []

    async def async_get_item(self, user_id: str, item_id: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append((user_id, item_id))
        item = self.items.get(item_id)
        if item is None:
            raise ValueError(f"Item {item_id} not found")
        return dict(item)

    async def async_get_items(self, user_id: str, **kwargs: Any) -> dict[str, Any]:
        self.search_calls.append(dict(kwargs))
        return {"Items": [dict(item) for item in self.search_items]}


def spy_prepare(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    async def prepare(hass: Any, runtime: Any, *, media_player: str) -> dict[str, Any]:
        calls.append(media_player)
        return {"success": True, "media_player": media_player}

    monkeypatch.setattr(orchestration_module, "async_prepare_play_session", prepare)
    return calls


def spy_play(monkeypatch: pytest.MonkeyPatch, *, success: bool = True) -> list[Any]:
    calls: list[Any] = []

    async def play(hass: Any, runtime: Any, *, item: Any, media_player: str, **kwargs: Any) -> dict[str, Any]:
        calls.append(item)
        return {
            "success": success,
            "status": "playing" if success else "playback_failed",
            "message": "Playing." if success else "Playback failed.",
        }

    monkeypatch.setattr(orchestration_module, "async_play_item", play)
    return calls


def spy_playback_plan(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    calls: list[Any] = []

    async def plan(hass: Any, runtime: Any, resolver: Any, playback_plan: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append(playback_plan)
        return {"success": True, "status": "playing", "message": "Playing."}

    monkeypatch.setattr(orchestration_module, "_async_execute_playback_plan", plan)
    return calls


# ---------------------------------------------------------------------------
# Tool access helpers
# ---------------------------------------------------------------------------


def registered_api(hass: Any) -> Any:
    return hass.data.get("llm_apis", {}).get(JMA_AI_API_ID)


def api_tools(api: Any) -> dict[str, Any]:
    instance = run(api.async_get_api_instance(LLMContext()))
    return {tool.name: tool for tool in instance.tools}


def call_play(hass: Any, tool: Any, tool_args: Any) -> dict[str, Any]:
    return run(tool.async_call(hass, ToolInput(JMA_PLAY_TOOL_NAME, tool_args), LLMContext()))


def call_queue(hass: Any, tool: Any, tool_args: Any) -> dict[str, Any]:
    return run(tool.async_call(hass, ToolInput(JMA_QUEUE_TOOL_NAME, tool_args), LLMContext()))


# ---------------------------------------------------------------------------
# Registration (D5: opt-in, same JMAAI API as Card 1)
# ---------------------------------------------------------------------------


def test_play_and_queue_tools_register_on_jma_ai_api(tmp_path, monkeypatch) -> None:
    catalog_items, native_items = song_fixtures(3)
    hass, runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=catalog_items,
        item_client=FakeItemClient(native_items),
    )
    api = registered_api(hass)
    assert api is not None
    tools = api_tools(api)
    assert list(tools) == [JMA_DISCOVER_TOOL_NAME, JMA_PLAY_TOOL_NAME, JMA_QUEUE_TOOL_NAME]
    instance = run(api.async_get_api_instance(LLMContext()))
    assert "jma.play" in instance.api_prompt
    assert "jma.queue" in instance.api_prompt


def test_play_queue_tools_absent_when_option_disabled(tmp_path, monkeypatch) -> None:
    catalog_items, _ = song_fixtures(1)
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=catalog_items,
        options={CONF_ENABLE_AI_TOOLS: False},
    )
    assert registered_api(hass) is None


# ---------------------------------------------------------------------------
# Pure argument coercion / payload helpers (no HA involved)
# ---------------------------------------------------------------------------


def test_coerce_play_args_accepts_and_normalizes() -> None:
    args, error = ai_tools_module.coerce_play_args({"item_ids": ["a", "a", "", " b "]})
    assert error is None
    assert args["item_ids"] == ["a", "b"]

    args, error = ai_tools_module.coerce_play_args({"item_ids": "song-1"})
    assert error is None
    assert args["item_ids"] == ["song-1"]

    args, error = ai_tools_module.coerce_play_args({"item_ids": ["a"], "mode": "PLAY"})
    assert error is None
    assert args["mode"] == "play"

    args, error = ai_tools_module.coerce_play_args({"similar_to_current": "true"})
    assert error is None
    assert args["similar_to_current"] is True

    args, error = ai_tools_module.coerce_play_args({"item_ids": ["a"], "requested_count": "15"})
    assert error is None
    assert args["requested_count"] == 15


def test_coerce_play_args_rejects_bad_values() -> None:
    for tool_args in (None, {}, {"item_ids": []}, {"item_ids": ["a"], "mode": "dance"}):
        _args, error = ai_tools_module.coerce_play_args(tool_args)
        assert error, f"expected error for {tool_args!r}"

    _args, error = ai_tools_module.coerce_play_args({"similar_to_current": "maybe"})
    assert error

    _args, error = ai_tools_module.coerce_play_args({"item_ids": ["a"], "requested_count": 0})
    assert error


def test_coerce_play_args_accepts_item_id_dict_shape() -> None:
    # AC-2: top-level dict {id, name} -> extract id, normalized to a list.
    args, error = ai_tools_module.coerce_play_args({"item_ids": {"id": "x", "name": "y"}})
    assert error is None
    assert args["item_ids"] == ["x"]


def test_coerce_play_args_accepts_list_of_dicts() -> None:
    # AC-3 (GAP A): list-of-dicts -> per-entry id/Id extraction (case-variant
    # keys via first_nonempty), first-seen de-dup preserved.
    args, error = ai_tools_module.coerce_play_args(
        {"item_ids": [{"id": "a1", "name": "X"}, {"Id": "b2"}, {"id": "a1"}]}
    )
    assert error is None
    assert args["item_ids"] == ["a1", "b2"]


def test_coerce_play_args_rejects_malformed_id_entries() -> None:
    # AC-4: any non-string, non-dict-with-id entry poisons the whole call —
    # no partial extraction; the error must steer the LLM to jma.discover.
    for tool_args in (
        {"item_ids": {"nope": 1}},
        {"item_ids": [["a1"]]},
        {"item_ids": [{"nope": 1}]},
        {"item_ids": [1]},
        {"item_ids": [True]},
        {"item_ids": [{"id": ""}]},
        {"item_ids": [{"id": "  "}]},
        {"item_ids": [{"id": 123}]},
        {"item_ids": ["acc5_valid_id", {"nope": 1}]},
    ):
        args, error = ai_tools_module.coerce_play_args(tool_args)
        assert args == {}, f"expected empty args for {tool_args!r}"
        assert error is not None  # narrow: the loop below needs a str
        assert "list of catalog ID strings" in error
        assert "jma.discover" in error


# ---------------------------------------------------------------------------
# ID-keyed mapping form (plan 2026-12-15-jma-play-id-mapping-fix, D1-D5)
# ---------------------------------------------------------------------------


def test_coerce_play_args_accepts_id_keyed_mapping_live_shape() -> None:
    # Live 2026-12-15 repro: Swift 1.5 passed an ID-keyed mapping under
    # item_ids; every call returned invalid_args. D1: accepted as a
    # top-level dict; IDs taken from the keys in insertion order.
    args, error = ai_tools_module.coerce_play_args(
        {
            "item_ids": {
                "acc5b147028a3c1102dc1eb842abf536": "",
                "bc9d1fc3867983e147afcd3355e26450": "",
            },
            "mode": "play",
        }
    )
    assert error is None
    assert args["item_ids"] == [
        "acc5b147028a3c1102dc1eb842abf536",
        "bc9d1fc3867983e147afcd3355e26450",
    ]
    assert args["mode"] == "play"


def test_coerce_play_args_accepts_single_and_null_id_mappings() -> None:
    # Single-ID mapping and null-valued mapping (D1b: "" or None).
    args, error = ai_tools_module.coerce_play_args(
        {"item_ids": {"acc5b147028a3c1102dc1eb842abf536": ""}}
    )
    assert error is None
    assert args["item_ids"] == ["acc5b147028a3c1102dc1eb842abf536"]

    args, error = ai_tools_module.coerce_play_args(
        {"item_ids": {"bc9d1fc3867983e147afcd3355e26450": None}}
    )
    assert error is None
    assert args["item_ids"] == ["bc9d1fc3867983e147afcd3355e26450"]

    # Insertion order is the only order a dict carries — it is preserved.
    args, error = ai_tools_module.coerce_play_args(
        {
            "item_ids": {
                "bc9d1fc3867983e147afcd3355e26450": "",
                "acc5b147028a3c1102dc1eb842abf536": "",
            }
        }
    )
    assert error is None
    assert args["item_ids"] == [
        "bc9d1fc3867983e147afcd3355e26450",
        "acc5b147028a3c1102dc1eb842abf536",
    ]


def test_coerce_play_args_rejects_non_mapping_dicts() -> None:
    # D1a-D1d: any dict that is not a pure ID-keyed mapping falls back to
    # the D6 shape rejection — no partial extraction.
    for tool_args in (
        {"item_ids": {"id": ""}},
        {"item_ids": {"Id": ""}},
        {"item_ids": {"id": "", "acc5b147028a3c1102dc1eb842abf536": ""}},
        {"item_ids": {"nope": 1}},
        {"item_ids": {"id": "", "name": "Some song"}},
        {"item_ids": {"acc5b147028a3c1102dc1eb842abf536": "", "not_a_hex_id": "x"}},
        {"item_ids": {"foo": "bar", "baz": 1}},
    ):
        args, error = ai_tools_module.coerce_play_args(tool_args)
        assert args == {}, f"expected empty args for {tool_args!r}"
        assert error is not None
        assert "list of catalog ID strings" in error
        assert "jma.discover" in error
        assert "(a list is preferred)" in error  # D3


def test_coerce_play_args_normalizes_logged_tagged_array() -> None:
    # Exact logged payload: a tagged array whose items are tagged strings.
    args, error = ai_tools_module.coerce_play_args(
        {
            "item_ids": {
                "__type__": "array",
                "items": [{"__type__": "string", "value": "acc5b147028a3c1102dc1eb842abf536"}],
            }
        }
    )
    assert error is None
    assert args["item_ids"] == ["acc5b147028a3c1102dc1eb842abf536"]


def test_coerce_play_args_normalizes_list_of_tagged_arrays() -> None:
    # List of tagged arrays (also with duplicate + whitespace values):
    # de-duplication and first-seen ordering apply as with plain lists.
    args, error = ai_tools_module.coerce_play_args(
        {
            "item_ids": [
                {
                    "__type__": "array",
                    "items": [{"__type__": "string", "value": "acc5b147028a3c1102dc1eb842abf536"}],
                },
                {
                    "__type__": "array",
                    "items": [
                        {"__type__": "string", "value": "BC9D1FC3867983E147AFCD3355E26450 "},
                        {"__type__": "string", "value": "acc5b147028a3c1102dc1eb842abf536"},
                    ],
                },
            ]
        }
    )
    assert error is None
    assert args["item_ids"] == [
        "acc5b147028a3c1102dc1eb842abf536",
        "BC9D1FC3867983E147AFCD3355E26450",
    ]


def test_coerce_play_args_rejects_malformed_tagged_entry() -> None:
    # D5/D6: a tagged entry with no usable value poisons the whole call —
    # no partial extraction.
    for tool_args in (
        {"item_ids": {"__type__": "array", "items": [{"__type__": "string", "value": ""}]}},
        {"item_ids": {"__type__": "array", "items": [{"__type__": "string", "value": "  "}]}},
        {"item_ids": {"__type__": "array", "items": [{"__type__": "string"}]}},
        {"item_ids": {"__type__": "array", "items": [{"__type__": "string", "value": 123}]}},
        {"item_ids": {"__type__": "array", "items": [{"__type__": "array", "value": "x"}]}},
        {"item_ids": {"__type__": "array", "items": [1]}},
        {"item_ids": {"__type__": "array"}},
    ):
        args, error = ai_tools_module.coerce_play_args(tool_args)
        assert args == {}, f"expected empty args for {tool_args!r}"
        assert error is not None
        assert "list of catalog ID strings" in error
        assert "jma.discover" in error


def test_coerce_play_args_rejects_mixed_tagged_and_plain() -> None:
    # D5/D6: a mix of valid + unresolvable entries is all-or-nothing.
    for tool_args in (
        {
            "item_ids": [
                "acc5b147028a3c1102dc1eb842abf536",
                {"__type__": "array", "items": [{"__type__": "string", "value": ""}]},
            ]
        },
        {
            "item_ids": [{"id": "a1"}, {"__type__": "array", "items": [{"__type__": "string"}]}]
        },
    ):
        args, error = ai_tools_module.coerce_play_args(tool_args)
        assert args == {}, f"expected empty args for {tool_args!r}"
        assert error is not None
        assert "list of catalog ID strings" in error
        assert "jma.discover" in error


def test_coerce_play_args_empty_item_ids_keeps_existing_errors() -> None:
    # Absent item_ids: the pre-existing "provide item_ids" error is kept.
    _args, error = ai_tools_module.coerce_play_args({})
    assert error == "provide item_ids or set similar_to_current to true"

    # Empty mapping dict: not a mapping (D1d) — falls back to the existing
    # D6 shape rejection, unchanged.
    _args, error = ai_tools_module.coerce_play_args({"item_ids": {}})
    assert error is not None
    assert "list of catalog ID strings" in error
    assert "(a list is preferred)" in error


def test_coerce_play_args_existing_item_ids_forms_unchanged() -> None:
    # D5: single string, list of strings, ID dict, and list of ID dicts
    # all keep passing unchanged.
    args, error = ai_tools_module.coerce_play_args({"item_ids": "a"})
    assert error is None
    assert args["item_ids"] == ["a"]

    args, error = ai_tools_module.coerce_play_args({"item_ids": ["a"]})
    assert error is None
    assert args["item_ids"] == ["a"]

    args, error = ai_tools_module.coerce_play_args({"item_ids": [{"id": "a"}]})
    assert error is None
    assert args["item_ids"] == ["a"]

    args, error = ai_tools_module.coerce_play_args({"item_ids": [{"id": "a"}, "b"]})
    assert error is None
    assert args["item_ids"] == ["a", "b"]


def test_play_id_keyed_mapping_stale_id_reports_stale_not_playback(tmp_path, monkeypatch) -> None:
    # Stale-ID path through the mapping form: coerce_play_args succeeds;
    # the downstream action layer reports stale_ids, not playback.
    catalog_items, native_items = song_fixtures(2)
    stale_id = "acc5b147028a3c1102dc1eb842abf536"
    catalog_items = catalog_items + (
        {
            "Id": stale_id,
            "Name": "Live Stale Song",
            "Type": "Audio",
            "Genres": ["Rock"],
            "ProductionYear": 1991,
        },
    )
    queue_client = FakeQueueClient()
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=catalog_items,
        queue_client=queue_client,
        item_client=FakeItemClient(native_items),
    )
    spy_prepare(monkeypatch)
    played = spy_play(monkeypatch)
    tool = api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME]

    result = call_play(hass, tool, {"item_ids": {stale_id: ""}})

    assert result["valid"] is False
    assert result["play"] is False
    assert result["stale_ids"] == [stale_id]
    assert result["missing_ids"] == []
    assert queue_client.calls == []
    assert played == []


def test_coerce_queue_args_accepts_and_rejects() -> None:
    args, error = ai_tools_module.coerce_queue_args({"action": "Shuffle"})
    assert error is None
    assert args["action"] == "shuffle"

    args, error = ai_tools_module.coerce_queue_args({"action": "repeat", "repeat_mode": "item"})
    assert error is None
    assert args["repeat_mode"] == "item"

    for tool_args in (None, {}, {"action": "dance"}, {"action": "repeat"}, {"action": "repeat", "repeat_mode": "bogus"}):
        _args, error = ai_tools_module.coerce_queue_args(tool_args)
        assert error, f"expected error for {tool_args!r}"


def test_build_play_payload_computes_shortfall() -> None:
    payload = ai_tools_module.build_play_payload(
        valid=True,
        play=True,
        status="playing",
        requested=15,
        actual=12,
    )
    assert payload["requested"] == 15
    assert payload["actual"] == 12
    assert payload["shortfall"] == 3

    payload = ai_tools_module.build_play_payload(valid=True, play=True, status="playing", requested=2, actual=5)
    assert payload["shortfall"] == 0  # never negative


def test_build_queue_payload_extracts_snapshot_and_codes() -> None:
    resolution = {"resolved": True, "entity_id": BEDROOM_TV, "name": "Bedroom TV", "player_resolution": None}
    result = {
        "success": True,
        "status": "shuffled",
        "message": "Shuffled.",
        "items": [{"id": "a"}],
        "total_count": 1,
        "current_item": None,
        "next_item": None,
        "repeat_item": False,
        "repeat_queue": True,
        "queue_response": {"status": 200},
    }
    payload = ai_tools_module.build_queue_payload(action="shuffle", resolution=resolution, result=result)
    assert payload["success"] is True
    assert payload["status"] == "shuffled"
    assert payload["status_code"] == 200
    assert payload["media_player"] == BEDROOM_TV
    assert payload["snapshot"]["repeat_queue"] is True

    payload = ai_tools_module.build_queue_payload(action="status", resolution=resolution, result=None)
    assert payload["success"] is False
    assert payload["status"] == "unavailable"
    assert payload["status_code"] == 503


# ---------------------------------------------------------------------------
# AC2: two-stage ID validation (D7) — before any queue mutation
# ---------------------------------------------------------------------------


def test_play_valid_ids_reports_counts_and_queues_items(tmp_path, monkeypatch) -> None:
    catalog_items, native_items = song_fixtures(3)
    queue_client = FakeQueueClient()
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=catalog_items,
        queue_client=queue_client,
        item_client=FakeItemClient(native_items),
    )
    spy_prepare(monkeypatch)
    played = spy_play(monkeypatch)
    tool = api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME]

    result = call_play(
        hass,
        tool,
        {"item_ids": ["rock-song-1", "rock-song-2", "rock-song-3"], "requested_count": 3},
    )

    assert result["valid"] is True
    assert result["play"] is True
    assert result["requested"] == 3
    assert result["actual"] == 3
    assert result["shortfall"] == 0
    assert result["media_player"] == BEDROOM_TV
    assert len(played) == 1
    assert len([call for call in queue_client.calls if call[0] == "add"]) == 3


def test_play_dict_item_ids_end_to_end_valid_play(tmp_path, monkeypatch) -> None:
    # AC-5: LLM-emitted dict item_ids coerce through to real playback over the
    # song_fixtures catalog; extracted IDs still pass the D7 catalog check.
    catalog_items, native_items = song_fixtures(3)
    queue_client = FakeQueueClient()
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=catalog_items,
        queue_client=queue_client,
        item_client=FakeItemClient(native_items),
    )
    spy_prepare(monkeypatch)
    played = spy_play(monkeypatch)
    tool = api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME]

    result = call_play(
        hass,
        tool,
        {
            "item_ids": [
                {"id": "rock-song-1", "name": "Rock Song 1"},
                {"Id": "rock-song-2"},
            ],
            "requested_count": 2,
        },
    )

    assert result["valid"] is True
    assert result["play"] is True
    assert result["requested"] == 2
    assert result["actual"] == 2
    assert result["shortfall"] == 0
    assert result["media_player"] == BEDROOM_TV
    assert len([call for call in queue_client.calls if call[0] == "add"]) == 2
    assert len(played) == 1


def test_play_missing_id_valid_false_zero_queue_calls(tmp_path, monkeypatch) -> None:
    catalog_items, native_items = song_fixtures(2)
    queue_client = FakeQueueClient()
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=catalog_items,
        queue_client=queue_client,
        item_client=FakeItemClient(native_items),
    )
    spy_prepare(monkeypatch)
    played = spy_play(monkeypatch)
    tool = api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME]

    result = call_play(hass, tool, {"item_ids": ["rock-song-1", "ghost-999"], "requested_count": 2})

    assert result["valid"] is False
    assert result["play"] is False
    assert result["missing_ids"] == ["ghost-999"]
    assert result["actual"] == 0
    assert result["shortfall"] == 2
    assert queue_client.calls == []  # queue-service call count == 0
    assert played == []


def test_play_stale_id_valid_false_zero_queue_calls(tmp_path, monkeypatch) -> None:
    catalog_items, native_items = song_fixtures(2)
    queue_client = FakeQueueClient()
    # rock-song-2 is in the catalog cache but gone from the server (stale).
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=catalog_items,
        queue_client=queue_client,
        item_client=FakeItemClient({"rock-song-1": native_items["rock-song-1"]}),
    )
    spy_prepare(monkeypatch)
    played = spy_play(monkeypatch)
    tool = api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME]

    result = call_play(hass, tool, {"item_ids": ["rock-song-1", "rock-song-2"]})

    assert result["valid"] is False
    assert result["play"] is False
    assert result["stale_ids"] == ["rock-song-2"]
    assert result["missing_ids"] == []
    assert queue_client.calls == []
    assert played == []


def test_play_tagged_array_unknown_id_reaches_catalog_validation(
    tmp_path, monkeypatch,
) -> None:
    # Normalized tagged arrays must still flow through catalog membership +
    # stale-ID validation: an unknown ID yields valid=false + missing_ids
    # with ZERO queue/orchestrator calls.
    catalog_items, native_items = song_fixtures(2)
    queue_client = FakeQueueClient()
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=catalog_items,
        queue_client=queue_client,
        item_client=FakeItemClient(native_items),
    )
    spy_prepare(monkeypatch)
    played = spy_play(monkeypatch)
    tool = api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME]

    result = call_play(
        hass,
        tool,
        {
            "item_ids": {
                "__type__": "array",
                "items": [
                    {"__type__": "string", "value": "rock-song-1"},
                    {"__type__": "string", "value": "ghost-999"},
                ],
            },
            "requested_count": 2,
        },
    )

    assert result["valid"] is False
    assert result["play"] is False
    assert result["missing_ids"] == ["ghost-999"]
    assert result["actual"] == 0
    assert result["shortfall"] == 2
    assert queue_client.calls == []  # queue-service call count == 0
    assert played == []


# ---------------------------------------------------------------------------
# AC3: shortfall counts (D8) — never fabricate
# ---------------------------------------------------------------------------


def test_play_shortfall_requested_15_actual_12(tmp_path, monkeypatch) -> None:
    catalog_items, native_items = song_fixtures(12)
    queue_client = FakeQueueClient()
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=catalog_items,
        queue_client=queue_client,
        item_client=FakeItemClient(native_items),
    )
    spy_prepare(monkeypatch)
    played = spy_play(monkeypatch)
    tool = api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME]

    item_ids = [f"rock-song-{number}" for number in range(1, 13)]
    result = call_play(hass, tool, {"item_ids": item_ids, "requested_count": 15})

    assert result["valid"] is True
    assert result["play"] is True
    assert result["requested"] == 15
    assert result["actual"] == 12
    assert result["shortfall"] == 3
    assert len([call for call in queue_client.calls if call[0] == "add"]) == 12  # plays exactly 12
    assert len(played) == 1  # playback starts on the first item only


# ---------------------------------------------------------------------------
# AC4: player rules (D11) — match / ambiguous / not-found
# ---------------------------------------------------------------------------


def test_play_named_player_match(tmp_path, monkeypatch) -> None:
    catalog_items, native_items = song_fixtures(2)
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=catalog_items,
        item_client=FakeItemClient(native_items),
    )
    spy_prepare(monkeypatch)
    spy_play(monkeypatch)
    tool = api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME]

    result = call_play(hass, tool, {"item_ids": ["rock-song-1"], "media_player": "Bedroom Speaker"})

    assert result["valid"] is True
    assert result["media_player"] == BEDROOM_SPEAKER
    assert result["media_player_name"] == "Bedroom Speaker"


def test_play_ambiguous_player_candidates_never_guesses(tmp_path, monkeypatch) -> None:
    catalog_items, native_items = song_fixtures(2)
    queue_client = FakeQueueClient()
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=catalog_items,
        queue_client=queue_client,
        item_client=FakeItemClient(native_items),
    )
    spy_prepare(monkeypatch)
    played = spy_play(monkeypatch)
    tool = api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME]

    result = call_play(hass, tool, {"item_ids": ["rock-song-1"], "media_player": "bedroom"})

    assert result["valid"] is False
    assert result["play"] is False
    assert result["status"] == "ambiguous"
    entity_ids = {candidate["entity_id"] for candidate in result["candidates"]}
    assert entity_ids == {BEDROOM_TV, BEDROOM_SPEAKER}
    assert queue_client.calls == []
    assert played == []


def test_play_not_found_player_error(tmp_path, monkeypatch) -> None:
    catalog_items, native_items = song_fixtures(2)
    queue_client = FakeQueueClient()
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=catalog_items,
        queue_client=queue_client,
        item_client=FakeItemClient(native_items),
    )
    spy_prepare(monkeypatch)
    played = spy_play(monkeypatch)
    tool = api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME]

    result = call_play(hass, tool, {"item_ids": ["rock-song-1"], "media_player": "kitchen"})

    assert result["valid"] is False
    assert result["play"] is False
    assert result["status"] == "not_found"
    assert result["error"]
    assert queue_client.calls == []
    assert played == []


# ---------------------------------------------------------------------------
# AC11: player-less play resolves the player FIRST
# ---------------------------------------------------------------------------


def test_playerless_play_resolves_player_first(tmp_path, monkeypatch) -> None:
    catalog_items, native_items = song_fixtures(2)
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=catalog_items,
        item_client=FakeItemClient(native_items),
    )
    spy_prepare(monkeypatch)
    spy_play(monkeypatch)
    tool = api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME]

    result = call_play(hass, tool, {"item_ids": ["rock-song-1"]})

    assert result["valid"] is True
    assert result["media_player"] == BEDROOM_TV
    services_called = [call["service"] for call in hass.services.calls]
    assert services_called and services_called[0] == "resolve_media_player"


def test_playerless_play_resolution_failure_zero_calls(tmp_path, monkeypatch) -> None:
    catalog_items, native_items = song_fixtures(2)
    queue_client = FakeQueueClient()
    hass, runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=catalog_items,
        queue_client=queue_client,
        item_client=FakeItemClient(native_items),
        options=play_options(default_media_player="media_player.kitchen_tv"),
    )
    seam_calls = spy_playback_plan(monkeypatch)
    played = spy_play(monkeypatch)
    tool = api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME]

    result = call_play(hass, tool, {"item_ids": ["rock-song-1"]})

    assert result["valid"] is False
    assert result["status"] == "not_found"
    assert result["error"]
    assert seam_calls == []  # orchestrator call count == 0
    assert played == []
    assert queue_client.calls == []


# ---------------------------------------------------------------------------
# AC5: queue actions
# ---------------------------------------------------------------------------


def test_queue_status_returns_snapshot(tmp_path, monkeypatch) -> None:
    catalog_items, _ = song_fixtures(2)
    queue_client = FakeQueueClient(items=[{"id": "rock-song-1", "name": "Rock Song 1", "type": "Audio"}])
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=catalog_items,
        queue_client=queue_client,
    )
    tool = api_tools(registered_api(hass))[JMA_QUEUE_TOOL_NAME]

    result = call_queue(hass, tool, {"action": "status"})

    assert result["success"] is True
    assert result["status_code"] == 200
    assert result["media_player"] == BEDROOM_TV
    assert result["total_count"] == 1
    assert len(result["items"]) == 1
    assert queue_client.calls[0][0] == "get"


def test_queue_shuffle_success(tmp_path, monkeypatch) -> None:
    catalog_items, _ = song_fixtures(2)
    queue_client = FakeQueueClient(
        items=[
            {"id": "rock-song-1", "name": "Rock Song 1", "type": "Audio"},
            {"id": "rock-song-2", "name": "Rock Song 2", "type": "Audio"},
            {"id": "rock-song-3", "name": "Rock Song 3", "type": "Audio"},
        ]
    )
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=catalog_items,
        queue_client=queue_client,
    )
    tool = api_tools(registered_api(hass))[JMA_QUEUE_TOOL_NAME]

    result = call_queue(hass, tool, {"action": "shuffle"})

    assert result["success"] is True
    assert result["status"] == "shuffled"
    assert any(call[0] == "shuffle" for call in queue_client.calls)


def test_queue_repeat_item_on_then_off(tmp_path, monkeypatch) -> None:
    catalog_items, _ = song_fixtures(2)
    queue_client = FakeQueueClient(items=[{"id": "rock-song-1", "name": "Rock Song 1", "type": "Audio"}])
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=catalog_items,
        queue_client=queue_client,
    )
    tool = api_tools(registered_api(hass))[JMA_QUEUE_TOOL_NAME]

    result_on = call_queue(hass, tool, {"action": "repeat", "repeat_mode": "item"})
    assert result_on["success"] is True
    assert result_on["repeat_item"] is True
    settings_calls = [call for call in queue_client.calls if call[0] == "settings"]
    assert settings_calls[-1][1]["repeat_item"] is True

    result_off = call_queue(hass, tool, {"action": "repeat", "repeat_mode": "off"})
    assert result_off["success"] is True
    assert result_off["repeat_item"] is False
    assert result_off["repeat_queue"] is False
    settings_calls = [call for call in queue_client.calls if call[0] == "settings"]
    assert settings_calls[-1][1]["repeat_item"] is False


def test_queue_shuffle_then_repeat_off_ordered_with_snapshot(tmp_path, monkeypatch) -> None:
    catalog_items, _ = song_fixtures(2)
    queue_client = FakeQueueClient(
        items=[
            {"id": "rock-song-1", "name": "Rock Song 1", "type": "Audio"},
            {"id": "rock-song-2", "name": "Rock Song 2", "type": "Audio"},
            {"id": "rock-song-3", "name": "Rock Song 3", "type": "Audio"},
        ],
        repeat_item=True,
    )
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=catalog_items,
        queue_client=queue_client,
    )
    tool = api_tools(registered_api(hass))[JMA_QUEUE_TOOL_NAME]

    first = call_queue(hass, tool, {"action": "shuffle"})
    second = call_queue(hass, tool, {"action": "repeat", "repeat_mode": "off"})

    assert first["success"] is True
    assert second["success"] is True
    operations = [call[0] for call in queue_client.calls]
    assert "shuffle" in operations and "settings" in operations
    assert operations.index("shuffle") < operations.index("settings")
    assert second["repeat_item"] is False
    assert second["repeat_queue"] is False


def test_queue_clear(tmp_path, monkeypatch) -> None:
    catalog_items, _ = song_fixtures(2)
    queue_client = FakeQueueClient(
        items=[
            {"id": "rock-song-1", "name": "Rock Song 1", "type": "Audio"},
            {"id": "rock-song-2", "name": "Rock Song 2", "type": "Audio"},
        ]
    )
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=catalog_items,
        queue_client=queue_client,
    )
    tool = api_tools(registered_api(hass))[JMA_QUEUE_TOOL_NAME]

    result = call_queue(hass, tool, {"action": "clear"})

    assert result["success"] is True
    assert result["status"] == "cleared"
    assert result["total_count"] == 0
    assert any(call[0] == "clear" for call in queue_client.calls)


def test_queue_unavailable_when_queue_client_none(tmp_path, monkeypatch) -> None:
    catalog_items, _ = song_fixtures(2)
    hass, runtime, _entry = setup_play_entry(tmp_path, monkeypatch, items=catalog_items)
    runtime.queue_client = None
    tool = api_tools(registered_api(hass))[JMA_QUEUE_TOOL_NAME]

    for action in ("status", "shuffle", "repeat", "clear"):
        tool_args: dict[str, Any] = {"action": action}
        if action == "repeat":
            tool_args["repeat_mode"] = "item"
        result = call_queue(hass, tool, tool_args)
        assert result["success"] is False, f"{action} should fail without a queue client"
        assert result["status"] == "unavailable", f"{action} expected status=unavailable"
        assert result["status_code"] == 503, f"{action} expected 503"


# ---------------------------------------------------------------------------
# AC9: genre_family similar-to-current chain (D6, Audio-only)
# ---------------------------------------------------------------------------


def similar_fixtures():
    """Current song + 3 Indie Rock songs + a Pop song + a same-genre Movie."""

    def audio(item_id: str, name: str, genres: tuple[str, ...]) -> dict[str, Any]:
        return {
            "Id": item_id,
            "Name": name,
            "Type": "Audio",
            "Genres": list(genres),
            "ProductionYear": 2001,
            "Artists": ["Test Artist"],
        }

    catalog_items = (
        audio("song-current", "Current Indie Anthem", ("Indie Rock",)),
        audio("song-indie-1", "Indie One", ("Indie Rock",)),
        audio("song-indie-2", "Indie Two", ("Indie Rock", "Dream Pop")),
        audio("song-indie-3", "Indie Three", ("Indie Rock",)),
        audio("song-pop-1", "Pop One", ("Pop",)),
        {
            "Id": "movie-sf-1",
            "Name": "Space Odyssey",
            "Type": "Movie",
            "Genres": ["Indie Rock"],
            "ProductionYear": 1999,
        },
    )
    native_items = {item["Id"]: dict(item) for item in catalog_items if item["Type"] == "Audio"}
    return catalog_items, native_items


def test_similar_to_current_song_genre_family_chain(tmp_path, monkeypatch) -> None:
    catalog_items, native_items = similar_fixtures()
    queue_client = FakeQueueClient(
        items=[{"id": "song-current", "name": "Current Indie Anthem", "type": "Audio"}],
        current={"id": "song-current", "name": "Current Indie Anthem", "type": "Audio"},
    )
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=catalog_items,
        queue_client=queue_client,
        item_client=FakeItemClient(native_items),
    )
    spy_prepare(monkeypatch)
    played = spy_play(monkeypatch)
    tool = api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME]

    result = call_play(hass, tool, {"similar_to_current": True})

    assert result["valid"] is True
    assert result["play"] is True
    assert result["similarity"] == "genre_family"
    # Stage 2 re-queried the current song first, then the selected candidate.
    assert item_client_calls(hass) == [("USER-1", "song-current"), ("USER-1", "song-indie-1")]
    assert len(played) == 1
    assert played[0]["id"] == "song-indie-1"
    assert len([call for call in queue_client.calls if call[0] == "add"]) == 1
    # The current song itself and the same-genre Movie are never selected.
    assert "song-current" not in {item["id"] for item in result["items"]}
    assert "movie-sf-1" not in {item["id"] for item in result["items"]}


def item_client_calls(hass: Any) -> list[tuple[str, str]]:
    runtime = hass.config_entries.async_loaded_entries("jellyfin_assist")[0].runtime_data
    return runtime.client.calls


def test_similar_to_current_requested_count_selects_three(tmp_path, monkeypatch) -> None:
    catalog_items, native_items = similar_fixtures()
    queue_client = FakeQueueClient(
        items=[{"id": "song-current", "name": "Current Indie Anthem", "type": "Audio"}],
        current={"id": "song-current", "name": "Current Indie Anthem", "type": "Audio"},
    )
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=catalog_items,
        queue_client=queue_client,
        item_client=FakeItemClient(native_items),
    )
    spy_prepare(monkeypatch)
    played = spy_play(monkeypatch)
    tool = api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME]

    result = call_play(hass, tool, {"similar_to_current": True, "requested_count": 3})

    assert result["valid"] is True
    assert result["similarity"] == "genre_family"
    assert result["requested"] == 3
    assert result["actual"] == 3
    assert len([call for call in queue_client.calls if call[0] == "add"]) == 3
    assert len(played) == 1


def test_similar_to_current_without_current_item(tmp_path, monkeypatch) -> None:
    catalog_items, native_items = similar_fixtures()
    queue_client = FakeQueueClient()  # empty queue, no current item
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=catalog_items,
        queue_client=queue_client,
        item_client=FakeItemClient(native_items),
    )
    spy_prepare(monkeypatch)
    played = spy_play(monkeypatch)
    tool = api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME]

    result = call_play(hass, tool, {"similar_to_current": True})

    assert result["valid"] is False
    assert result["status"] == "no_current_item"
    assert played == []


def test_similar_to_current_unknown_genre_no_similar(tmp_path, monkeypatch) -> None:
    catalog_items, native_items = similar_fixtures()
    # Current song's genre does not exist anywhere else in the catalog.
    native_items["song-current"]["Genres"] = ["Quantum Foam"]
    queue_client = FakeQueueClient(
        items=[{"id": "song-current", "name": "Current Indie Anthem", "type": "Audio"}],
        current={"id": "song-current", "name": "Current Indie Anthem", "type": "Audio"},
    )
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=catalog_items,
        queue_client=queue_client,
        item_client=FakeItemClient(native_items),
    )
    spy_prepare(monkeypatch)
    played = spy_play(monkeypatch)
    tool = api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME]

    result = call_play(hass, tool, {"similar_to_current": True})

    assert result["valid"] is False
    assert result["status"] == "no_similar_items"
    assert played == []


# ---------------------------------------------------------------------------
# Never raise into the conversation loop
# ---------------------------------------------------------------------------


def test_play_tool_coerces_malformed_args_without_raising(tmp_path, monkeypatch) -> None:
    catalog_items, native_items = song_fixtures(2)
    queue_client = FakeQueueClient()
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=catalog_items,
        queue_client=queue_client,
        item_client=FakeItemClient(native_items),
    )
    tool = api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME]

    result = run(tool.async_call(hass, ToolInput(JMA_PLAY_TOOL_NAME, None), LLMContext()))

    assert isinstance(result, dict)
    assert result["valid"] is False
    assert result["error"]
    assert queue_client.calls == []


def test_queue_tool_invalid_action_returns_json(tmp_path, monkeypatch) -> None:
    catalog_items, _ = song_fixtures(2)
    hass, _runtime, _entry = setup_play_entry(tmp_path, monkeypatch, items=catalog_items)
    tool = api_tools(registered_api(hass))[JMA_QUEUE_TOOL_NAME]

    result = run(tool.async_call(hass, ToolInput(JMA_QUEUE_TOOL_NAME, {"action": "dance"}), LLMContext()))

    assert isinstance(result, dict)
    assert result["success"] is False
    assert result["status"] == "invalid_args"


def test_play_tool_never_raises_when_action_layer_fails(tmp_path, monkeypatch) -> None:
    catalog_items, native_items = song_fixtures(2)
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=catalog_items,
        item_client=FakeItemClient(native_items),
    )

    async def boom(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("action layer exploded")

    monkeypatch.setattr(ai_tools_module_actions(), "async_jma_play", boom)
    tool = api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME]

    result = run(tool.async_call(hass, ToolInput(JMA_PLAY_TOOL_NAME, {"item_ids": ["rock-song-1"]}), LLMContext()))

    assert isinstance(result, dict)
    assert result["valid"] is False


def ai_tools_module_actions() -> Any:
    from custom_components.jellyfin_assist import ai_actions

    return ai_actions


# ---------------------------------------------------------------------------
# Series/Season container expansion (Stage 1 fix: containers queue episode
# plans through the native voice-path semantics, D1)
# ---------------------------------------------------------------------------


def _series_native(
    series_id: str = "series-1", name: str = "Supernatural"
) -> dict[str, Any]:
    return {"Id": series_id, "Name": name, "Type": "Series"}


def _season_native(
    season_id: str = "season-7",
    *,
    series_id: str = "series-1",
    series_name: str = "Supernatural",
    season: int = 2,
) -> dict[str, Any]:
    return {
        "Id": season_id,
        "Name": f"Season {season}",
        "Type": "Season",
        "SeriesId": series_id,
        "SeriesName": series_name,
        "IndexNumber": season,
    }


def _episode_native(
    episode_id: str,
    season: int,
    episode: int,
    *,
    series_id: str = "series-1",
) -> dict[str, Any]:
    return {
        "Id": episode_id,
        "Name": f"S{season:02d}E{episode:02d}",
        "Type": "Episode",
        "SeriesId": series_id,
        "SeriesName": "Supernatural",
        "ParentIndexNumber": season,
        "IndexNumber": episode,
    }


def _queued_item_ids(client: Any) -> list[str]:
    return [
        call[1]["item"]["id"]
        for call in client.calls
        if call[0] == "add"
    ]


def _service_calls(hass: Any, service: str) -> list[dict[str, Any]]:
    return [call for call in hass.services.calls if call["service"] == service]


def test_play_tool_expands_series_container_into_episode_plan(
    tmp_path, monkeypatch
) -> None:
    episodes = [
        _episode_native("ep-1-1", 1, 1),
        _episode_native("ep-1-2", 1, 2),
        _episode_native("ep-2-1", 2, 1),
    ]
    queue_client = FakeQueueClient()
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=({"Id": "series-1", "Name": "Supernatural", "Type": "Series"},),
        queue_client=queue_client,
        item_client=FakeItemClient(
            {"series-1": _series_native()}, search_items=episodes
        ),
    )
    spy_prepare(monkeypatch)
    played = spy_play(monkeypatch)

    payload = call_play(
        hass,
        api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME],
        {"item_ids": ["series-1"]},
    )

    assert payload["valid"] is True
    assert payload["actual"] == 3
    # The container itself is never queued; its expanded episode plan is.
    assert _queued_item_ids(queue_client) == ["ep-1-1", "ep-1-2", "ep-2-1"]
    assert [item["id"] for item in payload["items"]] == [
        "ep-1-1",
        "ep-1-2",
        "ep-2-1",
    ]
    assert played[0]["id"] == "ep-1-1"
    search_calls = _service_calls(hass, "search_series")
    assert search_calls
    assert search_calls[0]["data"]["series_id"] == "series-1"


def test_play_tool_expands_season_container_scoped_to_its_season(
    tmp_path, monkeypatch
) -> None:
    episodes = [
        _episode_native("ep-1-1", 1, 1),
        _episode_native("ep-2-1", 2, 1),
        _episode_native("ep-2-2", 2, 2),
    ]
    queue_client = FakeQueueClient()
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=({"Id": "season-7", "Name": "Season 2", "Type": "Season"},),
        queue_client=queue_client,
        item_client=FakeItemClient(
            {"season-7": _season_native()}, search_items=episodes
        ),
    )
    spy_prepare(monkeypatch)
    spy_play(monkeypatch)

    payload = call_play(
        hass,
        api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME],
        {"item_ids": ["season-7"]},
    )

    assert payload["valid"] is True
    assert payload["actual"] == 2
    assert _queued_item_ids(queue_client) == ["ep-2-1", "ep-2-2"]
    season_calls = _service_calls(hass, "search_season")
    assert season_calls
    assert season_calls[0]["data"]["series_id"] == "series-1"
    assert season_calls[0]["data"]["season"] == 2


def test_play_tool_reports_series_without_playable_episodes(
    tmp_path, monkeypatch
) -> None:
    queue_client = FakeQueueClient()
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=({"Id": "series-1", "Name": "Supernatural", "Type": "Series"},),
        queue_client=queue_client,
        item_client=FakeItemClient({"series-1": _series_native()}, search_items=[]),
    )
    spy_prepare(monkeypatch)
    played = spy_play(monkeypatch)

    payload = call_play(
        hass,
        api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME],
        {"item_ids": ["series-1"]},
    )

    assert payload["valid"] is False
    assert payload["status"] == "series_empty"
    assert queue_client.calls == []
    assert played == []


def test_play_tool_reports_series_lookup_failure_without_queue_calls(
    tmp_path, monkeypatch
) -> None:
    class FailingItemClient(FakeItemClient):
        async def async_get_items(self, user_id: str, **kwargs: Any) -> dict[str, Any]:
            raise ValueError("Jellyfin unreachable")

    queue_client = FakeQueueClient()
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=({"Id": "series-1", "Name": "Supernatural", "Type": "Series"},),
        queue_client=queue_client,
        item_client=FailingItemClient({"series-1": _series_native()}),
    )
    spy_prepare(monkeypatch)
    played = spy_play(monkeypatch)

    payload = call_play(
        hass,
        api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME],
        {"item_ids": ["series-1"]},
    )

    assert payload["valid"] is False
    assert payload["status"] == "series_lookup_failed"
    assert queue_client.calls == []
    assert played == []


def test_play_tool_mixed_leaf_and_container_preserves_input_order(
    tmp_path, monkeypatch
) -> None:
    episodes = [
        _episode_native("ep-1-1", 1, 1),
        _episode_native("ep-1-2", 1, 2),
    ]
    queue_client = FakeQueueClient()
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=(
            {"Id": "movie-1", "Name": "Movie", "Type": "Movie"},
            {"Id": "series-1", "Name": "Supernatural", "Type": "Series"},
        ),
        queue_client=queue_client,
        item_client=FakeItemClient(
            {
                "movie-1": {"Id": "movie-1", "Name": "Movie", "Type": "Movie"},
                "series-1": _series_native(),
            },
            search_items=episodes,
        ),
    )
    spy_prepare(monkeypatch)
    played = spy_play(monkeypatch)

    payload = call_play(
        hass,
        api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME],
        {"item_ids": ["series-1", "movie-1"]},
    )

    assert payload["valid"] is True
    assert payload["actual"] == 3
    assert _queued_item_ids(queue_client) == ["ep-1-1", "ep-1-2", "movie-1"]
    assert played[0]["id"] == "ep-1-1"


# ---------------------------------------------------------------------------
# MusicAlbum/MusicArtist container expansion (Defect A fix: containers are
# expanded into ordered Audio plans through the native voice-path helpers,
# D1-D3; an unexpanded container must never reach the queue, D4)
# ---------------------------------------------------------------------------


def _album_native(
    album_id: str = "album-1",
    name: str = "Weathered",
    artist: str = "Creed",
) -> dict[str, Any]:
    return {
        "Id": album_id,
        "Name": name,
        "Type": "MusicAlbum",
        "AlbumArtist": artist,
        "Artists": [artist],
    }


def _track_row(
    track_id: str,
    name: str,
    *,
    album_id: str = "album-1",
    album: str = "Weathered",
    artist: str = "Creed",
    disc: int = 1,
    track: int = 1,
    year: int = 2001,
) -> dict[str, Any]:
    return {
        "Id": track_id,
        "Name": name,
        "Type": "Audio",
        "AlbumId": album_id,
        "Album": album,
        "AlbumArtist": artist,
        "Artists": [artist],
        "ParentIndexNumber": disc,
        "IndexNumber": track,
        "ProductionYear": year,
    }


class AlbumTracksItemClient(FakeItemClient):
    """``FakeItemClient`` serving ``get_album_tracks`` rows per ``parent_id``."""

    def __init__(
        self,
        items: dict[str, dict[str, Any]],
        *,
        tracks_by_album: dict[str, list[dict[str, Any]]],
    ) -> None:
        super().__init__(items)
        self.tracks_by_album = {
            album_id: [dict(row) for row in rows]
            for album_id, rows in tracks_by_album.items()
        }

    async def async_get_items(self, user_id: str, **kwargs: Any) -> dict[str, Any]:
        self.search_calls.append(dict(kwargs))
        return {
            "Items": [
                dict(row)
                for row in self.tracks_by_album.get(
                    str(kwargs.get("parent_id", "")), []
                )
            ]
        }


def test_play_tool_expands_album_container_into_ordered_track_plan(
    tmp_path, monkeypatch
) -> None:
    tracks = [
        _track_row("track-1", "Across the Sea", track=1),
        _track_row("track-2", "Weathered and Blue", track=2),
    ]
    queue_client = FakeQueueClient()
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=({"Id": "album-1", "Name": "Weathered", "Type": "MusicAlbum"},),
        queue_client=queue_client,
        item_client=AlbumTracksItemClient(
            {"album-1": _album_native()}, tracks_by_album={"album-1": tracks}
        ),
    )
    spy_prepare(monkeypatch)
    played = spy_play(monkeypatch)

    payload = call_play(
        hass,
        api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME],
        {"item_ids": ["album-1"]},
    )

    assert payload["valid"] is True
    assert payload["actual"] == 2
    # The container itself is never queued; its expanded track plan is.
    assert _queued_item_ids(queue_client) == ["track-1", "track-2"]
    assert [item["id"] for item in payload["items"]] == ["track-1", "track-2"]
    assert played[0]["id"] == "track-1"
    album_calls = _service_calls(hass, "get_album_tracks")
    assert album_calls
    assert album_calls[0]["data"]["album_id"] == "album-1"


def test_play_tool_expands_two_albums_preserving_input_order(
    tmp_path, monkeypatch
) -> None:
    album_a_tracks = [
        _track_row("a-track-1", "A1", track=1),
        _track_row("a-track-2", "A2", track=2),
    ]
    album_b_tracks = [
        _track_row(
            "b-track-1", "B1", album_id="album-2", album="Other", artist="Various"
        ),
    ]
    queue_client = FakeQueueClient()
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=(
            {"Id": "album-1", "Name": "Weathered", "Type": "MusicAlbum"},
            {"Id": "album-2", "Name": "Other", "Type": "MusicAlbum"},
        ),
        queue_client=queue_client,
        item_client=AlbumTracksItemClient(
            {
                "album-1": _album_native(),
                "album-2": _album_native("album-2", "Other", "Various"),
            },
            tracks_by_album={"album-1": album_a_tracks, "album-2": album_b_tracks},
        ),
    )
    spy_prepare(monkeypatch)
    spy_play(monkeypatch)

    payload = call_play(
        hass,
        api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME],
        {"item_ids": ["album-2", "album-1"]},
    )

    assert payload["valid"] is True
    assert payload["actual"] == 3
    assert _queued_item_ids(queue_client) == ["b-track-1", "a-track-1", "a-track-2"]


def test_play_tool_mixed_album_and_leaf_preserves_input_order(
    tmp_path, monkeypatch
) -> None:
    tracks = [
        _track_row("track-1", "T1", track=1),
        _track_row("track-2", "T2", track=2),
    ]
    queue_client = FakeQueueClient()
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=(
            {"Id": "movie-1", "Name": "Movie", "Type": "Movie"},
            {"Id": "album-1", "Name": "Weathered", "Type": "MusicAlbum"},
        ),
        queue_client=queue_client,
        item_client=AlbumTracksItemClient(
            {
                "movie-1": {"Id": "movie-1", "Name": "Movie", "Type": "Movie"},
                "album-1": _album_native(),
            },
            tracks_by_album={"album-1": tracks},
        ),
    )
    spy_prepare(monkeypatch)
    played = spy_play(monkeypatch)

    payload = call_play(
        hass,
        api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME],
        {"item_ids": ["movie-1", "album-1"]},
    )

    assert payload["valid"] is True
    assert payload["actual"] == 3
    assert _queued_item_ids(queue_client) == ["movie-1", "track-1", "track-2"]
    assert played[0]["id"] == "movie-1"


def test_play_tool_expands_album_in_queue_mode_and_resets_progress(
    tmp_path, monkeypatch
) -> None:
    tracks = [
        _track_row("track-1", "T1", track=1),
        _track_row("track-2", "T2", track=2),
    ]
    queue_client = FakeQueueClient()
    hass, runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=({"Id": "album-1", "Name": "Weathered", "Type": "MusicAlbum"},),
        queue_client=queue_client,
        item_client=AlbumTracksItemClient(
            {"album-1": _album_native()}, tracks_by_album={"album-1": tracks}
        ),
    )
    # Seed prior album progress: expanding a MusicAlbum must reset it (C1).
    run(runtime.album_tracking_store.mark_complete("USER-1", "album-1", "track-1"))

    payload = call_play(
        hass,
        api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME],
        {"item_ids": ["album-1"], "mode": "queue"},
    )

    assert payload["valid"] is True
    assert payload["status"] == "added"
    assert payload["play"] is False
    assert payload["actual"] == 2
    assert _queued_item_ids(queue_client) == ["track-1", "track-2"]
    assert (
        runtime.album_tracking_store.completed_ids("USER-1", "album-1") == frozenset()
    )


class FailingAlbumTracksClient(AlbumTracksItemClient):
    """Album client whose track query raises for the listed album ids."""

    def __init__(
        self,
        items: dict[str, dict[str, Any]],
        *,
        tracks_by_album: dict[str, list[dict[str, Any]]],
        fail_album_ids: frozenset[str],
    ) -> None:
        super().__init__(items, tracks_by_album=tracks_by_album)
        self.fail_album_ids = fail_album_ids

    async def async_get_items(self, user_id: str, **kwargs: Any) -> dict[str, Any]:
        parent_id = str(kwargs.get("parent_id", ""))
        if parent_id in self.fail_album_ids:
            raise ValueError("backend down")
        return await super().async_get_items(user_id, **kwargs)


def test_play_tool_album_lookup_failure_is_pinned_and_never_touches_queue(
    tmp_path, monkeypatch
) -> None:
    # T1.e: transport failure -> album_lookup_failed, actual=0, zero queue calls.
    queue_client = FakeQueueClient()
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=({"Id": "album-1", "Name": "Weathered", "Type": "MusicAlbum"},),
        queue_client=queue_client,
        item_client=FailingAlbumTracksClient(
            {"album-1": _album_native()},
            tracks_by_album={"album-1": [_track_row("track-1", "T1")]},
            fail_album_ids=frozenset({"album-1"}),
        ),
    )

    payload = call_play(
        hass,
        api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME],
        {"item_ids": ["album-1"]},
    )

    assert payload["valid"] is False
    assert payload["play"] is False
    assert payload["status"] == "album_lookup_failed"
    assert payload["actual"] == 0
    assert _queued_item_ids(queue_client) == []


def test_play_tool_empty_album_is_pinned_and_never_touches_queue(
    tmp_path, monkeypatch
) -> None:
    # T1.f: 200 with no items -> album_empty, actual=0, zero queue calls.
    queue_client = FakeQueueClient()
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=({"Id": "album-1", "Name": "Weathered", "Type": "MusicAlbum"},),
        queue_client=queue_client,
        item_client=AlbumTracksItemClient(
            {"album-1": _album_native()}, tracks_by_album={"album-1": []}
        ),
    )

    payload = call_play(
        hass,
        api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME],
        {"item_ids": ["album-1"]},
    )

    assert payload["valid"] is False
    assert payload["play"] is False
    assert payload["status"] == "album_empty"
    assert payload["actual"] == 0
    assert _queued_item_ids(queue_client) == []


def test_play_tool_second_album_failure_never_resets_first_album(
    tmp_path, monkeypatch
) -> None:
    # T1.l: album 2 lookup fails -> album_lookup_failed, zero queue calls,
    # reset_album NEVER called (album 1 progress survives).
    album_a_tracks = [_track_row("a-track-1", "A1", track=1)]
    queue_client = FakeQueueClient()
    hass, runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=(
            {"Id": "album-1", "Name": "Weathered", "Type": "MusicAlbum"},
            {"Id": "album-2", "Name": "Other", "Type": "MusicAlbum"},
        ),
        queue_client=queue_client,
        item_client=FailingAlbumTracksClient(
            {
                "album-1": _album_native(),
                "album-2": _album_native("album-2", "Other", "Various"),
            },
            tracks_by_album={"album-1": album_a_tracks},
            fail_album_ids=frozenset({"album-2"}),
        ),
    )
    run(runtime.album_tracking_store.mark_complete("USER-1", "album-1", "a-track-1"))

    payload = call_play(
        hass,
        api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME],
        {"item_ids": ["album-1", "album-2"]},
    )

    assert payload["valid"] is False
    assert payload["status"] == "album_lookup_failed"
    assert payload["actual"] == 0
    assert _queued_item_ids(queue_client) == []
    assert (
        runtime.album_tracking_store.completed_ids("USER-1", "album-1")
        == frozenset({"a-track-1"})
    )


def _artist_native(
    artist_id: str = "artist-1",
    name: str = "Creed",
) -> dict[str, Any]:
    return {
        "Id": artist_id,
        "Name": name,
        "Type": "MusicArtist",
    }


class ArtistTracksItemClient(FakeItemClient):
    """``FakeItemClient`` serving ``get_artist_tracks`` rows per artist id."""

    def __init__(
        self,
        items: dict[str, dict[str, Any]],
        *,
        tracks_by_artist: dict[str, list[dict[str, Any]]],
    ) -> None:
        super().__init__(items)
        self.tracks_by_artist = {
            artist_id: [dict(row) for row in rows]
            for artist_id, rows in tracks_by_artist.items()
        }

    async def async_get_items(self, user_id: str, **kwargs: Any) -> dict[str, Any]:
        self.search_calls.append(dict(kwargs))
        rows: list[dict[str, Any]] = []
        for artist_id in str(kwargs.get("artist_ids", "")).split(","):
            rows.extend(
                dict(row)
                for row in self.tracks_by_artist.get(artist_id.strip(), [])
            )
        return {"Items": rows}


class FailingArtistTracksClient(ArtistTracksItemClient):
    """Artist client whose track query always raises (transport failure)."""

    async def async_get_items(self, user_id: str, **kwargs: Any) -> dict[str, Any]:
        if "artist_ids" in kwargs:
            raise ValueError("backend down")
        return await super().async_get_items(user_id, **kwargs)


def test_play_tool_expands_grouped_artist_with_merged_physical_ids(
    tmp_path, monkeypatch
) -> None:
    # T1.g (C2 pin): two catalog records sharing one trusted MusicBrainz
    # artist id merge into one logical record; expansion queries every
    # physical id comma-joined (voice parity), starting from any id.
    mbid = "mbid-creed"
    artist_a = {
        "Id": "artist-a",
        "Name": "Creed",
        "Type": "MusicArtist",
        "ProviderIds": {"MusicBrainzArtist": mbid},
    }
    artist_b = {
        "Id": "artist-b",
        "Name": "Creed",
        "Type": "MusicArtist",
        "ProviderIds": {"MusicBrainzArtist": mbid},
    }
    tracks = [
        _track_row("a-track-1", "A1", album_id="album-1", track=1),
        _track_row(
            "b-track-1", "B1", album_id="album-2", album="Zephyr", track=1
        ),
    ]
    queue_client = FakeQueueClient()
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=(artist_a, artist_b),
        queue_client=queue_client,
        item_client=ArtistTracksItemClient(
            {"artist-a": artist_a, "artist-b": artist_b},
            tracks_by_artist={"artist-a": [tracks[0]], "artist-b": [tracks[1]]},
        ),
    )
    spy_prepare(monkeypatch)
    played = spy_play(monkeypatch)

    payload = call_play(
        hass,
        api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME],
        {"item_ids": ["artist-b"]},
    )

    assert payload["valid"] is True
    assert payload["actual"] == 2
    assert _queued_item_ids(queue_client) == ["a-track-1", "b-track-1"]
    artist_calls = _service_calls(hass, "get_artist_tracks")
    assert artist_calls
    assert artist_calls[0]["data"]["artist_id"] == "artist-a,artist-b"
    assert played[0]["id"] == "a-track-1"


def test_play_tool_expands_ungrouped_artist_by_native_id(
    tmp_path, monkeypatch
) -> None:
    # T1.g: a single (ungrouped) artist record queries its own native id.
    artist = _artist_native("artist-x", "Solitude")
    tracks = [_track_row("x-track-1", "X1", album_id="album-x", album="Zephyr")]
    queue_client = FakeQueueClient()
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=(artist,),
        queue_client=queue_client,
        item_client=ArtistTracksItemClient(
            {"artist-x": artist}, tracks_by_artist={"artist-x": tracks}
        ),
    )
    spy_prepare(monkeypatch)
    spy_play(monkeypatch)

    payload = call_play(
        hass,
        api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME],
        {"item_ids": ["artist-x"]},
    )

    assert payload["valid"] is True
    assert payload["actual"] == 1
    artist_calls = _service_calls(hass, "get_artist_tracks")
    assert artist_calls
    assert artist_calls[0]["data"]["artist_id"] == "artist-x"


def test_play_tool_artist_plan_is_sorted_by_year_album_disc_track_name(
    tmp_path, monkeypatch
) -> None:
    # T1.g: the client-side sort mirrors the voice path —
    # (year, album, disc, track, name); rows deliberately out of order.
    rows = [
        _track_row("t-2002", "Later Year", year=2002, album="Zephyr", track=1),
        _track_row(
            "t-2001-b", "Second Track", year=2001, album="Weathered", track=2
        ),
        _track_row("t-1999", "Earliest Year", year=1999, album="Weathered", track=1),
        _track_row("t-2001-a", "Alpha", year=2001, album="Weathered", track=1),
        _track_row("t-2001-c", "Bravo", year=2001, album="Weathered", track=1),
    ]
    artist = _artist_native("artist-x", "Creed")
    queue_client = FakeQueueClient()
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=(artist,),
        queue_client=queue_client,
        item_client=ArtistTracksItemClient(
            {"artist-x": artist}, tracks_by_artist={"artist-x": rows}
        ),
    )
    spy_prepare(monkeypatch)
    spy_play(monkeypatch)

    payload = call_play(
        hass,
        api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME],
        {"item_ids": ["artist-x"]},
    )

    assert payload["valid"] is True
    assert payload["actual"] == 5
    assert [item["id"] for item in payload["items"]] == [
        "t-1999",
        "t-2001-a",
        "t-2001-c",
        "t-2001-b",
        "t-2002",
    ]


def test_play_tool_artist_lookup_failure_is_pinned_and_never_touches_queue(
    tmp_path, monkeypatch
) -> None:
    # T1.e parity for artists: transport failure -> artist_lookup_failed,
    # actual=0, zero queue calls.
    queue_client = FakeQueueClient()
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=(_artist_native(),),
        queue_client=queue_client,
        item_client=FailingArtistTracksClient(
            {"artist-1": _artist_native()},
            tracks_by_artist={"artist-1": [_track_row("track-1", "T1")]},
        ),
    )

    payload = call_play(
        hass,
        api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME],
        {"item_ids": ["artist-1"]},
    )

    assert payload["valid"] is False
    assert payload["play"] is False
    assert payload["status"] == "artist_lookup_failed"
    assert payload["actual"] == 0
    assert _queued_item_ids(queue_client) == []


def test_play_tool_empty_artist_is_pinned_and_never_touches_queue(
    tmp_path, monkeypatch
) -> None:
    # T1.g: 200 with no items -> artist_empty, actual=0, zero queue calls.
    queue_client = FakeQueueClient()
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=(_artist_native(),),
        queue_client=queue_client,
        item_client=ArtistTracksItemClient(
            {"artist-1": _artist_native()}, tracks_by_artist={"artist-1": []}
        ),
    )

    payload = call_play(
        hass,
        api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME],
        {"item_ids": ["artist-1"]},
    )

    assert payload["valid"] is False
    assert payload["play"] is False
    assert payload["status"] == "artist_empty"
    assert payload["actual"] == 0
    assert _queued_item_ids(queue_client) == []


def test_play_tool_musicplaylist_container_is_rejected(
    tmp_path, monkeypatch
) -> None:
    # T1.h (D4): MusicPlaylist is a container the AI path does not expand.
    queue_client = FakeQueueClient()
    playlist = {"Id": "playlist-1", "Name": "Chill", "Type": "MusicPlaylist"}
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=(playlist,),
        queue_client=queue_client,
        item_client=FakeItemClient({"playlist-1": playlist}),
    )

    payload = call_play(
        hass,
        api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME],
        {"item_ids": ["playlist-1"]},
    )

    assert payload["valid"] is False
    assert payload["play"] is False
    assert payload["status"] == "unsupported_container"
    assert payload["actual"] == 0
    assert _queued_item_ids(queue_client) == []


def test_play_tool_playlist_container_is_rejected(
    tmp_path, monkeypatch
) -> None:
    # T1.h (D4): a plain Playlist container is likewise rejected.
    queue_client = FakeQueueClient()
    playlist = {"Id": "playlist-2", "Name": "Road Trip", "Type": "Playlist"}
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=(playlist,),
        queue_client=queue_client,
        item_client=FakeItemClient({"playlist-2": playlist}),
    )

    payload = call_play(
        hass,
        api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME],
        {"item_ids": ["playlist-2"]},
    )

    assert payload["valid"] is False
    assert payload["status"] == "unsupported_container"
    assert payload["actual"] == 0
    assert _queued_item_ids(queue_client) == []


def test_play_tool_boxset_container_is_rejected(tmp_path, monkeypatch) -> None:
    # T1.h (D4): BoxSet is a container the AI path does not expand.
    queue_client = FakeQueueClient()
    boxset = {"Id": "boxset-1", "Name": "Collection", "Type": "BoxSet"}
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=(boxset,),
        queue_client=queue_client,
        item_client=FakeItemClient({"boxset-1": boxset}),
    )

    payload = call_play(
        hass,
        api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME],
        {"item_ids": ["boxset-1"]},
    )

    assert payload["valid"] is False
    assert payload["status"] == "unsupported_container"
    assert payload["actual"] == 0
    assert _queued_item_ids(queue_client) == []


def test_play_tool_container_type_case_variant_is_rejected(
    tmp_path, monkeypatch
) -> None:
    # T1.h (D4): Type comparison is case-normalized (:203 precedent); a
    # lowercase container type is still rejected.
    queue_client = FakeQueueClient()
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=({"Id": "playlist-1", "Name": "Chill", "Type": "musicplaylist"},),
        queue_client=queue_client,
        item_client=FakeItemClient(
            {"playlist-1": {"Id": "playlist-1", "Name": "Chill", "Type": "musicplaylist"}}
        ),
    )

    payload = call_play(
        hass,
        api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME],
        {"item_ids": ["playlist-1"]},
    )

    assert payload["valid"] is False
    assert payload["status"] == "unsupported_container"
    assert payload["actual"] == 0
    assert _queued_item_ids(queue_client) == []


def test_play_tool_empty_id_native_is_rejected(tmp_path, monkeypatch) -> None:
    # T1.h (D4): malformed natives (empty Id) get the pinned status too.
    queue_client = FakeQueueClient()
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=({"Id": "item-1", "Name": "Movie", "Type": "Movie"},),
        queue_client=queue_client,
        item_client=FakeItemClient(
            {"item-1": {"Id": "", "Name": "Movie", "Type": "Movie"}}
        ),
    )

    payload = call_play(
        hass,
        api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME],
        {"item_ids": ["item-1"]},
    )

    assert payload["valid"] is False
    assert payload["status"] == "unsupported_container"
    assert payload["actual"] == 0
    assert _queued_item_ids(queue_client) == []


def test_play_tool_reset_failure_never_fails_the_call(
    tmp_path, monkeypatch
) -> None:
    # T1.i (C1): reset is best-effort — a store failure must not fail an
    # otherwise valid play.
    tracks = [
        _track_row("track-1", "T1", track=1),
        _track_row("track-2", "T2", track=2),
    ]
    queue_client = FakeQueueClient()
    hass, runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=({"Id": "album-1", "Name": "Weathered", "Type": "MusicAlbum"},),
        queue_client=queue_client,
        item_client=AlbumTracksItemClient(
            {"album-1": _album_native()}, tracks_by_album={"album-1": tracks}
        ),
    )
    spy_prepare(monkeypatch)
    spy_play(monkeypatch)

    async def broken_reset(user_id: str, album_id: str) -> None:
        raise ValueError("store down")

    monkeypatch.setattr(runtime.album_tracking_store, "reset_album", broken_reset)

    payload = call_play(
        hass,
        api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME],
        {"item_ids": ["album-1"]},
    )

    assert payload["valid"] is True
    assert _queued_item_ids(queue_client) == ["track-1", "track-2"]


def test_play_tool_without_user_id_skips_album_reset(
    tmp_path, monkeypatch
) -> None:
    # T1.i (C1, voice parity): reset is guarded on runtime.user_id.
    tracks = [_track_row("track-1", "T1", track=1)]
    queue_client = FakeQueueClient()
    hass, runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=({"Id": "album-1", "Name": "Weathered", "Type": "MusicAlbum"},),
        queue_client=queue_client,
        item_client=AlbumTracksItemClient(
            {"album-1": _album_native()}, tracks_by_album={"album-1": tracks}
        ),
    )
    run(runtime.album_tracking_store.mark_complete("USER-1", "album-1", "track-1"))
    monkeypatch.setattr(runtime, "user_id", "")

    payload = call_play(
        hass,
        api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME],
        {"item_ids": ["album-1"], "mode": "queue"},
    )

    assert payload["valid"] is True
    assert (
        runtime.album_tracking_store.completed_ids("USER-1", "album-1")
        == frozenset({"track-1"})
    )


def test_play_tool_resets_every_expanded_album_after_full_plan(
    tmp_path, monkeypatch
) -> None:
    # T1.i (C1): reset fires per collected album id, only after the whole
    # plan is valid — both albums cleared here.
    album_a_tracks = [_track_row("a-track-1", "A1", track=1)]
    album_b_tracks = [
        _track_row("b-track-1", "B1", album_id="album-2", album="Other", track=1)
    ]
    queue_client = FakeQueueClient()
    hass, runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=(
            {"Id": "album-1", "Name": "Weathered", "Type": "MusicAlbum"},
            {"Id": "album-2", "Name": "Other", "Type": "MusicAlbum"},
        ),
        queue_client=queue_client,
        item_client=AlbumTracksItemClient(
            {
                "album-1": _album_native(),
                "album-2": _album_native("album-2", "Other", "Various"),
            },
            tracks_by_album={"album-1": album_a_tracks, "album-2": album_b_tracks},
        ),
    )
    run(runtime.album_tracking_store.mark_complete("USER-1", "album-1", "a-track-1"))
    run(runtime.album_tracking_store.mark_complete("USER-1", "album-2", "b-track-1"))

    payload = call_play(
        hass,
        api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME],
        {"item_ids": ["album-1", "album-2"]},
    )

    assert payload["valid"] is True
    assert payload["actual"] == 2
    assert (
        runtime.album_tracking_store.completed_ids("USER-1", "album-1")
        == frozenset()
    )
    assert (
        runtime.album_tracking_store.completed_ids("USER-1", "album-2")
        == frozenset()
    )


def test_advancement_completes_album_queued_by_ai_tool(
    tmp_path, monkeypatch
) -> None:
    # T1.j: tracks queued by the AI path feed the normal album-advancement
    # flow — mark-then-detect (mirroring _async_process_completion) reports
    # the album complete once every queued track has been marked.
    tracks = [
        _track_row("track-1", "T1", track=1),
        _track_row("track-2", "T2", track=2),
    ]
    track_natives = {
        "track-1": {
            "Id": "track-1",
            "Name": "T1",
            "Type": "Audio",
            "AlbumId": "album-1",
        },
        "track-2": {
            "Id": "track-2",
            "Name": "T2",
            "Type": "Audio",
            "AlbumId": "album-1",
        },
    }
    queue_client = FakeQueueClient()
    hass, runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=({"Id": "album-1", "Name": "Weathered", "Type": "MusicAlbum"},),
        queue_client=queue_client,
        item_client=AlbumTracksItemClient(
            {"album-1": _album_native(), **track_natives},
            tracks_by_album={"album-1": tracks},
        ),
    )
    # Seed prior progress: the AI expansion resets it (C1) before the
    # queue is built, so advancement re-marks from scratch.
    run(runtime.album_tracking_store.mark_complete("USER-1", "album-1", "track-1"))

    payload = call_play(
        hass,
        api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME],
        {"item_ids": ["album-1"], "mode": "queue"},
    )

    assert payload["status"] == "added"
    assert _queued_item_ids(queue_client) == ["track-1", "track-2"]

    run(_async_mark_album_completion(runtime, "track-1"))
    first = run(
        _async_handle_album_completion(
            hass,
            runtime,
            player=BEDROOM_TV,
            completed_item_id="track-1",
            repeat_queue=False,
        )
    )
    assert first is None

    run(_async_mark_album_completion(runtime, "track-2"))
    second = run(
        _async_handle_album_completion(
            hass,
            runtime,
            player=BEDROOM_TV,
            completed_item_id="track-2",
            repeat_queue=False,
        )
    )
    assert second is not None
    assert second["album_complete"] is True
    assert second["album_id"] == "album-1"
    assert second["total_tracks"] == 2