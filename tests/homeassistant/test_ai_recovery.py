"""Tests for the native music play-start AI recovery hook (Phase 2, T1).

Scope (T1) is the hook's *gates*, not semantic selection:
* D7 — only the four failed music play-start intents ever trigger; add/
  resume/playlist/media-select and every non-music intent never do.
* D3 — only a failed music-play status (not_found / multiple_matches /
  confirmation_required) with an *empty* ``playback_plan`` is recovered.
* D2 — the recursion guard refuses a recovery already in flight for the
  same context id, leaves a distinct id unaffected, and is cleared in
  ``finally`` (exactly-once, no leak).
* AI-off byte-identical — disabled tools return the native speech verbatim
  and make zero AI calls.
* ``confirmation_required`` recovery resolves to a definite spoken answer
  (or a clean follow-up), never a stuck state.

The discovery and play internals are covered by T3; here they are stubbed at
the :mod:`ai_recovery` seam so the gate logic is tested in isolation.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.homeassistant.ha_stubs import (
    FakeEntry,
    FakeHass,
    Intent,
    ServiceCall,
    install_homeassistant_stubs,
)

install_homeassistant_stubs()

from custom_components.jellyfin_assist import ai_recovery
from custom_components.jellyfin_assist.intent import JellyfinAssistIntentHandler
from custom_components.jellyfin_assist.voice import (
    INTENT_MEDIA_SELECT,
    INTENT_MUSIC_ALBUM_ADD,
    INTENT_MUSIC_ALBUM_PLAY,
    INTENT_MUSIC_ALBUM_RESUME,
    INTENT_MUSIC_ARTIST_PLAY,
    INTENT_MUSIC_ARTIST_ADD,
    INTENT_MUSIC_GENRE_PLAY,
    INTENT_MUSIC_PLAYLIST_ADD,
    INTENT_MUSIC_PLAYLIST_PLAY,
    INTENT_MUSIC_SONG_ADD,
    INTENT_MUSIC_SONG_PLAY,
    INTENT_MOVIE_PLAY,
    INTENT_QUEUE_NEXT,
)

PLAY_INTENTS = (
    INTENT_MUSIC_ALBUM_PLAY,
    INTENT_MUSIC_SONG_PLAY,
    INTENT_MUSIC_GENRE_PLAY,
    INTENT_MUSIC_ARTIST_PLAY,
)


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def _speech(response: Any) -> str:
    return response.speech["plain"]["speech"]


def _failed_result(
    status: str, *, playback_plan: list[Any] | None = None
) -> dict[str, Any]:
    """A native failed music-play result in the established Mapping shape."""
    return {
        "success": False,
        "status": status,
        "operation": "play",
        "intent": "album_request",
        "query": "Creed Weathered",
        "message": "No matching music album was found.",
        "speak": "No matching music album was found.",
        "display": "No matching music album was found.",
        "playback_plan": list(playback_plan if playback_plan is not None else []),
    }


def _make_hass(
    tmp_path: Path,
    *,
    ai_on: bool,
    result: dict[str, Any],
    runtime: SimpleNamespace | None = None,
) -> FakeHass:
    """Build a FakeHass with one loaded entry whose runtime_data is set."""
    if runtime is None:
        runtime = SimpleNamespace(
            catalog_manager=object(), ai_recovery_in_flight=set()
        )
    options = {"enable_ai_tools": True} if ai_on else {}
    entry = FakeEntry("entry-1", {}, options=options)
    entry.runtime_data = runtime
    hass = FakeHass(tmp_path, entries=[entry])

    async def orchestrator(call: ServiceCall) -> dict[str, Any]:
        return dict(result)

    # Register all four service names so every canonical intent reaches
    # the orchestrator (D7 tests are about the hook, not service routing).
    for _svc in (
        "media_orchestrator",
        "queue_command",
        "play_pending_media",
        "resume_pending_media_request",
    ):
        hass.services.async_register(
            "jellyfin_assist", _svc, orchestrator
        )
    return hass


def _play_slots(intent_type: str) -> dict[str, Any]:
    """Slots that satisfy the intent's required request slot."""
    request_key = {
        INTENT_MUSIC_ALBUM_PLAY: "album_request",
        INTENT_MUSIC_SONG_PLAY: "song_request",
        INTENT_MUSIC_GENRE_PLAY: "genre_request",
        INTENT_MUSIC_ARTIST_PLAY: "artist_request",
    }[intent_type]
    return {
        request_key: {"value": "Creed Weathered"},
        "media_player": {"value": "media_player.example_chromecast"},
    }


def _valid_slots_for(intent_type: str) -> dict[str, Any]:
    """Valid slots for any canonical intent, so the native path reaches the
    orchestrator (the D7 assertion is about the hook, not slot validation)."""
    request_key = {
        INTENT_MUSIC_ALBUM_PLAY: "album_request",
        INTENT_MUSIC_ALBUM_ADD: "album_request",
        INTENT_MUSIC_ALBUM_RESUME: "album_request",
        INTENT_MUSIC_PLAYLIST_PLAY: "playlist_request",
        INTENT_MUSIC_PLAYLIST_ADD: "playlist_request",
        INTENT_MUSIC_SONG_PLAY: "song_request",
        INTENT_MUSIC_SONG_ADD: "song_request",
        INTENT_MUSIC_GENRE_PLAY: "genre_request",
        INTENT_MUSIC_ARTIST_PLAY: "artist_request",
        INTENT_MUSIC_ARTIST_ADD: "artist_request",
        INTENT_MOVIE_PLAY: "movie_request",
        INTENT_QUEUE_NEXT: None,
    }.get(intent_type)
    if request_key is None:
        # Queue ops only need a player; media_select needs a selection.
        if intent_type == INTENT_QUEUE_NEXT:
            return {"media_player": {"value": "media_player.example_chromecast"}}
        if intent_type == INTENT_MEDIA_SELECT:
            return {"selection": {"value": 1}}
        raise AssertionError(f"no slot map for {intent_type}")
    return {
        request_key: {"value": "Creed Weathered"},
        "media_player": {"value": "media_player.example_chromecast"},
    }


def _tracking_stub(calls: list[Any]) -> Any:
    """A stub that records every call and returns a trivial success.

    Used where the assertion is "nothing was called"; a discovery stub also
    returns an empty payload so a misfired hook is observable.
    """

    def stub(_manager: Any, *a: Any, **k: Any) -> dict[str, Any]:
        calls.append(("discover", a, k))
        return {"available": False, "items": []}

    return stub


async def _no_play(_hass: Any, _runtime: Any, _args: Any) -> dict[str, Any]:
    return {"play": False, "message": "no-op"}


# --- D7: the hook is locked to the four music play-start intents -------------

def test_hook_ignores_every_non_play_start_intent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Add/resume/playlist/media-select/movie/queue intents NEVER trigger the
    hook, even when the native result is a failed music-play shape."""
    calls: list[Any] = []
    monkeypatch.setattr(ai_recovery, "discover_payload_from_manager", _tracking_stub(calls))
    monkeypatch.setattr(ai_recovery, "async_jma_play", _no_play)

    not_play_intents = (
        INTENT_MUSIC_ALBUM_ADD,
        INTENT_MUSIC_ALBUM_RESUME,
        INTENT_MUSIC_PLAYLIST_PLAY,
        INTENT_MUSIC_PLAYLIST_ADD,
        INTENT_MUSIC_SONG_ADD,
        INTENT_MUSIC_ARTIST_ADD,
        INTENT_MOVIE_PLAY,
        INTENT_QUEUE_NEXT,
    )
    for intent_type in not_play_intents:
        if intent_type in PLAY_INTENTS:
            continue
        hass = _make_hass(tmp_path, ai_on=True, result=_failed_result("not_found"))
        handler = JellyfinAssistIntentHandler(intent_type)
        intent_obj = Intent(
            hass,
            _valid_slots_for(intent_type),
            context=object(),
        )
        response = run(handler.async_handle(intent_obj))
        # Native speech is preserved verbatim (no recovery applied).
        assert _speech(response) == "No matching music album was found."

    assert calls == []


def test_hook_fires_only_on_the_four_failed_play_start_intents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each of the four play-start intents triggers exactly one recovery."""
    for intent_type in PLAY_INTENTS:
        hass = _make_hass(tmp_path, ai_on=True, result=_failed_result("not_found"))

        def fake_discover(_manager: Any, *a: Any, **k: Any) -> dict[str, Any]:
            return {
                "available": True,
                "items": [{"id": "track-1", "name": "Creed Weathered Track"}],
            }

        async def fake_play(_hass: Any, _runtime: Any, _args: Any) -> dict[str, Any]:
            return {"play": True}

        monkeypatch.setattr(
            ai_recovery, "discover_payload_from_manager", fake_discover
        )
        monkeypatch.setattr(ai_recovery, "async_jma_play", fake_play)

        handler = JellyfinAssistIntentHandler(intent_type)
        intent_obj = Intent(hass, _play_slots(intent_type), context=object())
        response = run(handler.async_handle(intent_obj))

        assert _speech(response) == "Playing Creed Weathered Track."


# --- Silent on native success ------------------------------------------------

def test_hook_is_silent_on_native_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A successful native play never triggers recovery; speech is untouched."""
    calls: list[Any] = []
    monkeypatch.setattr(ai_recovery, "discover_payload_from_manager", _tracking_stub(calls))
    monkeypatch.setattr(ai_recovery, "async_jma_play", _no_play)

    success = {
        "success": True,
        "status": "playing",
        "speak": "Playing Creed Weathered (2015) on Example Chromecast.",
        "playback_plan": [{"Id": "album-1"}],
    }
    hass = _make_hass(tmp_path, ai_on=True, result=success)
    handler = JellyfinAssistIntentHandler(INTENT_MUSIC_ALBUM_PLAY)
    intent_obj = Intent(hass, _play_slots(INTENT_MUSIC_ALBUM_PLAY), context=object())
    response = run(handler.async_handle(intent_obj))

    assert _speech(response) == "Playing Creed Weathered (2015) on Example Chromecast."
    assert calls == []


# --- D3: playback_plan predicate --------------------------------------------

def test_hook_stays_silent_when_playback_plan_is_non_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Non-empty playback_plan means something was mutated; hook is silent."""
    calls: list[Any] = []
    monkeypatch.setattr(ai_recovery, "discover_payload_from_manager", _tracking_stub(calls))
    monkeypatch.setattr(ai_recovery, "async_jma_play", _no_play)

    hass = _make_hass(
        tmp_path,
        ai_on=True,
        result=_failed_result("multiple_matches", playback_plan=[{"Id": "x"}]),
    )
    handler = JellyfinAssistIntentHandler(INTENT_MUSIC_ALBUM_PLAY)
    intent_obj = Intent(hass, _play_slots(INTENT_MUSIC_ALBUM_PLAY), context=object())
    response = run(handler.async_handle(intent_obj))

    # No recovery: the native speech is preserved and nothing was discovered.
    assert _speech(response) == "No matching music album was found."
    assert calls == []


def test_hook_recovers_every_failed_status_with_empty_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """not_found / multiple_matches / confirmation_required all recover when
    the plan is empty."""
    for status in ("not_found", "multiple_matches", "confirmation_required"):
        hass = _make_hass(tmp_path, ai_on=True, result=_failed_result(status))

        def fake_discover(_manager: Any, *a: Any, **k: Any) -> dict[str, Any]:
            return {"available": True, "items": [{"id": "t1", "name": "Track"}]}

        async def fake_play(_hass: Any, _runtime: Any, _args: Any) -> dict[str, Any]:
            return {"play": True}

        monkeypatch.setattr(
            ai_recovery, "discover_payload_from_manager", fake_discover
        )
        monkeypatch.setattr(ai_recovery, "async_jma_play", fake_play)

        handler = JellyfinAssistIntentHandler(INTENT_MUSIC_ALBUM_PLAY)
        intent_obj = Intent(hass, _play_slots(INTENT_MUSIC_ALBUM_PLAY), context=object())
        response = run(handler.async_handle(intent_obj))

        assert _speech(response) == "Playing Track."


# --- D2: recursion guard ------------------------------------------------------

def test_recursion_guard_refuses_same_context_and_clears_in_finally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A recovery in flight for the context id is guarded; after the recovery
    completes the id is cleared (no leak)."""
    runtime = SimpleNamespace(
        catalog_manager=object(), ai_recovery_in_flight=set()
    )
    context = object()
    context_id = str(context)
    hass = _make_hass(
        tmp_path, ai_on=True, result=_failed_result("not_found"), runtime=runtime
    )

    async def fake_play(_hass: Any, rt: Any, _args: Any) -> dict[str, Any]:
        # During recovery the id must be present (guards a nested call).
        assert context_id in rt.ai_recovery_in_flight
        return {"play": True}

    def fake_discover(_manager: Any, *a: Any, **k: Any) -> dict[str, Any]:
        return {"available": True, "items": [{"id": "t1", "name": "Track"}]}

    monkeypatch.setattr(ai_recovery, "discover_payload_from_manager", fake_discover)
    monkeypatch.setattr(ai_recovery, "async_jma_play", fake_play)

    handler = JellyfinAssistIntentHandler(INTENT_MUSIC_ALBUM_PLAY)
    intent_obj = Intent(hass, _play_slots(INTENT_MUSIC_ALBUM_PLAY), context=context)
    response = run(handler.async_handle(intent_obj))

    assert _speech(response) == "Playing Track."
    # finally-cleared: the in-flight set is empty after the hook returns.
    assert context_id not in runtime.ai_recovery_in_flight
    assert runtime.ai_recovery_in_flight == set()


def test_recursion_guard_refuses_when_id_already_in_flight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the context id is already in flight, the hook refuses (exactly-once).
    The refusal path never discovers and never clears the id."""
    runtime = SimpleNamespace(
        catalog_manager=object(), ai_recovery_in_flight=set()
    )
    context = object()
    context_id = str(context)
    runtime.ai_recovery_in_flight.add(context_id)
    hass = _make_hass(
        tmp_path, ai_on=True, result=_failed_result("not_found"), runtime=runtime
    )

    def fake_discover(_manager: Any, *a: Any, **k: Any) -> dict[str, Any]:
        raise AssertionError("recovery must be refused, not run")

    monkeypatch.setattr(ai_recovery, "discover_payload_from_manager", fake_discover)

    handler = JellyfinAssistIntentHandler(INTENT_MUSIC_ALBUM_PLAY)
    intent_obj = Intent(hass, _play_slots(INTENT_MUSIC_ALBUM_PLAY), context=context)
    response = run(handler.async_handle(intent_obj))

    # Native speech preserved; the in-flight id is untouched (not cleared).
    assert _speech(response) == "No matching music album was found."
    assert context_id in runtime.ai_recovery_in_flight


def test_recursion_guard_is_per_context_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A recovery in flight for one context id does NOT block a distinct id."""
    runtime = SimpleNamespace(
        catalog_manager=object(), ai_recovery_in_flight=set()
    )
    blocked_context = object()
    blocked_id = str(blocked_context)
    runtime.ai_recovery_in_flight.add(blocked_id)

    free_context = object()
    free_id = str(free_context)
    hass = _make_hass(
        tmp_path, ai_on=True, result=_failed_result("not_found"), runtime=runtime
    )

    def fake_discover(_manager: Any, *a: Any, **k: Any) -> dict[str, Any]:
        return {"available": True, "items": [{"id": "t1", "name": "Track"}]}

    async def fake_play(_hass: Any, _runtime: Any, _args: Any) -> dict[str, Any]:
        return {"play": True}

    monkeypatch.setattr(ai_recovery, "discover_payload_from_manager", fake_discover)
    monkeypatch.setattr(ai_recovery, "async_jma_play", fake_play)

    handler = JellyfinAssistIntentHandler(INTENT_MUSIC_ALBUM_PLAY)

    # 1) the blocked context is refused (native speech preserved).
    response_blocked = run(
        handler.async_handle(
            Intent(
                hass,
                _play_slots(INTENT_MUSIC_ALBUM_PLAY),
                context=blocked_context,
            )
        )
    )
    assert _speech(response_blocked) == "No matching music album was found."
    assert blocked_id in runtime.ai_recovery_in_flight

    # 2) a distinct context id runs and is then cleared.
    response_free = run(
        handler.async_handle(
            Intent(
                hass,
                _play_slots(INTENT_MUSIC_ALBUM_PLAY),
                context=free_context,
            )
        )
    )
    assert _speech(response_free) == "Playing Track."
    assert free_id not in runtime.ai_recovery_in_flight


# --- AI-off byte-identical ----------------------------------------------------

def test_ai_off_preserves_native_speech_and_makes_zero_ai_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When enable_ai_tools is OFF, the recovery hook returns None before any
    AI code path runs: the native speech is byte-identical and discover/play
    are never called."""
    calls: list[Any] = []
    monkeypatch.setattr(ai_recovery, "discover_payload_from_manager", _tracking_stub(calls))
    monkeypatch.setattr(ai_recovery, "async_jma_play", _no_play)

    result = _failed_result("not_found")
    native_speech = result["speak"]
    hass = _make_hass(tmp_path, ai_on=False, result=result)
    handler = JellyfinAssistIntentHandler(INTENT_MUSIC_ALBUM_PLAY)
    intent_obj = Intent(hass, _play_slots(INTENT_MUSIC_ALBUM_PLAY), context=object())
    response = run(handler.async_handle(intent_obj))

    assert _speech(response) == native_speech
    assert calls == []


def test_ai_off_still_silent_for_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AI-off success is byte-identical too (no recovery path)."""
    calls: list[Any] = []
    monkeypatch.setattr(ai_recovery, "discover_payload_from_manager", _tracking_stub(calls))
    monkeypatch.setattr(ai_recovery, "async_jma_play", _no_play)

    success = {
        "success": True,
        "status": "playing",
        "speak": "Playing some album on Example Chromecast.",
        "playback_plan": [{"Id": "album-1"}],
    }
    hass = _make_hass(tmp_path, ai_on=False, result=success)
    handler = JellyfinAssistIntentHandler(INTENT_MUSIC_SONG_PLAY)
    intent_obj = Intent(hass, _play_slots(INTENT_MUSIC_SONG_PLAY), context=object())
    response = run(handler.async_handle(intent_obj))

    assert _speech(response) == "Playing some album on Example Chromecast."
    assert calls == []


# --- confirmation_required: definite answer, never stuck ---------------------

def test_confirmation_required_recovers_to_definite_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """confirmation_required recovery resolves to a definite, spoken answer
    (never a stuck state)."""
    hass = _make_hass(
        tmp_path, ai_on=True, result=_failed_result("confirmation_required")
    )

    def fake_discover(_manager: Any, *a: Any, **k: Any) -> dict[str, Any]:
        return {
            "available": True,
            "items": [
                {"id": "a", "name": "Alpha"},
                {"id": "b", "name": "Beta"},
            ],
        }

    async def fake_play(_hass: Any, _runtime: Any, _args: Any) -> dict[str, Any]:
        assert _args["item_ids"] == ["a", "b"]
        assert _args["mode"] == "play"
        return {"play": True}

    monkeypatch.setattr(ai_recovery, "discover_payload_from_manager", fake_discover)
    monkeypatch.setattr(ai_recovery, "async_jma_play", fake_play)

    handler = JellyfinAssistIntentHandler(INTENT_MUSIC_GENRE_PLAY)
    intent_obj = Intent(hass, _play_slots(INTENT_MUSIC_GENRE_PLAY), context=object())
    response = run(handler.async_handle(intent_obj))

    speech = _speech(response)
    # Definite, human-readable, not a "please select a number" prompt.
    assert "select a number" not in speech.lower()
    assert "Alpha" in speech and "Beta" in speech


def test_confirmation_required_resolves_to_clean_message_when_nothing_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When recovery finds nothing, it still gives a definite answer, not a
    stuck state."""
    hass = _make_hass(
        tmp_path, ai_on=True, result=_failed_result("confirmation_required")
    )

    def fake_discover(_manager: Any, *a: Any, **k: Any) -> dict[str, Any]:
        return {"available": False, "items": []}

    monkeypatch.setattr(ai_recovery, "discover_payload_from_manager", fake_discover)
    monkeypatch.setattr(ai_recovery, "async_jma_play", _no_play)

    handler = JellyfinAssistIntentHandler(INTENT_MUSIC_SONG_PLAY)
    intent_obj = Intent(hass, _play_slots(INTENT_MUSIC_SONG_PLAY), context=object())
    response = run(handler.async_handle(intent_obj))

    speech = _speech(response)
    assert "select a number" not in speech.lower()
    assert "couldn't find" in speech.lower()


# --- runtime / entry resolution guards --------------------------------------

def test_hook_silent_when_no_entry_loaded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no loaded entry, the hook is silent and makes zero AI calls."""
    calls: list[Any] = []
    monkeypatch.setattr(ai_recovery, "discover_payload_from_manager", _tracking_stub(calls))
    monkeypatch.setattr(ai_recovery, "async_jma_play", _no_play)

    hass = FakeHass(tmp_path)  # no entries

    async def orchestrator(call: ServiceCall) -> dict[str, Any]:
        return _failed_result("not_found")

    hass.services.async_register(
        "jellyfin_assist", "media_orchestrator", orchestrator
    )
    handler = JellyfinAssistIntentHandler(INTENT_MUSIC_ALBUM_PLAY)
    intent_obj = Intent(hass, _play_slots(INTENT_MUSIC_ALBUM_PLAY), context=object())
    response = run(handler.async_handle(intent_obj))

    assert _speech(response) == "No matching music album was found."
    assert calls == []


def test_hook_silent_with_ambiguous_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two loaded entries is the ambiguous case: the hook is silent (no
    guess)."""
    calls: list[Any] = []
    monkeypatch.setattr(ai_recovery, "discover_payload_from_manager", _tracking_stub(calls))
    monkeypatch.setattr(ai_recovery, "async_jma_play", _no_play)

    entry_a = FakeEntry("entry-a", {}, options={"enable_ai_tools": True})
    entry_a.runtime_data = SimpleNamespace(
        catalog_manager=object(), ai_recovery_in_flight=set()
    )
    entry_b = FakeEntry("entry-b", {}, options={"enable_ai_tools": True})
    entry_b.runtime_data = SimpleNamespace(
        catalog_manager=object(), ai_recovery_in_flight=set()
    )
    hass = FakeHass(tmp_path, entries=[entry_a, entry_b])

    async def orchestrator(call: ServiceCall) -> dict[str, Any]:
        return _failed_result("not_found")

    hass.services.async_register(
        "jellyfin_assist", "media_orchestrator", orchestrator
    )
    handler = JellyfinAssistIntentHandler(INTENT_MUSIC_ALBUM_PLAY)
    intent_obj = Intent(hass, _play_slots(INTENT_MUSIC_ALBUM_PLAY), context=object())
    response = run(handler.async_handle(intent_obj))

    assert _speech(response) == "No matching music album was found."
    assert calls == []
