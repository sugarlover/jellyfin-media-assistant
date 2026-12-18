"""Regression tests for the disambiguation -> selection playback flow (T2).

Fix contract: ``RECOVERY_STATUSES`` is narrowed to ``{"not_found"}`` only.
The disambiguation states (``multiple_matches`` / ``confirmation_required``)
are successful selection prompts that already own their speech and pending
choices — auto-play recovery must never hijack them with arbitrary catalog
audio.

These are REAL-HELPER tests: the native stack runs against the real
read-only catalog snapshot (HAOS live) — real catalog index, real resolver,
real orchestration, real pending-selection path and the REAL AI recovery
hook. Data-boundary fakes only (the repo's established seams, mirroring the
T1 evidence driver and tests/homeassistant/test_ai_play_queue.py):

* ``runtime.queue_client`` — native queue API boundary (recording fake)
* ``runtime.client`` — native Jellyfin item API boundary, serving the real
  snapshot items by Id
* ``orchestration.async_play_item`` — the final player action, spied to
  record which item starts; everything upstream is real.

Gate-level tests (F4) use FakeHass + a fake orchestrator result; they assert
the hook contract without the catalog and are not snapshot-gated.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

import pytest

from tests.homeassistant.ha_stubs import (
    FakeEntry,
    FakeHass,
    FakeState,
    Intent,
    ServiceCall,
    install_homeassistant_stubs,
)

install_homeassistant_stubs()

from homeassistant.helpers import intent as ha_intent  # noqa: E402

from custom_components.jellyfin_assist import ai_recovery, api as api_module  # noqa: E402
from custom_components.jellyfin_assist import orchestration as orchestration_module  # noqa: E402
from custom_components.jellyfin_assist.__init__ import async_setup_entry  # noqa: E402
from custom_components.jellyfin_assist.const import (  # noqa: E402
    CONF_DEFAULT_MEDIA_PLAYER,
    CONF_ENABLE_AI_TOOLS,
    CONF_PLAYBACK_TARGETS,
)
from custom_components.jellyfin_assist.intent import JellyfinAssistIntentHandler  # noqa: E402
from custom_components.jellyfin_assist.search import DEFAULT_CATALOG_MEDIA_TYPES  # noqa: E402
from custom_components.jellyfin_assist.search.catalog_cache import (  # noqa: E402
    CatalogCacheDocument,
    CatalogCacheStore,
    CatalogSnapshot,
)
from custom_components.jellyfin_assist.search.catalog_loader import (  # noqa: E402
    CatalogLoadStopReason,
)
from custom_components.jellyfin_assist.voice import (  # noqa: E402
    INTENT_MEDIA_SELECT,
    INTENT_MUSIC_ALBUM_PLAY,
    INTENT_MUSIC_SONG_ADD,
    INTENT_MUSIC_SONG_PLAY,
)

# The real read-only snapshot (never copied into the repo, never modified).
SNAPSHOT = Path("/sources/ai-context/haos-live/_JMA_CATALOG.json")
requires_snapshot = pytest.mark.skipif(
    not SNAPSHOT.exists(),
    reason="real catalog snapshot not present (read-only scope data)",
)

NO_VALID_TARGETS = ha_intent.IntentResponseErrorCode.NO_VALID_TARGETS
AI_AGENT_ID = "conversation.qwen4"

BEDROOM_TV = "media_player.bedroom_tv"
BEDROOM_SPEAKER = "media_player.bedroom_speaker"

# Real snapshot ids (T1 evidence): the two Takedown songs, in catalog order.
TAKEDOWN_IDS = [
    "2b0a90090605e6779756dafc47316cdc",
    "576878f4e067737763dd282921cace41",
]
SECOND_TAKEDOWN_ID = "576878f4e067737763dd282921cace41"

# Native prompts/speech captured from the real stack at the baseline (T1).
TAKEDOWN_PROMPT = (
    'I found 2 possible matches for "Takedown".\n'
    "1. Takedown by Various Artists (2025)\n"
    "2. Takedown by Various Artists (2025)\n"
    "\n"
    "Please select a number."
)
# The same ambiguous query spoken as an add request: the native
# multiple_matches prompt with the add-flow heading (H3).
ADD_TAKEDOWN_PROMPT = (
    'I found 2 possible matches for "take down".\n'
    "1. Takedown by Various Artists (2025)\n"
    "2. Takedown by Various Artists (2025)\n"
    "\n"
    "Please select a number."
)
GARBAGE_QUERY = "zzqx nonexistent query 778291"
NOT_FOUND_SPEECH = f'I could not find anything matching "{GARBAGE_QUERY}".'
CONFIRMATION_QUERY = "your idle"
CONFIRMATION_ITEM_ID = "a03c36ad57ecc2b15f1de5bd4d9e129a"
CONFIRMATION_SPEECH = (
    "I found Your Idol by Various Artists from K\u2010Pop Demon Hunters: "
    'Soundtrack From the Netflix Film. Did you mean that? Say "select number one" to confirm.'
)
ALBUM_QUERY = "Nineteen Minutes"
ALBUM_IDS = [
    "3a338c5b66131161a9fffa3bc57e400d",
    "b1dd476a22133805656b40ea329c490e",
    "560c7ce43a9fa8fa0b983a4b7732428e",
]
ALBUM_PROMPT = (
    'I found 3 possible matches for "Nineteen Minutes".\n'
    "1. Audible - Nineteen Minutes (Unabridged), Part 1\n"
    "2. Audible - Nineteen Minutes (Unabridged), Part 2\n"
    "3. Audible - Nineteen Minutes (Unabridged), Part 3\n"
    "\n"
    "Please select a number."
)


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def _speech(response: Any) -> str:
    return response.speech["plain"]["speech"]


class RecordingQueueClient:
    """Native queue API boundary: records settings/clear/add calls."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def _response(self, content: dict[str, Any]) -> dict[str, Any]:
        return {
            "status": 200,
            "content": {"success": True, "status": "ok", **content},
            "headers": {"Server": "jma-test"},
        }

    async def async_settings(self, *, player, repeat_item=False, repeat_queue=False):
        self.calls.append(("settings", {}))
        return self._response({})

    async def async_clear(self, *, player):
        self.calls.append(("clear", {}))
        return self._response({})

    async def async_add(self, *, player, item):
        self.calls.append(("add", {"id": item.get("id")}))
        return self._response({})


class NativeItemClient:
    """Native Jellyfin item API boundary: serves the real snapshot items."""

    def __init__(self, items_by_id: dict[str, dict[str, Any]], all_items: list) -> None:
        self.items = items_by_id
        self.all_items = all_items

    async def async_get_item(self, user_id, item_id, **kwargs):
        item = self.items.get(item_id)
        if item is None:
            raise ValueError(f"Item {item_id} not found")
        return dict(item)

    async def async_get_items(self, user_id, *, parent_id=None, **kwargs):
        rows = [
            dict(it)
            for it in self.all_items
            if parent_id is None or str(it.get("ParentId")) == str(parent_id)
        ]
        return {"Items": rows, "TotalRecordCount": len(rows)}


def _connection_info():
    from custom_components.jellyfin_assist.api import JellyfinConnectionInfo

    return JellyfinConnectionInfo(
        server_id="server",
        server_name="Jellyfin",
        server_version="10.11.11",
        user_id="USER-1",
        user_name="Example User",
    )


def _build_stack(
    tmp_path: Path, items: tuple[dict[str, Any], ...], *, ai_on: bool = True
) -> tuple[FakeHass, Any, list[dict[str, Any]], Any]:
    """Stand up the real component on the real snapshot; fake only the
    data boundaries (queue client, item client, final play action)."""
    options = {
        CONF_ENABLE_AI_TOOLS: ai_on,
        CONF_DEFAULT_MEDIA_PLAYER: BEDROOM_TV,
        CONF_PLAYBACK_TARGETS: [BEDROOM_TV, BEDROOM_SPEAKER],
    }
    path = tmp_path / ".storage" / "jellyfin_assist" / "catalog-entry-1.json"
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
    entry = FakeEntry(
        "entry-1",
        {
            "server_url": "http://jellyfin.local:8096",
            "user_id": "USER-1",
            "verify_ssl": True,
            "api_key": "test-api-key",
        },
        options=options,
    )
    hass = FakeHass(
        tmp_path,
        session=object(),
        entries=[entry],
        states=[
            FakeState(BEDROOM_TV, friendly_name="Bedroom TV"),
            FakeState(BEDROOM_SPEAKER, friendly_name="Bedroom Speaker"),
        ],
    )
    with mock.patch.object(
        api_module.JellyfinApiClient,
        "async_validate_connection",
        lambda self, user_id="": asyncio.sleep(0, result=_connection_info()),
    ):
        assert run(async_setup_entry(hass, entry)) is True
    runtime = entry.runtime_data
    runtime.queue_client = RecordingQueueClient()
    runtime.client = NativeItemClient(
        {str(it.get("Id")): it for it in items}, list(items)
    )

    played: list[dict[str, Any]] = []

    async def spy_play(hass_, runtime_, *, item, media_player, **kwargs):
        played.append({"id": item.get("id"), "name": item.get("name")})
        return {"success": True, "status": "playing", "message": "Playing."}

    patcher = mock.patch.object(orchestration_module, "async_play_item", spy_play)
    patcher.start()
    return hass, runtime, played, patcher


@pytest.fixture(scope="module")
def items() -> tuple[dict[str, Any], ...]:
    raw = json.loads(SNAPSHOT.read_text())
    return tuple(raw["snapshot"]["items"])


@pytest.fixture
def stack(tmp_path: Path, items: tuple[dict[str, Any], ...]):
    hass, runtime, played, patcher = _build_stack(tmp_path, items)
    try:
        yield hass, runtime, played
    finally:
        patcher.stop()


def _song_play_intent(
    hass: FakeHass,
    query: str,
    *,
    agent_id: str | None = None,
    context: Any = None,
):
    kwargs: dict[str, Any] = {}
    if agent_id is not None:
        kwargs["conversation_agent_id"] = agent_id
    return Intent(
        hass,
        {"song_request": {"value": query}, "media_player": {"value": BEDROOM_TV}},
        context=context if context is not None else object(),
        **kwargs,
    )


def _song_add_intent(
    hass: FakeHass,
    query: str,
    *,
    agent_id: str | None = None,
    context: Any = None,
):
    kwargs: dict[str, Any] = {}
    if agent_id is not None:
        kwargs["conversation_agent_id"] = agent_id
    return Intent(
        hass,
        {"song_request": {"value": query}, "media_player": {"value": BEDROOM_TV}},
        context=context if context is not None else object(),
        **kwargs,
    )


# --- H1/H2: the disambiguation -> selection flow -----------------------------


@requires_snapshot
def test_h1_ambiguous_play_preserves_selection_prompt(stack) -> None:
    """H1: ambiguous music play + AI on -> the native numbered-selection
    prompt is preserved, pending holds both Takedowns, nothing is queued or
    started (the recovery hook must not hijack multiple_matches)."""
    hass, runtime, played = stack
    resp = run(
        JellyfinAssistIntentHandler(INTENT_MUSIC_SONG_PLAY).async_handle(
            _song_play_intent(hass, "Takedown")
        )
    )

    assert _speech(resp) == TAKEDOWN_PROMPT
    pending = runtime.pending_selection
    assert [it.get("id") for it in pending["items"]] == TAKEDOWN_IDS
    assert played == []
    assert runtime.queue_client.calls == []


@requires_snapshot
def test_h2_number_two_plays_second_takedown(stack) -> None:
    """H2: the follow-up 'number 2' plays ONLY the 2nd Takedown
    (576878f4...) — the pending selection is consumed and nothing else is
    queued or started."""
    hass, runtime, played = stack
    run(
        JellyfinAssistIntentHandler(INTENT_MUSIC_SONG_PLAY).async_handle(
            _song_play_intent(hass, "Takedown")
        )
    )
    played.clear()
    runtime.queue_client.calls.clear()

    resp = run(
        JellyfinAssistIntentHandler(INTENT_MEDIA_SELECT).async_handle(
            Intent(hass, {"selection": {"value": 2}}, context=object())
        )
    )

    assert [p["id"] for p in played] == [SECOND_TAKEDOWN_ID]
    assert [c[1]["id"] for c in runtime.queue_client.calls if c[0] == "add"] == [
        SECOND_TAKEDOWN_ID
    ]
    assert runtime.pending_selection is None
    assert _speech(resp).startswith("Playing Takedown")


@requires_snapshot
def test_h3_ambiguous_add_then_selection_enqueues_only_selected(stack) -> None:
    """H3: ambiguous song ADD + AI on -> the numbered-selection prompt is
    preserved and pending holds both Takedowns with operation "add"; the
    follow-up "number 2" selection enqueues ONLY the 2nd Takedown
    (576878f4...) via queue add — zero playback started, pending consumed."""
    hass, runtime, played = stack
    resp = run(
        JellyfinAssistIntentHandler(INTENT_MUSIC_SONG_ADD).async_handle(
            _song_add_intent(hass, "take down")
        )
    )

    assert _speech(resp) == ADD_TAKEDOWN_PROMPT
    pending = runtime.pending_selection
    assert [it.get("id") for it in pending["items"]] == TAKEDOWN_IDS
    assert pending["operation"] == "add"
    assert played == []
    assert runtime.queue_client.calls == []

    resp = run(
        JellyfinAssistIntentHandler(INTENT_MEDIA_SELECT).async_handle(
            Intent(hass, {"selection": {"value": 2}}, context=object())
        )
    )

    assert [c[1]["id"] for c in runtime.queue_client.calls if c[0] == "add"] == [
        SECOND_TAKEDOWN_ID
    ]
    assert played == []
    assert runtime.pending_selection is None
    assert _speech(resp).startswith("Added")


# --- F1: not_found fall-through is untouched ---------------------------------


@requires_snapshot
def test_f1_not_found_with_configured_agent_falls_through(stack) -> None:
    """F1: not_found + AI on + non-built-in agent -> the fall-through marks
    NO_VALID_TARGETS and recovery is skipped: native speech kept, nothing
    queued or started."""
    hass, runtime, played = stack
    resp = run(
        JellyfinAssistIntentHandler(INTENT_MUSIC_SONG_PLAY).async_handle(
            _song_play_intent(hass, GARBAGE_QUERY, agent_id=AI_AGENT_ID)
        )
    )

    assert resp.error_code == NO_VALID_TARGETS
    assert _speech(resp) == NOT_FOUND_SPEECH
    assert played == []
    assert runtime.queue_client.calls == []


# --- F2: AI-off path is byte-identical ---------------------------------------


@requires_snapshot
def test_f2_ai_off_preserves_native_prompt(tmp_path: Path, items) -> None:
    """F2: AI off + multiple_matches -> the native prompt is preserved
    byte-identically and zero AI calls are made."""
    hass, runtime, played, patcher = _build_stack(tmp_path, items, ai_on=False)
    try:
        resp = run(
            JellyfinAssistIntentHandler(INTENT_MUSIC_SONG_PLAY).async_handle(
                _song_play_intent(hass, "Takedown")
            )
        )

        assert _speech(resp) == TAKEDOWN_PROMPT
        assert [
            it.get("id") for it in runtime.pending_selection["items"]
        ] == TAKEDOWN_IDS
        assert played == []
        assert runtime.queue_client.calls == []
    finally:
        patcher.stop()


# --- F3/F5: confirmation + album disambiguation keep their prompts -----------


@requires_snapshot
def test_f3_confirmation_required_preserves_prompt(stack) -> None:
    """F3: confirmation_required + AI on -> the 'Did you mean...' prompt and
    its pending item are preserved (the hook must not hijack it)."""
    hass, runtime, played = stack
    resp = run(
        JellyfinAssistIntentHandler(INTENT_MUSIC_SONG_PLAY).async_handle(
            _song_play_intent(hass, CONFIRMATION_QUERY)
        )
    )

    assert _speech(resp) == CONFIRMATION_SPEECH
    assert [
        it.get("id") for it in runtime.pending_selection["items"]
    ] == [CONFIRMATION_ITEM_ID]
    assert played == []
    assert runtime.queue_client.calls == []


@requires_snapshot
def test_f5_album_multiple_matches_preserves_prompt(stack) -> None:
    """F5: album-play multiple_matches + AI on -> the numbered-selection
    prompt and all three pending albums are preserved."""
    hass, runtime, played = stack
    resp = run(
        JellyfinAssistIntentHandler(INTENT_MUSIC_ALBUM_PLAY).async_handle(
            Intent(
                hass,
                {
                    "album_request": {"value": ALBUM_QUERY},
                    "media_player": {"value": BEDROOM_TV},
                },
                context=object(),
            )
        )
    )

    assert _speech(resp) == ALBUM_PROMPT
    assert [
        it.get("id") for it in runtime.pending_selection["items"]
    ] == ALBUM_IDS
    assert played == []
    assert runtime.queue_client.calls == []


# --- F6: the recursion guard is untouched ------------------------------------


@requires_snapshot
def test_f6_recursion_guard_refuses_in_flight_context(stack) -> None:
    """F6: a recovery already in flight for the context id is refused — the
    native not-found speech is kept and nothing is queued or started."""
    hass, runtime, played = stack
    context = object()
    runtime.ai_recovery_in_flight.add(str(context))
    try:
        resp = run(
            JellyfinAssistIntentHandler(INTENT_MUSIC_SONG_PLAY).async_handle(
                _song_play_intent(hass, GARBAGE_QUERY, context=context)
            )
        )

        assert _speech(resp) == NOT_FOUND_SPEECH
        assert played == []
        assert runtime.queue_client.calls == []
        # The refusal happens before the guard adds its id: the pre-seeded
        # id is untouched (the guard only discards ids it added).
        assert str(context) in runtime.ai_recovery_in_flight
    finally:
        runtime.ai_recovery_in_flight.discard(str(context))


# --- F4: multiple_series_matches is never a recovery status (gate-level) -----


def test_f4_multiple_series_matches_never_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F4: multiple_series_matches is not in RECOVERY_STATUSES — the hook
    stays silent and the native disambiguation response is preserved."""
    calls: list[Any] = []

    def tracking_discover(_manager: Any, *a: Any, **k: Any) -> dict[str, Any]:
        calls.append(("discover", a, k))
        return {"available": True, "items": [{"id": "track-1", "name": "Track"}]}

    async def recording_play(_hass: Any, _runtime: Any, _args: Any) -> dict[str, Any]:
        calls.append(("play", _args))
        return {"play": True}

    monkeypatch.setattr(
        ai_recovery, "discover_payload_from_manager", tracking_discover
    )
    monkeypatch.setattr(ai_recovery, "async_jma_play", recording_play)

    miss_speech = 'I found 2 possible matches for "some series". Please select a number.'
    result = {
        "success": False,
        "status": "multiple_series_matches",
        "operation": "play",
        "intent": "song_request",
        "query": "some series",
        "message": miss_speech,
        "speak": miss_speech,
        "display": miss_speech,
        "playback_plan": [],
    }
    runtime = SimpleNamespace(
        catalog_manager=object(), ai_recovery_in_flight=set()
    )
    entry = FakeEntry("entry-1", {}, options={"enable_ai_tools": True})
    entry.runtime_data = runtime
    hass = FakeHass(tmp_path, entries=[entry])

    async def orchestrator(call: ServiceCall) -> dict[str, Any]:
        return dict(result)

    hass.services.async_register("jellyfin_assist", "media_orchestrator", orchestrator)

    handler = JellyfinAssistIntentHandler(INTENT_MUSIC_SONG_PLAY)
    resp = run(
        handler.async_handle(
            Intent(
                hass,
                {
                    "song_request": {"value": "some series"},
                    "media_player": {"value": "media_player.example_chromecast"},
                },
                context=object(),
            )
        )
    )

    assert _speech(resp) == miss_speech
    assert calls == []