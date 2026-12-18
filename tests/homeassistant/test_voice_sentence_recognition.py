"""Tests for packaged custom-sentence recognition and selection routing."""

from __future__ import annotations

from typing import Any

from hassil.intents import Intents
from hassil.recognize import recognize_ranked

from tests.homeassistant.ha_stubs import install_homeassistant_stubs

install_homeassistant_stubs()

from custom_components.jellyfin_assist.voice import build_voice_script_call
from custom_components.jellyfin_assist.voice_sentences import PACKAGED_SENTENCE_PATH

_INTENTS = Intents.from_files([PACKAGED_SENTENCE_PATH])


def _ranked(text: str) -> list[Any]:
    return recognize_ranked(text, _INTENTS, language="en")


def test_select_one_ranks_media_select_first() -> None:
    matches = _ranked("select one")
    assert matches, "expected 'select one' to match a JMA intent"
    top = matches[0]
    assert top.intent.name == "JellyfinAssistMediaSelect"
    assert top.entities["selection"].value == 1


def test_pick_one_ranks_media_select_first() -> None:
    matches = _ranked("pick one")
    assert matches, "expected 'pick one' to match a JMA intent"
    top = matches[0]
    assert top.intent.name == "JellyfinAssistMediaSelect"
    assert top.entities["selection"].value == 1


def test_select_number_two_preserves_media_select() -> None:
    matches = _ranked("select number two")
    assert matches, "expected 'select number two' to match a JMA intent"
    top = matches[0]
    assert top.intent.name == "JellyfinAssistMediaSelect"
    assert top.entities["selection"].value == 2


def test_select_player_name_still_routes_to_player_select() -> None:
    matches = _ranked("select kitchen speaker")
    assert matches, "expected 'select kitchen speaker' to match a JMA intent"
    top = matches[0]
    assert top.intent.name == "JellyfinAssistMediaPlayerSelect"
    assert top.entities["media_player_request"].value == "kitchen speaker"


def test_media_select_selection_builds_play_pending_call() -> None:
    call = build_voice_script_call("JellyfinAssistMediaSelect", {"selection": "1"})

    assert call.service == "play_pending_media"
    assert call.domain == "jellyfin_assist"
    assert call.data == {"selection": 1}


def test_select_two_ranks_media_select_first() -> None:
    matches = _ranked("select 2")
    assert matches, "expected 'select 2' to match a JMA intent"
    top = matches[0]
    assert top.intent.name == "JellyfinAssistMediaSelect"
    assert top.entities["selection"].value == 2


def test_select_two_word_ranks_media_select_first() -> None:
    matches = _ranked("select two")
    assert matches, "expected 'select two' to match a JMA intent"
    top = matches[0]
    assert top.intent.name == "JellyfinAssistMediaSelect"
    assert top.entities["selection"].value == 2


def test_choose_two_ranks_media_select_first() -> None:
    matches = _ranked("choose 2")
    assert matches, "expected 'choose 2' to match a JMA intent"
    top = matches[0]
    assert top.intent.name == "JellyfinAssistMediaSelect"
    assert top.entities["selection"].value == 2


def test_pick_two_ranks_media_select_first() -> None:
    matches = _ranked("pick 2")
    assert matches, "expected 'pick 2' to match a JMA intent"
    top = matches[0]
    assert top.intent.name == "JellyfinAssistMediaSelect"
    assert top.entities["selection"].value == 2


def test_number_two_ranks_media_select_first() -> None:
    matches = _ranked("number 2")
    assert matches, "expected 'number 2' to match a JMA intent"
    top = matches[0]
    assert top.intent.name == "JellyfinAssistMediaSelect"
    assert top.entities["selection"].value == 2