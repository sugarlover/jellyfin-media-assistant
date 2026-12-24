"""Tests for native Jellyfin Media Assistant voice intents."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from tests.homeassistant.ha_stubs import (
    FakeHass,
    Intent,
    ServiceCall,
    install_homeassistant_stubs,
)

install_homeassistant_stubs()

from custom_components.jellyfin_assist.intent import (
    JellyfinAssistIntentHandler,
    async_setup_intents,
)
from custom_components.jellyfin_assist.voice import (
    INTENT_DESCRIPTIONS,
    NATIVE_INTENT_TYPES,
    VoiceIntentValidationError,
    build_voice_script_call,
    clean_request_text,
)


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def test_native_intent_inventory_is_complete_and_described() -> None:
    assert len(NATIVE_INTENT_TYPES) == 35
    assert len(set(NATIVE_INTENT_TYPES)) == 35
    assert set(NATIVE_INTENT_TYPES) == set(INTENT_DESCRIPTIONS)
    assert all(name.startswith("JellyfinAssist") for name in NATIVE_INTENT_TYPES)


def test_request_cleanup_matches_previous_intent_script_rules() -> None:
    assert clean_request_text("  Jurassic   World!!!  ") == "Jurassic World"
    assert clean_request_text("The Sound Of Silence, ") == "The Sound Of Silence"


def test_album_request_splits_optional_artist_and_preserves_player() -> None:
    call = build_voice_script_call(
        "JellyfinAssistMusicAlbumPlay",
        {
            "album_request": "  Weathered by Creed. ",
            "media_player": "media_player.example_chromecast",
        },
    )

    assert call.service == "media_orchestrator"
    assert call.domain == "jellyfin_assist"
    assert call.data == {
        "query": "Weathered",
        "artist": "Creed",
        "media_type": "MusicAlbum",
        "media_player": "media_player.example_chromecast",
        "operation": "play",
    }


def test_episode_title_request_splits_series_qualifier() -> None:
    call = build_voice_script_call(
        "JellyfinAssistEpisodeTitleAdd",
        {
            "episode_request": "Pilot from the show Lost",
            "media_player": "media_player.example_chromecast",
        },
    )

    assert call.data == {
        "query": "Pilot",
        "series": "Lost",
        "media_type": "Episode",
        "media_player": "media_player.example_chromecast",
        "operation": "add",
    }


def test_show_request_forwards_season_and_episode() -> None:
    call = build_voice_script_call(
        "JellyfinAssistShowPlay",
        {
            "show_request": "The Simpsons",
            "season": "2",
            "episode": 3,
        },
    )

    assert call.data == {
        "query": "The Simpsons",
        "media_type": "Series",
        "media_player": "",
        "operation": "play",
        "season": 2,
        "episode": 3,
    }


def test_queue_request_prefers_spoken_player_request() -> None:
    call = build_voice_script_call(
        "JellyfinAssistQueueStatus",
        {
            "media_player_request": "Basement TV",
            "media_player": "media_player.example_chromecast",
        },
    )

    assert call.service == "queue_command"
    assert call.domain == "jellyfin_assist"
    assert call.data == {
        "operation": "queue_status",
        "media_player": "Basement TV",
    }


def test_pending_selection_and_player_follow_up_use_native_actions() -> None:
    select = build_voice_script_call(
        "JellyfinAssistMediaSelect",
        {"selection": "2"},
    )
    player = build_voice_script_call(
        "JellyfinAssistMediaPlayerSelect",
        {"media_player_request": "Basement", "media_player_kind": "TV"},
    )

    assert select.service == "play_pending_media"
    assert select.domain == "jellyfin_assist"
    assert select.data == {"selection": 2}
    assert player.service == "resume_pending_media_request"
    assert player.domain == "jellyfin_assist"
    assert player.data == {"media_player": "Basement TV"}


def test_invalid_pending_selection_is_rejected_before_script_call() -> None:
    with pytest.raises(VoiceIntentValidationError, match="valid result number"):
        build_voice_script_call("JellyfinAssistMediaSelect", {"selection": 0})


def test_async_setup_intents_registers_all_canonical_handlers(tmp_path: Path) -> None:
    hass = FakeHass(tmp_path)

    run(async_setup_intents(hass))

    assert set(hass.data["intent"]) == set(NATIVE_INTENT_TYPES)
    assert all(
        isinstance(handler, JellyfinAssistIntentHandler)
        for handler in hass.data["intent"].values()
    )


def test_handler_calls_native_orchestrator_and_returns_established_speech(
    tmp_path: Path,
) -> None:
    hass = FakeHass(tmp_path)
    context = object()

    async def orchestrator(call: ServiceCall) -> dict[str, Any]:
        assert call.data == {
            "query": "Jurassic World",
            "media_type": "Movie",
            "media_player": "media_player.example_chromecast",
            "operation": "play",
        }
        return {
            "success": True,
            "status": "playing",
            "speak": "Playing Jurassic World (2015) on Example Chromecast.",
        }

    hass.services.async_register(
        "jellyfin_assist",
        "media_orchestrator",
        orchestrator,
    )
    handler = JellyfinAssistIntentHandler("JellyfinAssistMoviePlay")
    intent_obj = Intent(
        hass,
        {
            "movie_request": {"value": "Jurassic World"},
            "media_player": {"value": "media_player.example_chromecast"},
        },
        context=context,
    )

    response = run(handler.async_handle(intent_obj))

    assert response.speech["plain"]["speech"] == (
        "Playing Jurassic World (2015) on Example Chromecast."
    )
    assert hass.services.calls[-1] == {
        "domain": "jellyfin_assist",
        "service": "media_orchestrator",
        "data": {
            "query": "Jurassic World",
            "media_type": "Movie",
            "media_player": "media_player.example_chromecast",
            "operation": "play",
        },
        "blocking": True,
        "return_response": True,
        "context": context,
    }


def test_handler_speaks_validation_error_without_running_action(tmp_path: Path) -> None:
    hass = FakeHass(tmp_path)
    handler = JellyfinAssistIntentHandler("JellyfinAssistMediaSelect")
    response = run(handler.async_handle(Intent(hass, {"selection": {"value": 0}})))

    assert response.speech["plain"]["speech"] == "Please provide a valid result number."
    assert hass.services.calls == []


def test_beginning_of_request_forces_start_position_zero() -> None:
    """"Play the beginning of X" starts fresh: strip the prefix and pin ticks=0."""
    call = build_voice_script_call(
        "JellyfinAssistMoviePlay",
        {
            "movie_request": "The Beginning of Interstellar",
            "media_player": "media_player.example_chromecast",
        },
    )
    assert call.data["query"] == "Interstellar"
    assert call.data["start_position_ticks"] == 0
    assert call.data == {
        "query": "Interstellar",
        "media_type": "Movie",
        "media_player": "media_player.example_chromecast",
        "operation": "play",
        "start_position_ticks": 0,
    }


def test_beginning_of_request_handles_lowercase_and_missing_the() -> None:
    call = build_voice_script_call(
        "JellyfinAssistMediaPlay",
        {"media": "beginning of Inception"},
    )
    assert call.data["query"] == "Inception"
    assert call.data["start_position_ticks"] == 0


def test_plain_play_request_does_not_set_start_position() -> None:
    call = build_voice_script_call(
        "JellyfinAssistMoviePlay",
        {"movie_request": "Interstellar"},
    )
    assert "start_position_ticks" not in call.data


def test_resume_album_request_routes_to_media_orchestrator_with_resume() -> None:
    """V6: "resume <album>" resolves to the media_orchestrator with op=resume."""
    call = build_voice_script_call(
        "JellyfinAssistMusicAlbumResume",
        {
            "album_request": "  Weathered by Creed. ",
            "media_player": "media_player.example_chromecast",
        },
    )

    assert call.service == "media_orchestrator"
    assert call.domain == "jellyfin_assist"
    assert call.data == {
        "query": "Weathered",
        "artist": "Creed",
        "media_type": "MusicAlbum",
        "media_player": "media_player.example_chromecast",
        "operation": "resume",
    }


def test_playlist_play_request_routes_to_media_orchestrator_with_play() -> None:
    """Card 4: "play the playlist X" dispatches to media_orchestrator with op=play and media_type=MusicPlaylist."""
    call = build_voice_script_call(
        "JellyfinAssistMusicPlaylistPlay",
        {
            "playlist_request": "  My Coffee Mix. ",
            "media_player": "media_player.example_chromecast",
        },
    )

    assert call.service == "media_orchestrator"
    assert call.domain == "jellyfin_assist"
    assert call.data == {
        "query": "My Coffee Mix",
        "media_type": "MusicPlaylist",
        "media_player": "media_player.example_chromecast",
        "operation": "play",
    }


def test_playlist_play_request_without_player_still_routes_play() -> None:
    """Card 4: playlist play without an explicit player still dispatches play."""
    call = build_voice_script_call(
        "JellyfinAssistMusicPlaylistPlay",
        {"playlist_request": "Morning Groove"},
    )

    assert call.service == "media_orchestrator"
    assert call.data == {
        "query": "Morning Groove",
        "media_type": "MusicPlaylist",
        "media_player": "",
        "operation": "play",
    }


def test_playlist_resume_request_routes_to_media_orchestrator_with_resume() -> None:
    """Card 4: "resume the playlist X" dispatches to media_orchestrator with op=resume and media_type=MusicPlaylist."""
    call = build_voice_script_call(
        "JellyfinAssistMusicPlaylistResume",
        {
            "playlist_request": "  My Coffee Mix. ",
            "media_player": "media_player.example_chromecast",
        },
    )

    assert call.service == "media_orchestrator"
    assert call.domain == "jellyfin_assist"
    assert call.data == {
        "query": "My Coffee Mix",
        "media_type": "MusicPlaylist",
        "media_player": "media_player.example_chromecast",
        "operation": "resume",
    }


def test_playlist_resume_request_without_player_still_routes_resume() -> None:
    """Card 4: playlist resume without an explicit player still dispatches resume."""
    call = build_voice_script_call(
        "JellyfinAssistMusicPlaylistResume",
        {"playlist_request": "Evening Wind Down"},
    )

    assert call.service == "media_orchestrator"
    assert call.data == {
        "query": "Evening Wind Down",
        "media_type": "MusicPlaylist",
        "media_player": "",
        "operation": "resume",
    }


def test_unqualified_play_request_does_not_use_playlist_type() -> None:
    """Q3: unqualified "play X" must not change what "play X" does today.

    The generic JellyfinAssistMediaPlay intent (media wildcard) resolves
    through the catalog path and never sets media_type to MusicPlaylist,
    so a playlist named X does not alter what "play X" does.
    """
    call = build_voice_script_call(
        "JellyfinAssistMediaPlay",
        {"media": "My Coffee Mix"},
    )

    # The generic play phrasing must NOT resolve to MusicPlaylist — it
    # stays on the shared resolution path (no dedicated playlist media_type).
    assert call.service == "media_orchestrator"
    assert call.data.get("media_type") != "MusicPlaylist"
    assert call.data["query"] == "My Coffee Mix"
    assert call.data["operation"] == "play"


def test_this_song_prefix_reroutes_media_play_to_audio_media_type() -> None:
    """D1: "this song X" on the generic play wildcard reroutes to the
    dedicated song intent so media_type is Audio, not a general search."""
    call = build_voice_script_call(
        "JellyfinAssistMediaPlay",
        {"media": "this song X"},
    )
    assert call.data == {
        "query": "X",
        "artist": "",
        "media_type": "Audio",
        "media_player": "",
        "operation": "play",
    }


def test_that_track_prefix_reroutes_media_add_to_audio_media_type() -> None:
    """D1: "that track X" on the generic add wildcard reroutes to the
    dedicated song intent so media_type is Audio, not a general search."""
    call = build_voice_script_call(
        "JellyfinAssistMediaAdd",
        {"media": "that track X"},
    )
    assert call.data == {
        "query": "X",
        "artist": "",
        "media_type": "Audio",
        "media_player": "",
        "operation": "add",
    }


def test_this_song_prefix_reroute_preserves_leading_the_in_title() -> None:
    """D3: a title that genuinely starts with "The" is preserved — only the
    filler "this song" is stripped, and media_type is Audio."""
    call = build_voice_script_call(
        "JellyfinAssistMediaPlay",
        {"media": "this song The Truth"},
    )
    assert call.data == {
        "query": "The Truth",
        "artist": "",
        "media_type": "Audio",
        "media_player": "",
        "operation": "play",
    }


def test_this_song_prefix_is_stripped_from_generic_media_play() -> None:
    """STT transcribes "play the song X" as "play this song X"; the
    leading music-noun filler must be stripped so query is just X."""
    call = build_voice_script_call(
        "JellyfinAssistMediaPlay",
        {"media": "this song Bohemian Rhapsody"},
    )
    assert call.data["query"] == "Bohemian Rhapsody"
    assert call.data["operation"] == "play"


def test_that_track_prefix_is_stripped_from_generic_media_play() -> None:
    """Variant: "that track X" is also stripped to just X."""
    call = build_voice_script_call(
        "JellyfinAssistMediaPlay",
        {"media": "that track Hotel California"},
    )
    assert call.data["query"] == "Hotel California"
    assert call.data["operation"] == "play"


def test_this_song_prefix_preserves_leading_the_in_title() -> None:
    """Negative: a title that genuinely starts with "The" is preserved —
    only the filler "this song" is stripped, not the title's "The"."""
    call = build_voice_script_call(
        "JellyfinAssistMediaPlay",
        {"media": "this song The Truth"},
    )
    assert call.data["query"] == "The Truth"
    assert call.data["operation"] == "play"


def test_playlist_play_handler_calls_orchestrator_and_returns_speech(
    tmp_path: Path,
) -> None:
    """Card 4: full voice path — "play the playlist X" -> intent -> service call."""
    hass = FakeHass(tmp_path)
    context = object()

    async def orchestrator(call: ServiceCall) -> dict[str, Any]:
        assert call.data == {
            "query": "My Coffee Mix",
            "media_type": "MusicPlaylist",
            "media_player": "media_player.example_chromecast",
            "operation": "play",
        }
        return {
            "success": True,
            "status": "playing",
            "speak": "Playing playlist: My Coffee Mix on Example Chromecast.",
        }

    hass.services.async_register(
        "jellyfin_assist",
        "media_orchestrator",
        orchestrator,
    )
    handler = JellyfinAssistIntentHandler("JellyfinAssistMusicPlaylistPlay")
    intent_obj = Intent(
        hass,
        {
            "playlist_request": {"value": "My Coffee Mix"},
            "media_player": {"value": "media_player.example_chromecast"},
        },
        context=context,
    )

    response = run(handler.async_handle(intent_obj))

    assert response.speech["plain"]["speech"] == (
        "Playing playlist: My Coffee Mix on Example Chromecast."
    )
    assert hass.services.calls[-1] == {
        "domain": "jellyfin_assist",
        "service": "media_orchestrator",
        "data": {
            "query": "My Coffee Mix",
            "media_type": "MusicPlaylist",
            "media_player": "media_player.example_chromecast",
            "operation": "play",
        },
        "blocking": True,
        "return_response": True,
        "context": context,
    }


def test_playlist_resume_handler_calls_orchestrator_and_returns_speech(
    tmp_path: Path,
) -> None:
    """Card 4: full voice path — "resume the playlist X" -> intent -> service call."""
    hass = FakeHass(tmp_path)
    context = object()

    async def orchestrator(call: ServiceCall) -> dict[str, Any]:
        assert call.data == {
            "query": "My Coffee Mix",
            "media_type": "MusicPlaylist",
            "media_player": "media_player.example_chromecast",
            "operation": "resume",
        }
        return {
            "success": True,
            "status": "playing",
            "speak": "Resuming playlist: playing Track 3 on Example Chromecast.",
        }

    hass.services.async_register(
        "jellyfin_assist",
        "media_orchestrator",
        orchestrator,
    )
    handler = JellyfinAssistIntentHandler("JellyfinAssistMusicPlaylistResume")
    intent_obj = Intent(
        hass,
        {
            "playlist_request": {"value": "My Coffee Mix"},
            "media_player": {"value": "media_player.example_chromecast"},
        },
        context=context,
    )

    response = run(handler.async_handle(intent_obj))

    assert response.speech["plain"]["speech"] == (
        "Resuming playlist: playing Track 3 on Example Chromecast."
    )
    assert hass.services.calls[-1] == {
        "domain": "jellyfin_assist",
        "service": "media_orchestrator",
        "data": {
            "query": "My Coffee Mix",
            "media_type": "MusicPlaylist",
            "media_player": "media_player.example_chromecast",
            "operation": "resume",
        },
        "blocking": True,
        "return_response": True,
        "context": context,
    }


def test_resume_album_request_without_player_still_routes_resume() -> None:
    call = build_voice_script_call(
        "JellyfinAssistMusicAlbumResume",
        {"album_request": "2112"},
    )

    assert call.service == "media_orchestrator"
    assert call.data == {
        "query": "2112",
        "artist": "",
        "media_type": "MusicAlbum",
        "media_player": "",
        "operation": "resume",
    }


def test_playlist_add_request_routes_to_media_orchestrator_with_add() -> None:
    """"add the playlist X to the queue" dispatches to media_orchestrator with op=add and media_type=MusicPlaylist."""
    call = build_voice_script_call(
        "JellyfinAssistMusicPlaylistAdd",
        {
            "playlist_request": "  My Coffee Mix. ",
            "media_player": "media_player.example_chromecast",
        },
    )

    assert call.service == "media_orchestrator"
    assert call.domain == "jellyfin_assist"
    assert call.data == {
        "query": "My Coffee Mix",
        "media_type": "MusicPlaylist",
        "media_player": "media_player.example_chromecast",
        "operation": "add",
    }


def test_playlist_add_player_named_sentence_dispatches_add_with_player() -> None:
    """"add the playlist X to {player}" routes to the dedicated add intent
    with op=add, media_type=MusicPlaylist, and the player value carried."""
    call = build_voice_script_call(
        "JellyfinAssistMusicPlaylistAdd",
        {
            "playlist_request": "  My Coffee Mix. ",
            "media_player": "media_player.example_chromecast",
        },
    )

    assert call.service == "media_orchestrator"
    assert call.domain == "jellyfin_assist"
    assert call.data == {
        "query": "My Coffee Mix",
        "media_type": "MusicPlaylist",
        "media_player": "media_player.example_chromecast",
        "operation": "add",
    }


def test_playlist_add_request_without_player_still_routes_add() -> None:
    """playlist add without an explicit player still dispatches add."""
    call = build_voice_script_call(
        "JellyfinAssistMusicPlaylistAdd",
        {"playlist_request": "Morning Groove"},
    )

    assert call.service == "media_orchestrator"
    assert call.data == {
        "query": "Morning Groove",
        "media_type": "MusicPlaylist",
        "media_player": "",
        "operation": "add",
    }


def test_playlist_add_handler_calls_orchestrator_and_returns_speech(
    tmp_path: Path,
) -> None:
    """Full voice path — "add the playlist X to the queue" -> intent -> service call."""
    hass = FakeHass(tmp_path)
    context = object()

    async def orchestrator(call: ServiceCall) -> dict[str, Any]:
        assert call.data == {
            "query": "My Coffee Mix",
            "media_type": "MusicPlaylist",
            "media_player": "media_player.example_chromecast",
            "operation": "add",
        }
        return {
            "success": True,
            "status": "added_to_queue",
            "speak": "Added playlist: My Coffee Mix to the queue.",
        }

    hass.services.async_register(
        "jellyfin_assist",
        "media_orchestrator",
        orchestrator,
    )
    handler = JellyfinAssistIntentHandler("JellyfinAssistMusicPlaylistAdd")
    intent_obj = Intent(
        hass,
        {
            "playlist_request": {"value": "My Coffee Mix"},
            "media_player": {"value": "media_player.example_chromecast"},
        },
        context=context,
    )

    response = run(handler.async_handle(intent_obj))

    assert response.speech["plain"]["speech"] == (
        "Added playlist: My Coffee Mix to the queue."
    )
    assert hass.services.calls[-1] == {
        "domain": "jellyfin_assist",
        "service": "media_orchestrator",
        "data": {
            "query": "My Coffee Mix",
            "media_type": "MusicPlaylist",
            "media_player": "media_player.example_chromecast",
            "operation": "add",
        },
        "blocking": True,
        "return_response": True,
        "context": context,
    }


def test_media_add_handler_reroutes_playlist_request_to_music_playlist_add(
    tmp_path: Path,
) -> None:
    """The generic add wildcard absorbing "the playlist X" re-routes to the
    dedicated playlist intent: query stripped to X, op=add, MusicPlaylist."""
    hass = FakeHass(tmp_path)
    context = object()

    async def orchestrator(call: ServiceCall) -> dict[str, Any]:
        assert call.data == {
            "query": "melissa",
            "media_type": "MusicPlaylist",
            "media_player": "media_player.example_chromecast",
            "operation": "add",
        }
        return {
            "success": True,
            "status": "added_to_queue",
            "speak": "Added playlist: melissa to the queue.",
        }

    hass.services.async_register(
        "jellyfin_assist",
        "media_orchestrator",
        orchestrator,
    )
    handler = JellyfinAssistIntentHandler("JellyfinAssistMediaAdd")
    intent_obj = Intent(
        hass,
        {
            "media": {"value": "playlist melissa"},
            "media_player": {"value": "media_player.example_chromecast"},
        },
        context=context,
    )

    response = run(handler.async_handle(intent_obj))

    assert response.speech["plain"]["speech"] == (
        "Added playlist: melissa to the queue."
    )
    assert hass.services.calls[-1] == {
        "domain": "jellyfin_assist",
        "service": "media_orchestrator",
        "data": {
            "query": "melissa",
            "media_type": "MusicPlaylist",
            "media_player": "media_player.example_chromecast",
            "operation": "add",
        },
        "blocking": True,
        "return_response": True,
        "context": context,
    }


def test_media_play_handler_reroutes_playlist_request_to_music_playlist_play(
    tmp_path: Path,
) -> None:
    """The generic play wildcard absorbing "the playlist X" re-routes to the
    dedicated playlist intent: query stripped to X, op=play, MusicPlaylist."""
    hass = FakeHass(tmp_path)
    context = object()

    async def orchestrator(call: ServiceCall) -> dict[str, Any]:
        assert call.data == {
            "query": "melissa",
            "media_type": "MusicPlaylist",
            "media_player": "media_player.example_chromecast",
            "operation": "play",
        }
        return {
            "success": True,
            "status": "playing",
            "speak": "Playing playlist: melissa on Example Chromecast.",
        }

    hass.services.async_register(
        "jellyfin_assist",
        "media_orchestrator",
        orchestrator,
    )
    handler = JellyfinAssistIntentHandler("JellyfinAssistMediaPlay")
    intent_obj = Intent(
        hass,
        {
            "media": {"value": "playlist melissa"},
            "media_player": {"value": "media_player.example_chromecast"},
        },
        context=context,
    )

    response = run(handler.async_handle(intent_obj))

    assert response.speech["plain"]["speech"] == (
        "Playing playlist: melissa on Example Chromecast."
    )
    assert hass.services.calls[-1] == {
        "domain": "jellyfin_assist",
        "service": "media_orchestrator",
        "data": {
            "query": "melissa",
            "media_type": "MusicPlaylist",
            "media_player": "media_player.example_chromecast",
            "operation": "play",
        },
        "blocking": True,
        "return_response": True,
        "context": context,
    }


def test_generic_media_request_not_starting_with_playlist_is_not_rerouted(
    tmp_path: Path,
) -> None:
    """Negative boundary: a title that does not start with "playlist " (space
    required) stays on the generic intent with no MusicPlaylist media_type."""
    hass = FakeHass(tmp_path)
    context = object()

    async def orchestrator(call: ServiceCall) -> dict[str, Any]:
        assert call.data == {
            "query": "Melissas playlist",
            "media_player": "media_player.example_chromecast",
            "operation": "add",
            "season": None,
            "episode": None,
        }
        assert "media_type" not in call.data
        return {
            "success": True,
            "status": "added_to_queue",
            "speak": "Added to the queue.",
        }

    hass.services.async_register(
        "jellyfin_assist",
        "media_orchestrator",
        orchestrator,
    )
    handler = JellyfinAssistIntentHandler("JellyfinAssistMediaAdd")
    intent_obj = Intent(
        hass,
        {
            "media": {"value": "Melissas playlist"},
            "media_player": {"value": "media_player.example_chromecast"},
        },
        context=context,
    )

    response = run(handler.async_handle(intent_obj))

    assert response.speech["plain"]["speech"] == "Added to the queue."
    assert hass.services.calls[-1] == {
        "domain": "jellyfin_assist",
        "service": "media_orchestrator",
        "data": {
            "query": "Melissas playlist",
            "media_player": "media_player.example_chromecast",
            "operation": "add",
            "season": None,
            "episode": None,
        },
        "blocking": True,
        "return_response": True,
        "context": context,
    }


def test_resume_album_handler_calls_orchestrator_and_returns_speech(
    tmp_path: Path,
) -> None:
    """Voice phrase -> intent -> service call, with the album query preserved."""
    hass = FakeHass(tmp_path)
    context = object()

    async def orchestrator(call: ServiceCall) -> dict[str, Any]:
        assert call.data == {
            "query": "Rumours",
            "artist": "Fleetwood Mac",
            "media_type": "MusicAlbum",
            "media_player": "media_player.example_chromecast",
            "operation": "resume",
        }
        return {
            "success": True,
            "status": "playing",
            "speak": "Resuming album: playing Track 3 on Example Chromecast.",
        }

    hass.services.async_register(
        "jellyfin_assist",
        "media_orchestrator",
        orchestrator,
    )
    handler = JellyfinAssistIntentHandler("JellyfinAssistMusicAlbumResume")
    intent_obj = Intent(
        hass,
        {
            "album_request": {"value": "Rumours by Fleetwood Mac"},
            "media_player": {"value": "media_player.example_chromecast"},
        },
        context=context,
    )

    response = run(handler.async_handle(intent_obj))

    assert response.speech["plain"]["speech"] == (
        "Resuming album: playing Track 3 on Example Chromecast."
    )
    assert hass.services.calls[-1] == {
        "domain": "jellyfin_assist",
        "service": "media_orchestrator",
        "data": {
            "query": "Rumours",
            "artist": "Fleetwood Mac",
            "media_type": "MusicAlbum",
            "media_player": "media_player.example_chromecast",
            "operation": "resume",
        },
        "blocking": True,
        "return_response": True,
        "context": context,
    }


# ---------------------------------------------------------------------------
# T4 A9' — registration completeness of both new intents
#
# INTENT_MUSIC_GENRE_PLAY and INTENT_MUSIC_SONG_ADD_NEXT must appear in ALL
# FOUR places: NATIVE_INTENT_TYPES, INTENT_DESCRIPTIONS, _MEDIA_REQUESTS,
# and the sentence YAML block.
# ---------------------------------------------------------------------------


def test_new_intents_registered_in_all_four_places() -> None:
    """A9': both new intents present in NATIVE_INTENT_TYPES, INTENT_DESCRIPTIONS, _MEDIA_REQUESTS."""
    from custom_components.jellyfin_assist.voice import (
        INTENT_MUSIC_GENRE_PLAY,
        INTENT_MUSIC_SONG_ADD_NEXT,
    )

    # NATIVE_INTENT_TYPES
    assert INTENT_MUSIC_GENRE_PLAY in NATIVE_INTENT_TYPES
    assert INTENT_MUSIC_SONG_ADD_NEXT in NATIVE_INTENT_TYPES

    # INTENT_DESCRIPTIONS
    assert INTENT_MUSIC_GENRE_PLAY in INTENT_DESCRIPTIONS
    assert INTENT_MUSIC_SONG_ADD_NEXT in INTENT_DESCRIPTIONS
    assert "genre" in INTENT_DESCRIPTIONS[INTENT_MUSIC_GENRE_PLAY].lower()
    assert "insert" in INTENT_DESCRIPTIONS[INTENT_MUSIC_SONG_ADD_NEXT].lower()

    # _MEDIA_REQUESTS
    from custom_components.jellyfin_assist.voice import _MEDIA_REQUESTS
    assert INTENT_MUSIC_GENRE_PLAY in _MEDIA_REQUESTS
    assert INTENT_MUSIC_SONG_ADD_NEXT in _MEDIA_REQUESTS

    # Correct (request_slot, media_type, operation) tuples
    assert _MEDIA_REQUESTS[INTENT_MUSIC_GENRE_PLAY] == ("genre_request", "MusicGenre", "play")
    assert _MEDIA_REQUESTS[INTENT_MUSIC_SONG_ADD_NEXT] == ("song_request", "Audio", "insert_next")


def test_new_intents_present_in_sentence_yaml() -> None:
    """A9': both new intents have sentence blocks in the YAML file."""
    from pathlib import Path
    yaml_path = Path(
        "custom_components/jellyfin_assist/custom_sentences/en/jellyfin_assist_media.yaml"
    )
    text = yaml_path.read_text()
    assert "JellyfinAssistMusicGenrePlay:" in text
    assert "JellyfinAssistMusicSongAddNext:" in text


# ---------------------------------------------------------------------------
# T4 A1/A9' — build_voice_script_call resolution for both new intents
# ---------------------------------------------------------------------------


def test_genre_play_request_resolves_to_media_orchestrator() -> None:
    """A1: INTENT_MUSIC_GENRE_PLAY resolves to media_orchestrator with MusicGenre + play."""
    call = build_voice_script_call(
        "JellyfinAssistMusicGenrePlay",
        {
            "genre_request": "  Jazz ",
            "media_player": "media_player.example_chromecast",
        },
    )
    assert call.service == "media_orchestrator"
    assert call.domain == "jellyfin_assist"
    assert call.data == {
        "query": "Jazz",
        "media_type": "MusicGenre",
        "media_player": "media_player.example_chromecast",
        "operation": "play",
    }


def test_song_add_next_request_resolves_to_media_orchestrator() -> None:
    """A1: INTENT_MUSIC_SONG_ADD_NEXT resolves to media_orchestrator with Audio + insert_next."""
    call = build_voice_script_call(
        "JellyfinAssistMusicSongAddNext",
        {
            "song_request": "  Bullets ",
            "media_player": "media_player.example_chromecast",
        },
    )
    assert call.service == "media_orchestrator"
    assert call.domain == "jellyfin_assist"
    assert call.data == {
        "query": "Bullets",
        "artist": "",
        "media_type": "Audio",
        "media_player": "media_player.example_chromecast",
        "operation": "insert_next",
    }


def test_song_add_next_without_player_still_routes_insert_next() -> None:
    """A1: song_add_next without an explicit player still dispatches insert_next."""
    call = build_voice_script_call(
        "JellyfinAssistMusicSongAddNext",
        {"song_request": "Bullets"},
    )
    assert call.service == "media_orchestrator"
    assert call.data == {
        "query": "Bullets",
        "artist": "",
        "media_type": "Audio",
        "media_player": "",
        "operation": "insert_next",
    }


# ---------------------------------------------------------------------------
# T4 A11' — wildcard-collision + artist-qualified routing
# ---------------------------------------------------------------------------


def test_song_add_next_splits_artist_qualifier() -> None:
    """A11': 'add the song X by Y next' splits the artist and routes to insert_next."""
    call = build_voice_script_call(
        "JellyfinAssistMusicSongAddNext",
        {
            "song_request": "Bullets by Creed",
            "media_player": "media_player.example_chromecast",
        },
    )
    assert call.service == "media_orchestrator"
    assert call.data["query"] == "Bullets"
    assert call.data["artist"] == "Creed"
    assert call.data["media_type"] == "Audio"
    assert call.data["operation"] == "insert_next"
    assert call.data["media_player"] == "media_player.example_chromecast"


def test_song_add_not_redirected_to_add_next() -> None:
    """A11': a plain 'add the song X' (no 'next') stays on op=add, not insert_next."""
    call = build_voice_script_call(
        "JellyfinAssistMusicSongAdd",
        {
            "song_request": "Bullets",
            "media_player": "media_player.example_chromecast",
        },
    )
    assert call.service == "media_orchestrator"
    assert call.data["operation"] == "add"
    assert call.data["media_type"] == "Audio"
    assert call.data["query"] == "Bullets"


# ---------------------------------------------------------------------------
# T4 A5 — services schema accepts "insert_next"
# ---------------------------------------------------------------------------


def test_player_resolution_operations_includes_insert_next() -> None:
    """A5: PLAYER_RESOLUTION_OPERATIONS (the media_orchestrator schema's operation
    constraint) must accept "insert_next"."""
    from custom_components.jellyfin_assist.const import PLAYER_RESOLUTION_OPERATIONS
    assert "insert_next" in PLAYER_RESOLUTION_OPERATIONS
