"""Tests for the local-miss AI fall-through (jma-local-miss-ai-fallthrough).

A play-start intent (generic MediaPlay + the four music play intents) that
resolves to a local search miss — ``not_found`` with an empty
``playback_plan`` — must be handed to the configured conversation agent via
Home Assistant's native no-targets fall-through: the response keeps its
``ACTION_DONE`` type and the original speech, and carries
``error_code == NO_VALID_TARGETS`` so ``_found_no_targets`` lets the Assist
pipeline consult the configured agent.

Local-only pipelines (``conversation_agent_id == HOME_ASSISTANT_AGENT``) and
AI-off or faulty configuration keep the native response byte-identical with
zero AI calls; recovery owns ``not_found`` only (built-in agents) and the
disambiguation statuses keep their native prompt — never double-handled
with the fall-through.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.homeassistant.ha_stubs import (
    HOME_ASSISTANT_AGENT,
    FakeEntry,
    FakeHass,
    Intent,
    ServiceCall,
    install_homeassistant_stubs,
)

install_homeassistant_stubs()

from homeassistant.helpers import intent as ha_intent

from custom_components.jellyfin_assist import ai_recovery
from custom_components.jellyfin_assist.intent import JellyfinAssistIntentHandler
from custom_components.jellyfin_assist.voice import (
    INTENT_MEDIA_PLAY,
    INTENT_MEDIA_SELECT,
    INTENT_MUSIC_ALBUM_ADD,
    INTENT_MUSIC_ALBUM_PLAY,
    INTENT_MUSIC_ALBUM_RESUME,
    INTENT_MUSIC_ARTIST_PLAY,
    INTENT_MUSIC_GENRE_PLAY,
    INTENT_MUSIC_PLAYLIST_PLAY,
    INTENT_MUSIC_SONG_PLAY,
    INTENT_MOVIE_PLAY,
    INTENT_QUEUE_NEXT,
)

NO_VALID_TARGETS = ha_intent.IntentResponseErrorCode.NO_VALID_TARGETS

# Any configured non-built-in conversation agent (e.g. the Qwen4 agent).
AI_AGENT_ID = "conversation.qwen4"

MISS_SPEECH = 'I could not find anything matching "sleep songs".'
RECOVERY_SPEECH = "Playing Track."

# D2: the fall-through is locked to these play-start intents only.
PLAY_START_INTENTS = (
    INTENT_MEDIA_PLAY,
    INTENT_MUSIC_ALBUM_PLAY,
    INTENT_MUSIC_SONG_PLAY,
    INTENT_MUSIC_GENRE_PLAY,
    INTENT_MUSIC_ARTIST_PLAY,
)

# Intents that must NEVER fall through (queue ops, add/resume/playlist/
# select, movie play): their miss semantics differ from play-start misses.
NON_GATED_INTENTS = (
    INTENT_QUEUE_NEXT,
    INTENT_MUSIC_ALBUM_ADD,
    INTENT_MUSIC_ALBUM_RESUME,
    INTENT_MUSIC_PLAYLIST_PLAY,
    INTENT_MEDIA_SELECT,
    INTENT_MOVIE_PLAY,
)


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def _speech(response: Any) -> str:
    return response.speech["plain"]["speech"]


def _miss_result(
    status: str = "not_found", *, playback_plan: Any = None
) -> dict[str, Any]:
    """A native search miss in the established Mapping shape."""
    return {
        "success": False,
        "status": status,
        "operation": "resolve",
        "intent": "media",
        "query": "some songs to help me go to sleep",
        "message": MISS_SPEECH,
        "speak": MISS_SPEECH,
        "display": MISS_SPEECH,
        "playback_plan": playback_plan,
    }


def _success_result() -> dict[str, Any]:
    return {
        "success": True,
        "status": "playing",
        "operation": "play",
        "intent": "media",
        "query": "some songs to help me go to sleep",
        "message": "Playing some songs on Example Chromecast.",
        "speak": "Playing some songs on Example Chromecast.",
        "display": "Playing some songs on Example Chromecast.",
        "playback_plan": [{"Id": "track-1"}],
    }


def _make_hass(
    tmp_path: Path,
    *,
    ai_on: bool = True,
    result: dict[str, Any],
    options: dict[str, Any] | None = None,
) -> FakeHass:
    """Build a FakeHass with one loaded entry whose runtime_data is set."""
    runtime = SimpleNamespace(
        catalog_manager=object(), ai_recovery_in_flight=set()
    )
    if options is None:
        options = {"enable_ai_tools": True} if ai_on else {}
    entry = FakeEntry("entry-1", {}, options=options)
    entry.runtime_data = runtime
    hass = FakeHass(tmp_path, entries=[entry])

    async def orchestrator(call: ServiceCall) -> dict[str, Any]:
        return dict(result)

    # Register all four service names so every canonical intent reaches the
    # orchestrator (the fall-through assertions are about the response mark).
    for _svc in (
        "media_orchestrator",
        "queue_command",
        "play_pending_media",
        "resume_pending_media_request",
    ):
        hass.services.async_register("jellyfin_assist", _svc, orchestrator)
    return hass


def _slots_for(intent_type: str) -> dict[str, Any]:
    """Slots that satisfy the intent's required request slot."""
    request_key = {
        INTENT_MEDIA_PLAY: "media",
        INTENT_MUSIC_ALBUM_PLAY: "album_request",
        INTENT_MUSIC_ALBUM_ADD: "album_request",
        INTENT_MUSIC_ALBUM_RESUME: "album_request",
        INTENT_MUSIC_SONG_PLAY: "song_request",
        INTENT_MUSIC_GENRE_PLAY: "genre_request",
        INTENT_MUSIC_ARTIST_PLAY: "artist_request",
        INTENT_MUSIC_PLAYLIST_PLAY: "playlist_request",
        INTENT_MOVIE_PLAY: "movie_request",
    }.get(intent_type)
    if request_key is None:
        # Queue ops only need a player; media_select needs a selection.
        if intent_type == INTENT_QUEUE_NEXT:
            return {"media_player": {"value": "media_player.example_chromecast"}}
        if intent_type == INTENT_MEDIA_SELECT:
            return {"selection": {"value": 1}}
        raise AssertionError(f"no slot map for {intent_type}")
    return {
        request_key: {"value": "some songs to help me go to sleep"},
        "media_player": {"value": "media_player.example_chromecast"},
    }


def _tracking_discover(calls: list[Any]) -> Any:
    """Records every discovery call; returns one recoverable item."""

    def stub(_manager: Any, *a: Any, **k: Any) -> dict[str, Any]:
        calls.append(("discover", a, k))
        return {"available": True, "items": [{"id": "track-1", "name": "Track"}]}

    return stub


def _recording_play(calls: list[Any]) -> Any:
    """Records every play call; returns a successful play."""

    async def play(_hass: Any, _runtime: Any, _args: Any) -> dict[str, Any]:
        calls.append(("play", _args))
        return {"play": True}

    return play


def _record_recovery(monkeypatch: pytest.MonkeyPatch, calls: list[Any]) -> None:
    """Record every recovery discovery/play call at the ai_recovery seam."""
    monkeypatch.setattr(
        ai_recovery, "discover_payload_from_manager", _tracking_discover(calls)
    )
    monkeypatch.setattr(ai_recovery, "async_jma_play", _recording_play(calls))


def _intent(hass: FakeHass, intent_type: str, *, agent_id: str | None = AI_AGENT_ID) -> Intent:
    """An Intent for the given type, attributed to the given agent."""
    return Intent(
        hass,
        _slots_for(intent_type),
        context=object(),
        conversation_agent_id=agent_id,
        text_input="play some songs to help me go to sleep",
    )


# --- Case 6: the stubs carry the fall-through surface -----------------------


def test_case6_stubs_carry_fallthrough_surface() -> None:
    """ha_stubs extends Intent/IntentResponse for the fall-through design."""
    intent_obj = Intent(
        object(),
        {"media": {"value": "x"}},
        context=object(),
        conversation_agent_id=AI_AGENT_ID,
        text_input="play some songs",
    )
    assert intent_obj.conversation_agent_id == AI_AGENT_ID
    assert intent_obj.text_input == "play some songs"
    # The default models the built-in (local-only) conversation agent.
    assert Intent(object()).conversation_agent_id == HOME_ASSISTANT_AGENT

    response = ha_intent.IntentResponse(language="en", intent=intent_obj)
    assert response.error_code is None
    response.error_code = NO_VALID_TARGETS
    assert response.error_code == NO_VALID_TARGETS
    assert NO_VALID_TARGETS == "no_valid_targets"


# --- Case 1: the fall-through mark fires on every play-start miss -----------


@pytest.mark.parametrize("intent_type", PLAY_START_INTENTS)
@pytest.mark.parametrize("playback_plan", [None, []], ids=["plan-none", "plan-empty"])
def test_case1_local_miss_marks_no_valid_targets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    intent_type: str,
    playback_plan: Any,
) -> None:
    """D1/D2/D3: a play-start search miss is marked no-targets so HA's Assist
    pipeline consults the configured agent; ACTION_DONE and the original
    speech are kept, and no further playback happens."""
    calls: list[Any] = []
    _record_recovery(monkeypatch, calls)

    hass = _make_hass(tmp_path, result=_miss_result(playback_plan=playback_plan))
    handler = JellyfinAssistIntentHandler(intent_type)
    response = run(handler.async_handle(_intent(hass, intent_type)))

    assert response.error_code == NO_VALID_TARGETS
    assert _speech(response) == MISS_SPEECH
    # Exactly one service call (the orchestrator); no recovery playback.
    assert len(hass.services.calls) == 1
    assert calls == []


# --- Case 2: a native success never falls through ---------------------------


def test_case2_success_status_never_falls_through(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[Any] = []
    _record_recovery(monkeypatch, calls)

    result = _success_result()
    hass = _make_hass(tmp_path, result=result)
    handler = JellyfinAssistIntentHandler(INTENT_MEDIA_PLAY)
    response = run(handler.async_handle(_intent(hass, INTENT_MEDIA_PLAY)))

    assert response.error_code is None
    assert _speech(response) == result["speak"]
    assert len(hass.services.calls) == 1
    assert calls == []


# --- Case 3: non-gated intents and media_player_required stay local ---------


def test_case3_media_player_required_status_stays_local(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """media_player_required is a local clarification, never a fall-through."""
    calls: list[Any] = []
    _record_recovery(monkeypatch, calls)

    hass = _make_hass(tmp_path, result=_miss_result("media_player_required"))
    handler = JellyfinAssistIntentHandler(INTENT_MEDIA_PLAY)
    response = run(handler.async_handle(_intent(hass, INTENT_MEDIA_PLAY)))

    assert response.error_code is None
    assert _speech(response) == MISS_SPEECH
    assert calls == []


@pytest.mark.parametrize("intent_type", NON_GATED_INTENTS)
def test_case3_non_gated_intents_stay_local(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, intent_type: str
) -> None:
    """Queue/add/resume/playlist/select/movie misses keep the native response
    even with a configured AI agent and AI tools enabled."""
    calls: list[Any] = []
    _record_recovery(monkeypatch, calls)

    hass = _make_hass(tmp_path, result=_miss_result())
    handler = JellyfinAssistIntentHandler(intent_type)
    response = run(handler.async_handle(_intent(hass, intent_type)))

    assert response.error_code is None
    assert _speech(response) == MISS_SPEECH
    assert calls == []


# --- Case 4: the local-only pipeline is preserved ---------------------------


def test_case4_local_only_generic_miss_preserves_native_speech(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D5: conversation_agent_id == HOME_ASSISTANT_AGENT keeps the native
    not-found response byte-identical; no fall-through, zero AI calls."""
    calls: list[Any] = []
    _record_recovery(monkeypatch, calls)

    hass = _make_hass(tmp_path, result=_miss_result())
    handler = JellyfinAssistIntentHandler(INTENT_MEDIA_PLAY)
    response = run(
        handler.async_handle(
            _intent(hass, INTENT_MEDIA_PLAY, agent_id=HOME_ASSISTANT_AGENT)
        )
    )

    assert response.error_code is None
    assert _speech(response) == MISS_SPEECH
    assert calls == []


def test_case4_local_only_music_miss_keeps_recovery_ownership(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the built-in agent the fall-through is suppressed on music
    intents; the recovery hook (agent-independent, D4) still owns not_found,
    so no fall-through marker is ever set."""
    calls: list[Any] = []
    _record_recovery(monkeypatch, calls)

    hass = _make_hass(tmp_path, result=_miss_result())
    handler = JellyfinAssistIntentHandler(INTENT_MUSIC_ALBUM_PLAY)
    response = run(
        handler.async_handle(
            _intent(hass, INTENT_MUSIC_ALBUM_PLAY, agent_id=HOME_ASSISTANT_AGENT)
        )
    )

    assert response.error_code is None
    assert _speech(response) == RECOVERY_SPEECH
    assert any(c[0] == "discover" for c in calls)


# --- Case 5: fall-through and recovery never double-handle ------------------


def test_case5_fall_through_replaces_recovery_on_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D4: on not_found for a music intent with a configured agent, the
    fall-through fires INSTEAD of recovery — no double handling, native
    speech kept, zero discovery/play calls."""
    calls: list[Any] = []
    _record_recovery(monkeypatch, calls)

    hass = _make_hass(tmp_path, result=_miss_result())
    handler = JellyfinAssistIntentHandler(INTENT_MUSIC_ALBUM_PLAY)
    response = run(handler.async_handle(_intent(hass, INTENT_MUSIC_ALBUM_PLAY)))

    assert response.error_code == NO_VALID_TARGETS
    assert _speech(response) == MISS_SPEECH
    assert calls == []


# --- Case 7: AI off / config fault preserves the native response ------------


def test_case7_ai_tools_disabled_preserves_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[Any] = []
    _record_recovery(monkeypatch, calls)

    hass = _make_hass(tmp_path, ai_on=False, result=_miss_result())
    handler = JellyfinAssistIntentHandler(INTENT_MEDIA_PLAY)
    response = run(handler.async_handle(_intent(hass, INTENT_MEDIA_PLAY)))

    assert response.error_code is None
    assert _speech(response) == MISS_SPEECH
    assert calls == []


def test_case7_config_fault_reads_ai_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A malformed enable_ai_tools must not silently flip AI on (D1)."""
    calls: list[Any] = []
    _record_recovery(monkeypatch, calls)

    hass = _make_hass(
        tmp_path, result=_miss_result(), options={"enable_ai_tools": "yes"}
    )
    handler = JellyfinAssistIntentHandler(INTENT_MEDIA_PLAY)
    response = run(handler.async_handle(_intent(hass, INTENT_MEDIA_PLAY)))

    assert response.error_code is None
    assert _speech(response) == MISS_SPEECH
    assert calls == []


def test_case7_no_loaded_entry_preserves_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Entry-resolution fault → AI off → native response preserved."""
    calls: list[Any] = []
    _record_recovery(monkeypatch, calls)

    hass = FakeHass(tmp_path, entries=[])

    async def orchestrator(call: ServiceCall) -> dict[str, Any]:
        return dict(_miss_result())

    hass.services.async_register(
        "jellyfin_assist", "media_orchestrator", orchestrator
    )
    handler = JellyfinAssistIntentHandler(INTENT_MEDIA_PLAY)
    response = run(handler.async_handle(_intent(hass, INTENT_MEDIA_PLAY)))

    assert response.error_code is None
    assert _speech(response) == MISS_SPEECH
    assert calls == []


# --- Case 8: disambiguation statuses are never recovered ---------------------


@pytest.mark.parametrize("status", ["multiple_matches", "confirmation_required"])
def test_case8_disambiguation_statuses_never_recover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    """D4: the disambiguation statuses keep the native response — the
    fall-through never fires for them (status != not_found) and recovery is
    silent (they are not in RECOVERY_STATUSES), even with AI on."""
    calls: list[Any] = []
    _record_recovery(monkeypatch, calls)

    hass = _make_hass(tmp_path, result=_miss_result(status))
    handler = JellyfinAssistIntentHandler(INTENT_MUSIC_SONG_PLAY)
    response = run(handler.async_handle(_intent(hass, INTENT_MUSIC_SONG_PLAY)))

    assert response.error_code is None
    assert _speech(response) == MISS_SPEECH
    assert calls == []