"""AI recovery hook for failed native music play-start intents (Phase 2, T1).

Thin safety net on top of the direct tool-call path (plan D1). It fires ONLY
on the four failed music play-start intents (D7), ONLY when the AI tools are
enabled, and ONLY when the native result proves nothing was played: a failed
music-play status with an empty ``playback_plan`` (D3). A recursion guard (D2)
tracks in-flight recovery context ids on the runtime, so a recovery is
performed exactly once per context and never recurses.

The module is HA-dependent (it resolves the config entry and its runtime)
but reuses the existing discovery and play machinery — it never rewrites the
resolver, never adds a new entry point, and never mutates the catalog. When
the AI tools are disabled, the function returns ``None`` before touching any
AI code path, keeping the native response byte-for-byte identical.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .ai_actions import async_jma_play
from .ai_tools import (
    JMA_DISCOVER_DEFAULT_LIMIT,
    JMA_PLAY_MAX_ITEMS,
    discover_payload_from_manager,
)
from .configuration import JellyfinBehaviorSettings
from .const import DOMAIN
from .voice import (
    INTENT_MUSIC_ALBUM_PLAY,
    INTENT_MUSIC_ARTIST_PLAY,
    INTENT_MUSIC_GENRE_PLAY,
    INTENT_MUSIC_SONG_PLAY,
    VoiceIntentValidationError,
    build_voice_script_call,
)

# D7: the recovery hook is locked to the four music play-start intents. The
# add/resume/playlist/media-select/movie and every non-music intent is
# intentionally excluded — they carry distinct mutation semantics that Phase 2
# recovery must not touch.
RECOVERY_PLAY_INTENTS: frozenset[str] = frozenset(
    {
        INTENT_MUSIC_ALBUM_PLAY,
        INTENT_MUSIC_SONG_PLAY,
        INTENT_MUSIC_GENRE_PLAY,
        INTENT_MUSIC_ARTIST_PLAY,
    }
)

# D3: only a true failure (``not_found``) with an empty playback plan is
# recovered. The disambiguation states (``multiple_matches`` /
# ``confirmation_required``) are selection successes that already own the
# native prompt + pending choices; auto-play recovery must never hijack them.
RECOVERY_STATUSES: frozenset[str] = frozenset({"not_found"})


def _context_id(context: Any) -> str:
    """Reduce one Home Assistant context to its stable string id."""
    value = getattr(context, "id", None)
    if value is None:
        value = context
    return str(value)


def _resolve_entry_and_runtime(hass: Any) -> tuple[Any, Any]:
    """Resolve the single loaded config entry and its runtime.

    Mirrors ``services.py``: the per-entry runtime is ``entry.runtime_data``.
    Absent / ambiguous / not-yet-loaded entries yield ``(None, None)`` so the
    hook stays silent rather than guessing.
    """
    loaded = hass.config_entries.async_loaded_entries(DOMAIN)
    if len(loaded) != 1:
        return None, None
    entry = loaded[0]
    runtime = getattr(entry, "runtime_data", None)
    if runtime is None:
        return None, None
    return entry, runtime


def _behavior(entry: Any) -> JellyfinBehaviorSettings:
    """Read the AI-tools flag through the same path as setup.

    A malformed configuration must not silently flip AI on; that keeps the
    AI-off path byte-identical.
    """
    try:
        return JellyfinBehaviorSettings.from_mappings(
            entry.options, legacy_data=entry.data
        )
    except Exception:  # noqa: BLE001 - keep AI off on any config fault.
        return JellyfinBehaviorSettings()


def _recovery_request(
    intent_type: str, slots: Mapping[str, Any]
) -> dict[str, Any] | None:
    """Derive the discovery request from the same slots as the native call."""
    try:
        call = build_voice_script_call(intent_type, slots)
    except VoiceIntentValidationError:
        return None
    return call.data


def _item_names(items: list[Any]) -> str:
    """Build a short, spoken-friendly summary from the top discover items."""
    names: list[str] = []
    for item in items[:3]:
        name = item.get("name") if isinstance(item, Mapping) else None
        if name:
            names.append(str(name))
    if not names:
        return "that music"
    if len(names) == 1:
        return names[0]
    if len(names) == 2:
        return f"{names[0]} and {names[1]}"
    return ", ".join(names[:2]) + f" and {len(items) - 2} more"


async def _recover(
    hass: Any, runtime: Any, intent_type: str, slots: Mapping[str, Any]
) -> str:
    """Run one discovery-then-play recovery; always return spoken text."""
    data = _recovery_request(intent_type, slots)
    if data is None:
        return "I couldn't find that music in your library."
    query = str(data.get("query", ""))
    artist = data.get("artist")
    if artist in (None, ""):
        artist = None

    # ALBUM_PLAY: the album name IS the query slot. Pass it as a structured
    # album filter so the discovery performs the Album→track child lookup
    # (D9) instead of a free-text scan that would match arbitrary tracks.
    album = query if intent_type == INTENT_MUSIC_ALBUM_PLAY else None

    # Reuse jma.discover (D4): on-demand retrieval, never bulk injection.
    discovered = discover_payload_from_manager(
        runtime.catalog_manager,
        query,
        media_type="audio",
        artist=artist,
        album=album,
        limit=JMA_DISCOVER_DEFAULT_LIMIT,
    )
    raw_items = discovered.get("items") if isinstance(discovered, Mapping) else None
    items = list(raw_items) if isinstance(raw_items, list) else []
    item_ids: list[str] = []
    for item in items:
        item_id = item.get("id") if isinstance(item, Mapping) else None
        if item_id:
            item_ids.append(str(item_id))

    if not discovered.get("available") or not item_ids:
        if query:
            return f"I couldn't find music matching {query} in your library."
        return "I couldn't find that music in your library."

    # Reuse jma.play (D4/plan reuse list): clear, queue and start.
    play_result = await async_jma_play(
        hass,
        runtime,
        {
            "item_ids": item_ids,
            "mode": "play",
            "requested_count": min(len(item_ids), JMA_PLAY_MAX_ITEMS),
        },
    )
    if isinstance(play_result, Mapping) and play_result.get("play"):
        return f"Playing {_item_names(items)}."
    message = _play_message(play_result)
    if message:
        return message
    if query:
        return f"I couldn't start playing {query}."
    return "I couldn't start playing that music."


def _play_message(play_result: Any) -> str:
    """Pull a definite, spoken-friendly line from a play payload."""
    if not isinstance(play_result, Mapping):
        return ""
    for key in ("message", "error"):
        value = play_result.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


async def async_run_ai_recovery(
    hass: Any,
    intent_type: str,
    slots: Mapping[str, Any],
    result: Mapping[str, Any],
    context: Any,
) -> str | None:
    """Run the recovery hook; return replacement speech, or ``None`` to leave
    the native response untouched.

    Order matches the plan gates:

    1. D7 — only the four music play-start intents ever trigger.
    2. resolve the single loaded entry + runtime (else silent).
    3. AI-off byte-identical — disabled tools return ``None`` before any AI
       code path runs.
    4. D3 — only a failed music-play status with an empty ``playback_plan``.
    5. D2 — recursion guard on ``runtime.ai_recovery_in_flight``; a recovery
       already in flight for this context id is refused.
    6. recover (discover → play), with the id cleared in ``finally``.
    """
    if intent_type not in RECOVERY_PLAY_INTENTS:
        return None

    context_id = _context_id(context)

    entry, runtime = _resolve_entry_and_runtime(hass)
    if entry is None or runtime is None:
        return None

    behavior = _behavior(entry)
    if not behavior.enable_ai_tools:
        return None

    if result is None:
        return None
    status = result.get("status")
    if status not in RECOVERY_STATUSES:
        return None
    playback_plan = result.get("playback_plan")
    if playback_plan not in (None, []):
        return None

    if context_id in runtime.ai_recovery_in_flight:
        return None
    runtime.ai_recovery_in_flight.add(context_id)
    try:
        return await _recover(hass, runtime, intent_type, slots)
    finally:
        runtime.ai_recovery_in_flight.discard(context_id)


__all__ = [
    "RECOVERY_PLAY_INTENTS",
    "RECOVERY_STATUSES",
    "async_run_ai_recovery",
]
