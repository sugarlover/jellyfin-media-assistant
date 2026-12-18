"""Native Home Assistant intent handlers for Jellyfin Media Assistant."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import intent

from .voice import (
    INTENT_DESCRIPTIONS,
    INTENT_MEDIA_PLAY,
    INTENT_MUSIC_ALBUM_PLAY,
    INTENT_MUSIC_ARTIST_PLAY,
    INTENT_MUSIC_GENRE_PLAY,
    INTENT_MUSIC_SONG_PLAY,
    NATIVE_INTENT_TYPES,
    VoiceIntentValidationError,
    build_voice_script_call,
)

# D2: the local-miss AI fall-through is locked to the play-start intents —
# the generic MediaPlay wildcard plus the four music play-start intents.
# Queue ops, add/resume, playlist, select and movie/show/episode misses have
# different semantics (mutation commands, clarification flows) and must
# never fall through.
_FALLTHROUGH_PLAY_INTENTS: frozenset[str] = frozenset(
    {
        INTENT_MEDIA_PLAY,
        INTENT_MUSIC_ALBUM_PLAY,
        INTENT_MUSIC_SONG_PLAY,
        INTENT_MUSIC_GENRE_PLAY,
        INTENT_MUSIC_ARTIST_PLAY,
    }
)


def _slot_values(intent_obj: intent.Intent) -> dict[str, Any]:
    """Flatten Home Assistant slot metadata to the values used by old YAML."""

    values: dict[str, Any] = {}
    for name, slot in intent_obj.slots.items():
        if isinstance(slot, Mapping):
            values[name] = slot.get("value")
        else:
            values[name] = slot
    return values


def _speech_from_result(result: Mapping[str, Any]) -> str:
    """Preserve the established Jellyfin Assist response contract."""

    for key in ("speak", "message", "display"):
        value = result.get(key)
        if value not in (None, ""):
            return str(value).strip()
    return "Jellyfin Media Assistant completed the request."


def _is_local_conversation_agent(intent_obj: intent.Intent) -> bool:
    """D5: True when the built-in Home Assistant agent handled the turn.

    A non-built-in agent id (the configured conversation agent) makes the
    utterance eligible for the AI fall-through; the built-in id means the
    turn stays local.
    """
    from homeassistant.components.conversation.const import HOME_ASSISTANT_AGENT

    return getattr(intent_obj, "conversation_agent_id", None) == HOME_ASSISTANT_AGENT


def _ai_tools_enabled(hass: Any) -> bool:
    """Read the AI-tools flag through the recovery hook's configuration path.

    Reuses :mod:`ai_recovery`'s entry/runtime resolution and behavior
    normalization so the fall-through gate can never disagree with the
    recovery hook about the flag. Any resolution fault (no or ambiguous
    entry, missing runtime, malformed configuration) reads as AI-off and
    keeps the native response byte-identical.
    """
    from .ai_recovery import _behavior, _resolve_entry_and_runtime

    entry, runtime = _resolve_entry_and_runtime(hass)
    if entry is None or runtime is None:
        return False
    return _behavior(entry).enable_ai_tools


def _local_miss_falls_through_to_agent(
    intent_type: str,
    result: Mapping[str, Any],
    intent_obj: intent.Intent,
) -> bool:
    """D1/D2/D5: should a local search miss hand the turn to the AI agent?

    All gates must hold: the intent is a play-start intent (D2), the native
    result is a ``not_found`` miss with an empty playback plan (the miss
    definition shared with the recovery hook), the conversation agent is not
    the built-in Home Assistant agent (D5), and the AI tools are enabled
    (any configuration fault reads as AI-off).
    """
    if intent_type not in _FALLTHROUGH_PLAY_INTENTS:
        return False
    if result.get("status") != "not_found":
        return False
    if result.get("playback_plan") not in (None, []):
        return False
    if _is_local_conversation_agent(intent_obj):
        return False
    return _ai_tools_enabled(intent_obj.hass)


class JellyfinAssistIntentHandler(intent.IntentHandler):
    """Dispatch one native Assist intent to a canonical Jellyfin Assist action."""

    def __init__(self, intent_type: str) -> None:
        self.intent_type = intent_type
        self.description = INTENT_DESCRIPTIONS[intent_type]

    async def async_handle(self, intent_obj: intent.Intent) -> intent.IntentResponse:
        """Handle one voice request without duplicating media runtime behavior."""

        try:
            script_call = build_voice_script_call(
                self.intent_type,
                _slot_values(intent_obj),
            )
        except VoiceIntentValidationError as err:
            response = intent_obj.create_response()
            response.async_set_speech(str(err))
            return response

        try:
            result = await intent_obj.hass.services.async_call(
                script_call.domain,
                script_call.service,
                script_call.data,
                blocking=True,
                return_response=True,
                context=intent_obj.context,
            )
        except Exception as err:
            raise intent.IntentHandleError(
                f"Jellyfin Media Assistant could not run {script_call.service}: {err}"
            ) from err

        if not isinstance(result, Mapping):
            raise intent.IntentHandleError(
                f"Jellyfin Media Assistant action {script_call.domain}.{script_call.service} returned no response"
            )

        response = intent_obj.create_response()
        response.async_set_speech(_speech_from_result(result))

        if _local_miss_falls_through_to_agent(self.intent_type, result, intent_obj):
            # D3: mark the response no-targets so Home Assistant's Assist
            # pipeline consults the configured conversation agent instead of
            # ending the turn on the local not-found speech. The response
            # type stays ACTION_DONE and the original speech is preserved;
            # never use async_set_error (it flips the type to ERROR and
            # replaces the speech) and never raise IntentHandleError (it
            # terminates the turn).
            response.error_code = intent.IntentResponseErrorCode.NO_VALID_TARGETS
            # D4: the fall-through replaces recovery on not_found for the
            # music play intents; recovery owns not_found only (built-in
            # agents). The disambiguation statuses (multiple_matches /
            # confirmation_required) keep their native prompt: they are not
            # fall-through targets and are not recovered either.
            return response

        replacement_speech = await _maybe_run_ai_recovery(
            self.intent_type,
            _slot_values(intent_obj),
            result,
            intent_obj,
        )
        if replacement_speech is not None:
            response.async_set_speech(replacement_speech)
        return response


async def _maybe_run_ai_recovery(
    intent_type: str,
    slots: dict[str, Any],
    result: Mapping[str, Any],
    intent_obj: intent.Intent,
) -> str | None:
    """Run the Phase 2 AI recovery hook, lazily.

    The :mod:`ai_recovery` module (which imports the AI action/discovery
    machinery) is only imported when this intent is one of the four music
    play-start intents, so the AI-off / non-music paths never touch it. The
    hook itself re-checks the AI-enabled flag and the dedup/recursion
    predicates (D2/D3) and returns ``None`` to leave the native response
    untouched.
    """
    # Lazy import: keeps the AI-off and every non-play-start path free of any
    # AI module import (byte-identical output, zero AI calls).
    from .ai_recovery import RECOVERY_PLAY_INTENTS, async_run_ai_recovery

    if intent_type not in RECOVERY_PLAY_INTENTS:
        return None
    return await async_run_ai_recovery(
        intent_obj.hass,
        intent_type,
        slots,
        result,
        intent_obj.context,
    )


async def async_setup_intents(hass: HomeAssistant) -> None:
    """Register canonical Jellyfin Media Assistant voice intents."""

    for intent_type in NATIVE_INTENT_TYPES:
        intent.async_register(hass, JellyfinAssistIntentHandler(intent_type))


__all__ = ["JellyfinAssistIntentHandler", "async_setup_intents"]
