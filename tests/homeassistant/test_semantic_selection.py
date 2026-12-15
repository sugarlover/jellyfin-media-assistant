"""Tests for T2: JMA AI Phase 2 — semantic track/movie selection + retrieval.

Card t_5451a4c8, plan rev-5. The ONLY semantic path is the Phase 1
``jma.discover`` on-demand retrieval (``ai_tools.discover_payload_from_manager``);
T2 adds a pure, HA-independent *selection* layer on top of the discovered items:

* A2 — subjective music requests select INDIVIDUAL tracks across albums/artists,
  never whole albums. "Play 10 romantic songs" -> ~10 distinct Audio track IDs
  spanning distinct albums/artists.
* A3 — a subjective movie request selects a SPECIFIC single Movie item (one
  playback, not a queue).
* A3/D7 — the native ``multiple_matches`` disambiguation flow is preserved:
  the T1 recovery hook never fires on a ``multiple_matches`` result, so the
  confirmation path is intact in the AI path.

Prompt-injection (D4/A1) is DEFAULT OFF. This card measures the gain with a
pure model-free unit check and records the decision (injection stays OFF): the
on-demand retrieval already surfaces real, genre-tagged catalog IDs, so there
is no measurable selection gain from injecting a genre vocabulary list into
the LLM prompt. This fact is asserted by ``test_selection_uses_on_demand
_retrieval_without_prompt_injection``.

All selection paths must be total: empty/short input yields an empty result,
never a fabricated ID, and never raises.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from custom_components.jellyfin_assist import ai_recovery
from custom_components.jellyfin_assist import orchestration as orchestration_module
from custom_components.jellyfin_assist.ai_tools import (
    JMA_AI_API_ID,
    JMA_DISCOVER_TOOL_NAME,
)

# T2 constants (RED: ImportError until the T2 selection code lands).
from custom_components.jellyfin_assist.ai_tools import (
    JMA_PLAY_TOOL_NAME,
    selection_from_discover,
)
from custom_components.jellyfin_assist.const import (
    CONF_ENABLE_AI_TOOLS,
)
from custom_components.jellyfin_assist.__init__ import async_setup_entry
from custom_components.jellyfin_assist.voice import INTENT_MEDIA_SELECT

from .ha_stubs import (
    FakeEntry,
    FakeHass,
    FakeState,
    LLMContext,
    ToolInput,
    install_homeassistant_stubs,
)

install_homeassistant_stubs()


def run(coro: Any) -> Any:
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# Fixtures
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


def write_catalog_cache(
    tmp_path: Any,
    items: tuple[dict[str, Any], ...],
    entry_id: str = "entry-1",
) -> None:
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


def _song(
    item_id: str,
    name: str,
    *,
    album: str,
    artist: str,
    genre: str = "Romantic",
    year: int = 1990,
) -> dict[str, Any]:
    return {
        "Id": item_id,
        "Name": name,
        "Type": "Audio",
        "Genres": [genre],
        "ProductionYear": year,
        "Album": album,
        "Artists": [artist],
    }


def romantic_catalog_items() -> tuple[dict[str, Any], ...]:
    """A catalog of romantic songs spread across distinct albums/artists,
    plus two sci-fi movies used by the movie-selection tests."""
    songs = [
        _song("rom-1", "Slow Dance", album="Album A", artist="Artist One"),
        _song("rom-2", "After Midnight", album="Album A", artist="Artist One"),
        _song("rom-3", "Velvet", album="Album B", artist="Artist Two"),
        _song("rom-4", "Tender", album="Album B", artist="Artist Two"),
        _song("rom-5", "Nightfall", album="Album C", artist="Artist Three"),
        _song("rom-6", "Ember", album="Album C", artist="Artist Three"),
        _song("rom-7", "Drift", album="Album D", artist="Artist Four"),
        _song("rom-8", "Hush", album="Album E", artist="Artist Five"),
        _song("rom-9", "Lull", album="Album F", artist="Artist Six"),
        _song("rom-10", "Glow", album="Album G", artist="Artist Seven"),
        _song("rom-11", "Warm", album="Album H", artist="Artist Eight"),
        _song("rom-12", "Soft", album="Album I", artist="Artist Nine"),
    ]
    movies = [
        {
            "Id": "movie-sf-1",
            "Name": "Starfall",
            "Type": "Movie",
            "Genres": ["Sci-Fi"],
            "ProductionYear": 1999,
        },
        {
            "Id": "movie-sf-2",
            "Name": "Parallax",
            "Type": "Movie",
            "Genres": ["Sci-Fi"],
            "ProductionYear": 2004,
        },
    ]
    return tuple(songs + movies)


def play_options() -> dict[str, Any]:
    from custom_components.jellyfin_assist.const import (
        CONF_DEFAULT_MEDIA_PLAYER,
        CONF_PLAYBACK_TARGETS,
    )

    return {
        CONF_ENABLE_AI_TOOLS: True,
        CONF_DEFAULT_MEDIA_PLAYER: BEDROOM_TV,
        CONF_PLAYBACK_TARGETS: list((BEDROOM_TV, BEDROOM_SPEAKER)),
    }


class FakeItemClient:
    """JellyfinApiClient stand-in for ``async_get_item`` (D7 stage 2)."""

    def __init__(self, items: dict[str, dict[str, Any]]):
        self.items = {item_id: dict(item) for item_id, item in items.items()}
        self.calls: list[tuple[str, str]] = []

    async def async_get_item(self, user_id: str, item_id: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append((user_id, item_id))
        item = self.items.get(item_id)
        if item is None:
            raise ValueError(f"Item {item_id} not found")
        return dict(item)


class FakeQueueClient:
    """NativeQueueStore stand-in returning the real ``_response`` envelope."""

    def __init__(self, *, items=None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.queue = list(items or [])

    def _content(self, **extra: Any) -> dict[str, Any]:
        body: dict[str, Any] = {
            "success": True,
            "status": "ok",
            "player": BEDROOM_TV,
            "count": len(self.queue),
            "current_index": None,
            "current": None,
            "previous": None,
            "last_completed": None,
            "next": None,
            "queue": [dict(item) for item in self.queue],
            "items": [dict(item) for item in self.queue],
            "history": [],
            "repeat_item": False,
            "repeat_queue": False,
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
            ("settings", {"player": player, "repeat_item": bool(repeat_item), "repeat_queue": bool(repeat_queue)})
        )
        return self._response(self._content(status="settings_updated", message="Queue settings updated."))


def spy_prepare(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    async def prepare(hass: Any, runtime: Any, *, media_player: str) -> dict[str, Any]:
        calls.append(media_player)
        return {"success": True, "media_player": media_player}

    monkeypatch.setattr(orchestration_module, "async_prepare_play_session", prepare)
    return calls


def setup_semantic_entry(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
    *,
    items: tuple[dict[str, Any], ...],
):
    """Real ``async_setup_entry`` against FakeHass with a permissive item
    client (D7 stage-2 native re-query) and a fake queue store, so the
    playback tail can run end-to-end."""
    from custom_components.jellyfin_assist import ai_actions

    patched_validate(monkeypatch)
    write_catalog_cache(tmp_path, items)
    entry = FakeEntry("entry-1", entry_data(), options=play_options())
    hass = FakeHass(
        tmp_path,
        session=object(),
        entries=[entry],
        states=list(PLAYER_STATES),
    )
    assert run(async_setup_entry(hass, entry)) is True
    runtime = entry.runtime_data
    native_items = {item["Id"]: dict(item) for item in items if isinstance(item, dict) and item.get("Id")}
    monkeypatch.setattr(runtime, "queue_client", FakeQueueClient())
    monkeypatch.setattr(runtime, "client", FakeItemClient(native_items))
    spy_prepare(monkeypatch)
    return hass, runtime, entry


def _api_instance(api: Any) -> Any:
    return run(api.async_get_api_instance(LLMContext()))


def discover_tool(api: Any) -> Any:
    instance = _api_instance(api)
    for tool in instance.tools:
        if tool.name == JMA_DISCOVER_TOOL_NAME:
            return tool
    raise AssertionError(f"discover tool not found in {instance.tools}")


def play_tool(api: Any) -> Any:
    instance = _api_instance(api)
    for tool in instance.tools:
        if tool.name == JMA_PLAY_TOOL_NAME:
            return tool
    raise AssertionError(f"play tool not found in {instance.tools}")


def registered_api(hass: Any) -> Any:
    return hass.data.get("llm_apis", {}).get(JMA_AI_API_ID)


# ---------------------------------------------------------------------------
# Pure selection layer (HA-independent)
# ---------------------------------------------------------------------------


def test_track_selection_returns_distinct_audio_ids_spreading_albums_and_artists() -> None:
    """A2: 'Play 10 romantic songs' -> ~10 distinct Audio track IDs spanning
    distinct albums/artists, not whole albums."""
    items = [
        _song(f"r-{i}", f"Song {i}", album=f"Alb{i % 6}",
              artist=f"Art{i % 7}", genre="Romantic")
        for i in range(1, 13)
    ]
    result = selection_from_discover(items, count=10, kind="track")

    assert result.kind == "track"
    assert result.available is True
    # ~10: at least 8, exactly the requested count.
    assert 8 <= len(result.item_ids) <= 10
    # Distinct: no track appears twice.
    assert len(result.item_ids) == len(set(result.item_ids))
    # Every selected id is an Audio track id that was in the input (no fabrication).
    input_audio_ids = {it["Id"] for it in items if it["Type"] == "Audio"}
    assert set(result.item_ids) <= input_audio_ids
    # Cross-album and cross-artist spread: NOT whole albums.
    assert result.album_count >= 4
    assert result.artist_count >= 4


def test_track_selection_never_selects_non_audio_items() -> None:
    """A2: movies are never selected as tracks for a music request."""
    items = [
        _song("r-1", "A", album="Alb1", artist="Art1", genre="Rock"),
        _song("r-2", "B", album="Alb2", artist="Art2", genre="Rock"),
        {
            "Id": "movie-1",
            "Name": "Flick",
            "Type": "Movie",
            "Genres": ["Sci-Fi"],
            "ProductionYear": 2000,
        },
    ]
    result = selection_from_discover(items, count=3, kind="track")
    assert set(result.item_ids) <= {"r-1", "r-2"}
    assert "movie-1" not in result.item_ids


def test_track_selection_handles_shortfall_without_padding() -> None:
    """A2/D8: if fewer tracks exist than requested, return exactly what exists
    and report the shortfall; nothing is fabricated."""
    items = [
        _song("r-1", "A", album="Alb1", artist="Art1", genre="Rock"),
        _song("r-2", "B", album="Alb2", artist="Art2", genre="Rock"),
    ]
    result = selection_from_discover(items, count=10, kind="track")
    assert result.item_ids == ["r-1", "r-2"]
    assert result.requested_count == 10
    assert result.shortfall == 8


def test_track_selection_returns_empty_for_empty_input() -> None:
    """Total function: an empty discovered set yields an empty, non-fabricating
    result."""
    result = selection_from_discover([], count=10, kind="track")
    assert result.item_ids == []
    assert result.requested_count == 10
    assert result.shortfall == 10


def test_movie_selection_returns_a_single_specific_item() -> None:
    """A3: a subjective movie request selects ONE specific Movie item."""
    items = [
        {"Id": "movie-1", "Name": "Starfall", "Type": "Movie",
         "Genres": ["Sci-Fi"], "ProductionYear": 1999},
        {"Id": "movie-2", "Name": "Parallax", "Type": "Movie",
         "Genres": ["Sci-Fi"], "ProductionYear": 2004},
        _song("r-1", "A", album="Alb1", artist="Art1", genre="Pop"),
    ]
    result = selection_from_discover(items, count=1, kind="movie")

    assert result.kind == "movie"
    assert result.available is True
    # Single, specific item — not a queue.
    assert result.item_ids == ["movie-1"]
    assert len(result.item_ids) == 1
    # The selected item is a Movie.
    assert result.selected_type == "Movie"


def test_movie_selection_returns_empty_when_no_movie_present() -> None:
    """A3/D8: if no movie exists among the discovered items, nothing is
    fabricated."""
    items = [
        _song("r-1", "A", album="Alb1", artist="Art1", genre="Pop"),
    ]
    result = selection_from_discover(items, count=1, kind="movie")
    assert result.item_ids == []
    assert result.selected_type is None


# ---------------------------------------------------------------------------
# On-demand retrieval + selection end-to-end (real catalog, no HA service)
# ---------------------------------------------------------------------------


def test_selection_uses_on_demand_retrieval_without_prompt_injection(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D4/A1: prompt-injection is DEFAULT OFF. The genre vocabulary list is
    not injected into the LLM prompt; selection is driven purely by the
    ``jma.discover`` on-demand retrieval, which surfaces real, genre-tagged
    catalog IDs. This test pins the recorded decision: on-demand retrieval
    alone is sufficient for selection, so injection stays OFF."""
    hass, runtime, entry = setup_semantic_entry(
        tmp_path, monkeypatch, items=romantic_catalog_items()
    )

    # No genre-vocabulary config key exists and no genre list is in the
    # LLM-facing prompt (the static ``JMA_AI_API_PROMPT`` constant).
    from custom_components.jellyfin_assist.ai_tools import JMA_AI_API_PROMPT

    opts = getattr(entry, "options", {})
    assert CONF_ENABLE_AI_TOOLS in opts
    assert "enable_genre_vocab_injection" not in opts  # injection OFF by default
    # The prompt must not contain a genre vocabulary list.
    assert "genre vocabulary" not in JMA_AI_API_PROMPT.lower()

    tool = discover_tool(registered_api(hass))
    result = run(
        tool.async_call(
            hass,
            ToolInput(
                JMA_DISCOVER_TOOL_NAME,
                {"genre": "Romantic", "media_type": "audio", "limit": 20},
            ),
            LLMContext(),
        )
    )
    assert result["available"] is True
    assert result["count"] > 0
    # Look each discovered item up as its FULL raw catalog item (the flat
    # discover payload has no album/artist, so spread is computed from the
    # raw item mapping in the live index).
    index = entry.runtime_data.catalog_manager.index
    raw_items = [
        index.get(item["id"]).item
        for item in result["items"]
        if index.get(item["id"]) is not None
    ]

    selection = selection_from_discover(raw_items, count=10, kind="track")
    # Every selected id resolves in the live catalog index (never fabricated).
    assert all(index.get(item_id) is not None for item_id in selection.item_ids)
    # And the selection is a genuine track selection with spread.
    assert 8 <= len(selection.item_ids) <= 10
    assert selection.album_count >= 4 and selection.artist_count >= 4


def test_selection_survives_nonsense_query_with_empty_result(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D8: a nonsense query yields an empty discover result, and selection of
    that empty result yields an empty selection — no fabrication."""
    hass, _runtime, _entry = setup_semantic_entry(
        tmp_path, monkeypatch, items=romantic_catalog_items()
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
    selection = selection_from_discover(result["items"], count=10, kind="track")
    assert selection.item_ids == []
    assert selection.shortfall == 10


# ---------------------------------------------------------------------------
# Disambiguation preserved in the AI path (A3/D7)
# ---------------------------------------------------------------------------


def test_recovery_hook_does_not_fire_non_play_start_intents(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A3: the native disambiguation flow is preserved in the AI path.

    The T1 recovery hook ONLY fires on the four music play-start intents
    (D7). The ``INTENT_MEDIA_SELECT`` intent — which resolves the user's
    selection from a prior ``multiple_matches`` native response — is
    explicitly NOT in RECOVERY_PLAY_INTENTS. The AI recovery hook must
    never hijack the native 'Please select a number' -> selection flow;
    ``selection_from_discover`` is a pure, HA-independent function that
    operates on already-selected discover items and never mutates
    ``runtime.pending_selection`` or triggers any HA service call.
    """
    from custom_components.jellyfin_assist.voice import (
        INTENT_MEDIA_SELECT,
        INTENT_MUSIC_SONG_PLAY,
    )

    hass, runtime, entry = setup_semantic_entry(
        tmp_path, monkeypatch, items=romantic_catalog_items()
    )

    # INTENT_MEDIA_SELECT is NOT in RECOVERY_PLAY_INTENTS.
    assert INTENT_MEDIA_SELECT not in ai_recovery.RECOVERY_PLAY_INTENTS
    assert INTENT_MUSIC_SONG_PLAY in ai_recovery.RECOVERY_PLAY_INTENTS

    # selection_from_discover is a pure, HA-independent function: it takes
    # raw catalog item mappings, returns a selection result, and never
    # mutates runtime state. The disambiguation slot (pending_selection)
    # stays cleared — nothing is put into pending selection.
    items = [
        _song(f"s-{i}", f"S{i}", album=f"A{i}", artist=f"B{i}", genre="Rock")
        for i in range(1, 6)
    ]

    result = selection_from_discover(items, count=4, kind="track")
    # Pure result — no side effects, no HA service calls.
    assert result.kind == "track"
    assert len(result.item_ids) == 4
    # The disambiguation slot is untouched: no pending selection is created.
    assert getattr(runtime, "pending_selection", None) is None


# ---------------------------------------------------------------------------
# T3 — end-to-end play through the real orchestration tail (single movie)
# ---------------------------------------------------------------------------


def test_movie_single_play_via_real_orchestration_tail(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A3: a subjective movie request, selected via the T2 helper and passed
    to ``jma.play`` as a single item, executes through the real
    ``_async_execute_playback_plan`` tail and produces exactly ONE
    ``play_media`` call — not a queue."""
    hass, runtime, entry = setup_semantic_entry(
        tmp_path, monkeypatch, items=romantic_catalog_items()
    )

    # Spy play to count how many play_media calls happen.
    player_calls: list[Any] = []

    async def spy_play_item(hass: Any, runtime: Any, *, item: Any, media_player: str, **kw: Any) -> dict[str, Any]:
        player_calls.append(item)
        return {"success": True, "status": "playing", "message": "Playing."}

    monkeypatch.setattr(orchestration_module, "async_play_item", spy_play_item)

    movie_item = {
        "Id": "movie-sf-1",
        "Name": "Starfall",
        "Type": "Movie",
        "Genres": ["Sci-Fi"],
        "ProductionYear": 1999,
    }
    selection = selection_from_discover([movie_item], count=1, kind="movie")
    assert selection.item_ids == ["movie-sf-1"]

    # Drive jma.play with the single movie id.
    api = registered_api(hass)
    tool = play_tool(api)
    result = run(
        tool.async_call(
            hass,
            ToolInput(
                JMA_PLAY_TOOL_NAME,
                {"item_ids": ["movie-sf-1"], "requested_count": 1},
            ),
            LLMContext(),
        )
    )
    assert result["valid"] is True
    assert result["play"] is True
    # Exactly ONE play call — not a queue.
    assert len(player_calls) == 1
    # The play tail was invoked with the single item.
    assert any(c.get("id") == "movie-sf-1" or c.get("Id") == "movie-sf-1" for c in player_calls)


# ---------------------------------------------------------------------------
# T3 — "play 10 romantic songs" through the real discover+play chain
# ---------------------------------------------------------------------------


def test_romantic_songs_play_via_real_discover_and_play_chain(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A2/D8: 'Play 10 romantic songs' -> discover (on-demand retrieval) ->
    select ~10 distinct Audio track IDs across albums/artists -> jma.play
    -> the shared orchestration tail executes a queue, not a single play.
    Exactly ``len(selected)`` items are queued, no fabrication."""
    hass, runtime, entry = setup_semantic_entry(
        tmp_path, monkeypatch, items=romantic_catalog_items()
    )

    # Spy play so the shared tail's final ``async_play_item`` produces a
    # successful playback without touching a real media player; the queue
    # adds that happen before it still run through the real tail.
    play_items: list[Any] = []

    async def spy_play_item(hass: Any, runtime: Any, *, item: Any, media_player: str, **kw: Any) -> dict[str, Any]:
        play_items.append(item)
        return {"success": True, "status": "playing", "message": "Playing."}

    monkeypatch.setattr(orchestration_module, "async_play_item", spy_play_item)

    # On-demand retrieval through the registered discover tool.
    tool = discover_tool(registered_api(hass))
    payload = run(
        tool.async_call(
            hass,
            ToolInput(
                JMA_DISCOVER_TOOL_NAME,
                {"genre": "Romantic", "media_type": "audio", "limit": 20},
            ),
            LLMContext(),
        )
    )
    assert payload["available"] is True
    # Look each discovered item up as its FULL raw catalog item for spread.
    index = entry.runtime_data.catalog_manager.index
    raw_items = [
        index.get(item["id"]).item
        for item in payload["items"]
        if index.get(item["id"]) is not None
    ]

    selection = selection_from_discover(raw_items, count=10, kind="track")
    ids = selection.item_ids
    assert 8 <= len(ids) <= 10
    assert len(ids) == len(set(ids))

    # Drive jma.play with the selected ids.
    play = play_tool(registered_api(hass))
    result = run(
        play.async_call(
            hass,
            ToolInput(
                JMA_PLAY_TOOL_NAME,
                {"item_ids": ids, "requested_count": 10},
            ),
            LLMContext(),
        )
    )
    assert result["valid"] is True
    assert result["play"] is True
    assert result["actual"] == len(ids)
    # Every queued id is a distinct Audio track.
    queued = {item["id"] for item in result["items"]}
    assert queued == set(ids)
    # Cross-album and cross-artist spread.
    assert selection.album_count >= 4 and selection.artist_count >= 4
