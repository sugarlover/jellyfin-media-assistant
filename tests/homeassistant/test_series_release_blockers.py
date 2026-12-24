"""Release-blocker regression tests B1–B5 — Fred's review of 530c090.

Each test reproduces the actual defect against the current implementation
(red first); the minimal fix turns it green. Surfaces covered:

- B1  Bootstrap seeding must not be blocked by hook-created records:
      ``has_record`` distinguishes initialized from uninitialized tracking.
- B2  Restart-cycle state persists across an HA restart and is isolated by
      user/series/player; unrelated playback never clears or leaks it.
- B3  Numbered series resume/restart selections dispatch by ``selected_id``
      (never re-search by title/year); the prompt shows distinguishing
      metadata.
- B4  Pointer updates are genuinely monotonic; zero-tick writes do not
      advance the pointer.
- B5  No ``series_complete`` / state change without positive evidence the
      episode list is complete and valid; a failed restart reset reports
      failure instead of silently succeeding.

Music album/playlist and Stage 1 tests are untouched by this file.
"""

from __future__ import annotations

from contextlib import ExitStack
from copy import deepcopy
from typing import Any
from unittest.mock import AsyncMock, patch

from tests.homeassistant.ha_stubs import install_homeassistant_stubs

install_homeassistant_stubs()

from custom_components.jellyfin_assist import advancement, media_actions
from custom_components.jellyfin_assist.const import (
    SERVICE_QUEUE_ADD,
    SERVICE_QUEUE_CLEAR,
    SERVICE_RESOLVE_MEDIA_PLAYER,
    SERVICE_SEARCH,
    SERVICE_SEARCH_SERIES,
)
from custom_components.jellyfin_assist.orchestration import (
    async_media_orchestrator,
    async_play_pending_media,
    async_restart_series,
    async_resume_series,
)
from custom_components.jellyfin_assist.series_tracking_store import (
    SERIES_TRACKING_SCHEMA_VERSION,
    SeriesTrackingStore,
)
from tests.homeassistant.test_series_resume_and_completion import (
    _PLAYER,
    _SERIES,
    _USER,
    _episodes,
    _flow_patches,
    _make_fake_action,
    _make_fake_hass,
    _make_raw_episode,
    _make_runtime,
    run,
)
from tests.homeassistant.test_series_tracking_store import MemoryBackend

_STORAGE_KEY = "jellyfin_assist.series-tracking.entry"


def _store_with(backend: MemoryBackend | None = None) -> SeriesTrackingStore:
    store = SeriesTrackingStore(backend or MemoryBackend(), storage_key=_STORAGE_KEY)
    run(store.async_load())
    return store


def _fake_play_recorder(play_calls: list[dict[str, Any]]):
    async def _fake_play(
        hass: Any,
        runtime: Any,
        *,
        item: Any,
        media_player: str,
        start_position_ticks: Any = None,
    ):
        play_calls.append({"item": dict(item), "ticks": start_position_ticks})
        return {"success": True}

    return _fake_play


# ---------------------------------------------------------------------------
# B1 — bootstrap seeding vs hook-created records
# ---------------------------------------------------------------------------


def test_b1_hook_record_does_not_block_history_seed() -> None:
    # B1: the first post-install action is an earlier-episode rewatch while
    # Jellyfin history contains later-season progress. The advancement hook
    # creates the tracking record before any seed ever runs; seeding must
    # still initialize from Jellyfin history (merge — never discard, never
    # regress newer progress).
    store = _store_with()
    runtime = _make_runtime(series_tracking_store=store)

    # Rewatch of the earlier episode: the advancement hook records it,
    # creating the store entry before any seed path runs.
    run(store.mark_complete(_USER, _SERIES, "s1e1"))

    # Jellyfin history: s1e1 played (the rewatch) AND later-season progress.
    episodes = _episodes(0, seasons=[(1, 10), (2, 6)])
    for raw in episodes:
        if raw["Id"] == "s1e1":
            raw["UserData"] = {"Played": True, "PlaybackPositionTicks": 0}
        elif raw["Id"] == "s2e5":
            raw["UserData"] = {"Played": True, "PlaybackPositionTicks": 600_000_000}

    play_calls: list[dict[str, Any]] = []
    result = _run_resume(runtime, episodes, play_calls=play_calls)

    # Seeded history preserved: pointer at the furthest known episode and
    # resume continues after it — never back to the rewatched episode.
    assert result["status"] == "playing"
    assert store.pointer(_USER, _SERIES) == "s2e5"
    assert play_calls[0]["item"]["id"] == "s2e6"


def _run_resume(
    runtime: Any,
    episodes: list[dict[str, Any]],
    *,
    play_calls: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    with ExitStack() as stack:
        for m in _flow_patches(episodes, play_calls=play_calls):
            stack.enter_context(m)
        return run(
            async_resume_series(
                _make_fake_hass(), runtime, series_id=_SERIES, media_player=_PLAYER
            )
        )


# ---------------------------------------------------------------------------
# B2 — restart-cycle persistence and player isolation
# ---------------------------------------------------------------------------


def test_b2_restart_cycle_survives_ha_restart() -> None:
    # B2: the restart-cycle marker must survive an HA restart — the durable
    # copy lives in the series tracking store keyed by (user, player).
    payload = {
        "schema_version": SERIES_TRACKING_SCHEMA_VERSION,
        "series": {},
        "restart_cycles": {
            _USER: {_PLAYER: {"episode_ids": ["s1e2"], "updated_at": 1.0}},
        },
    }
    store = _store_with(MemoryBackend(payload))
    runtime = _make_runtime(series_tracking_store=store)
    chromecast_calls: list[dict[str, Any]] = []

    async def _fake_chromecast(
        hass: Any,
        rt: Any,
        *,
        target_entity_id: str,
        item_id: str,
        start_position_ticks: Any = None,
    ) -> dict[str, Any]:
        chromecast_calls.append(
            {"item_id": item_id, "ticks": start_position_ticks}
        )
        return {"success": True}

    with ExitStack() as stack:
        stack.enter_context(
            patch(
                "custom_components.jellyfin_assist.media_actions.async_play_on_chromecast",
                new=_fake_chromecast,
            )
        )
        result = run(
            media_actions.async_play_item(
                _make_fake_hass(),
                runtime,
                item={"id": "s1e2", "name": "S01E02", "type": "Episode"},
                media_player=_PLAYER,
            )
        )
    assert result["success"] is True
    # The cycle episode starts at 0:00 even though the in-memory marker was
    # lost with the previous HA process.
    assert chromecast_calls[0]["ticks"] == 0


def test_b2_resume_on_other_player_preserves_restart_cycle() -> None:
    # B2: resume/play on another player must not clear the active restart
    # cycle; the cycle is isolated per user + player (and per queue).
    store = _store_with()
    player_x = "media_player.x"
    player_y = "media_player.y"
    runtime = _make_runtime(
        series_tracking_store=store,
        playback_targets=(player_x, player_y),
    )
    episodes = _episodes(0, seasons=[(1, 3)])
    play_calls: list[dict[str, Any]] = []

    with ExitStack() as stack:
        for m in _flow_patches(episodes, play_calls=play_calls):
            stack.enter_context(m)
        run(
            async_restart_series(
                _make_fake_hass(), runtime, series_id=_SERIES, media_player=player_x
            )
        )
    cycle = runtime.restart_cycle_episode_ids
    assert cycle == frozenset({"s1e1", "s1e2", "s1e3"})

    # Resume on player Y: the cycle belonging to player X must survive.
    with ExitStack() as stack:
        for m in _flow_patches(episodes, play_calls=play_calls):
            stack.enter_context(m)
        run(
            async_resume_series(
                _make_fake_hass(), runtime, series_id=_SERIES, media_player=player_y
            )
        )
    assert runtime.restart_cycle_episode_ids == cycle
    # The persisted cycle for (user, player X) is untouched as well.
    assert store.restart_cycle_ids(_USER, player_x) == cycle


def test_b2_unrelated_play_on_other_player_does_not_clear_cycle() -> None:
    # B2: an unrelated fresh play on another player must not clear the
    # restart cycle belonging to the original player.
    other_player = "media_player.other"
    runtime = _make_runtime(playback_targets=(_PLAYER, other_player))
    episodes = _episodes(0, seasons=[(1, 3)])
    play_calls: list[dict[str, Any]] = []

    async def _fake_action(
        hass: Any, rt: Any, service: str, data: Any, *, context: Any = None
    ) -> dict[str, Any]:
        if service == SERVICE_RESOLVE_MEDIA_PLAYER:
            return {
                "success": True,
                "media_player": data.get("media_player") or _PLAYER,
                "media_player_name": "Test",
                "query": None,
            }
        if service == SERVICE_SEARCH_SERIES:
            return {
                "status": 200,
                "content": {"Items": episodes, "TotalRecordCount": len(episodes)},
            }
        if service in (SERVICE_QUEUE_CLEAR, SERVICE_QUEUE_ADD):
            return {"status": 200, "content": {"success": True}}
        raise AssertionError(f"Unexpected service call: {service!r}")

    with ExitStack() as stack:
        stack.enter_context(patch(
            "custom_components.jellyfin_assist.orchestration._action", new=_fake_action
        ))
        stack.enter_context(
            patch(
                "custom_components.jellyfin_assist.orchestration.async_prepare_play_session",
                new=AsyncMock(return_value={"success": True}),
            )
        )
        stack.enter_context(
            patch(
                "custom_components.jellyfin_assist.orchestration.async_play_item",
                new=_fake_play_recorder(play_calls),
            )
        )
        run(
            async_restart_series(
                _make_fake_hass(), runtime, series_id=_SERIES, media_player=_PLAYER
            )
        )
    cycle = runtime.restart_cycle_episode_ids
    assert cycle == frozenset({"s1e1", "s1e2", "s1e3"})

    # Unrelated fresh play on another player: the cycle must survive.
    movie = {"id": "movie-1", "name": "Movie", "type": "Movie"}
    with ExitStack() as stack:
        stack.enter_context(patch(
            "custom_components.jellyfin_assist.orchestration._action", new=_fake_action
        ))
        stack.enter_context(
            patch(
                "custom_components.jellyfin_assist.orchestration.async_resolve_media_intent",
                new=AsyncMock(
                    return_value={
                        "success": True,
                        "status": "resolved",
                        "items": [movie],
                        "playback_plan": [movie],
                    }
                ),
            )
        )
        stack.enter_context(
            patch(
                "custom_components.jellyfin_assist.orchestration.async_prepare_play_session",
                new=AsyncMock(return_value={"success": False}),
            )
        )
        run(
            async_media_orchestrator(
                _make_fake_hass(),
                runtime,
                query="Movie",
                operation="play",
                media_player=other_player,
            )
        )
    assert runtime.restart_cycle_episode_ids == cycle


# ---------------------------------------------------------------------------
# B3 — numbered selection dispatches by selected_id
# ---------------------------------------------------------------------------


def test_b3_series_selection_dispatches_by_selected_id() -> None:
    # B3: same-title/same-year candidates through the REAL resolution path
    # (no resolver mocking): the numbered selection must dispatch directly
    # by selected_id to the series operation — never re-search by
    # title/year — and the prompt must carry distinguishing metadata.
    runtime = _make_runtime()

    async def _get_item(user_id: str, item_id: str, *args: Any, **kwargs: Any):
        return {"Id": item_id, "Name": "Show", "Type": "Series", "Year": 2001}

    runtime.client.async_get_item = AsyncMock(side_effect=_get_item)

    series_items = [
        {"id": "series-a", "name": "Show", "type": "Series", "year": 2001},
        {"id": "series-b", "name": "Show", "type": "Series", "year": 2001},
    ]

    def _series_episodes(series_id: str, prefix: str) -> list[dict[str, Any]]:
        raws = [
            _make_raw_episode(f"{prefix}1", 1, 1),
            _make_raw_episode(f"{prefix}2", 1, 2),
        ]
        for raw in raws:
            raw["SeriesId"] = series_id
        return raws

    episodes_by_series = {
        "series-a": _series_episodes("series-a", "a"),
        "series-b": _series_episodes("series-b", "b"),
    }

    async def _fake_action(
        hass: Any, rt: Any, service: str, data: Any, *, context: Any = None
    ) -> dict[str, Any]:
        if service == SERVICE_SEARCH:
            return {"items": series_items}
        if service == SERVICE_SEARCH_SERIES:
            eps = episodes_by_series.get(data.get("series_id"), [])
            return {
                "status": 200,
                "content": {"Items": eps, "TotalRecordCount": len(eps)},
            }
        if service == SERVICE_RESOLVE_MEDIA_PLAYER:
            return {
                "success": True,
                "media_player": data.get("media_player") or _PLAYER,
                "media_player_name": "Test",
                "query": None,
            }
        if service in (SERVICE_QUEUE_CLEAR, SERVICE_QUEUE_ADD):
            return {"status": 200, "content": {"success": True}}
        raise AssertionError(f"Unexpected service call: {service!r}")

    play_calls: list[dict[str, Any]] = []
    with ExitStack() as stack:
        stack.enter_context(
            patch("custom_components.jellyfin_assist.orchestration._action", new=_fake_action)
        )
        stack.enter_context(
            patch(
                "custom_components.jellyfin_assist.orchestration.async_prepare_play_session",
                new=AsyncMock(return_value={"success": True}),
            )
        )
        stack.enter_context(
            patch(
                "custom_components.jellyfin_assist.orchestration.async_play_item",
                new=_fake_play_recorder(play_calls),
            )
        )

        # Step 1: "resume Show" -> pending selection via the real resolver.
        pending_result = run(
            async_media_orchestrator(
                _make_fake_hass(),
                runtime,
                query="Show",
                operation="resume",
                media_player=_PLAYER,
                media_type="Series",
            )
        )
        assert pending_result["status"] == "pending_selection"
        # The prompt distinguishes same-named candidates with metadata.
        assert "1. Show (2001)" in pending_result["message"]
        assert "2. Show (2001)" in pending_result["message"]

        # Step 2: selection 2 dispatches by id to series-b — it must NOT
        # re-search by title/year (which would loop back to ambiguity).
        result = run(async_play_pending_media(_make_fake_hass(), runtime, selection=2))

    assert result["status"] == "playing"
    assert play_calls[0]["item"]["id"] == "b1"
    assert runtime.pending_selection is None


# ---------------------------------------------------------------------------
# B4 — genuinely monotonic pointer updates
# ---------------------------------------------------------------------------


def test_b4_missing_or_invalid_order_never_regresses_pointer() -> None:
    # B4: a pointer update with missing/invalid ordering must not regress
    # established progress.
    store = _store_with()
    run(store.set_pointer(_USER, _SERIES, "s1e1", order=(1.0, 1.0)))
    # Missing order: the established pointer stays.
    run(store.set_pointer(_USER, _SERIES, "s2e5"))
    assert store.pointer(_USER, _SERIES) == "s1e1"
    # Invalid (non-numeric) order: the established pointer stays.
    run(store.set_pointer(_USER, _SERIES, "s2e5", order="not-a-order"))
    assert store.pointer(_USER, _SERIES) == "s1e1"


def test_b4_zero_tick_write_does_not_advance_pointer() -> None:
    # B4: a zero-tick position write (playback started, no genuine progress
    # quantized yet) must not advance the series resume pointer.
    store = _store_with()
    runtime = _make_runtime(series_tracking_store=store)
    runtime.playback_sessions[_PLAYER] = {
        "item_id": "s1e2",
        "accumulated_playing_seconds": 0,
    }
    runtime.client.async_get_item = AsyncMock(
        return_value=_make_raw_episode("s1e2", 1, 2)
    )
    runtime.client.async_post_playing_items = AsyncMock()

    run(advancement._async_write_session_position(runtime, _PLAYER, True, None))

    assert runtime.client.async_post_playing_items.await_count == 1
    assert store.pointer(_USER, _SERIES) is None


def test_b4_genuine_progress_write_still_advances_pointer() -> None:
    # Control: a genuine (non-zero) position write still advances the
    # pointer — the zero-tick gate is not over-broad.
    store = _store_with()
    runtime = _make_runtime(series_tracking_store=store)
    runtime.playback_sessions[_PLAYER] = {
        "item_id": "s1e2",
        "accumulated_playing_seconds": 30.0,
    }
    runtime.client.async_get_item = AsyncMock(
        return_value=_make_raw_episode("s1e2", 1, 2)
    )
    runtime.client.async_post_playing_items = AsyncMock()

    run(advancement._async_write_session_position(runtime, _PLAYER, True, None))

    assert runtime.client.async_post_playing_items.await_count == 1
    assert store.pointer(_USER, _SERIES) == "s1e2"


# ---------------------------------------------------------------------------
# B5 — positive completeness evidence + restart reset failure
# ---------------------------------------------------------------------------


def _run_resume_with_action(
    runtime: Any,
    fake_action: Any,
    *,
    play_calls: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    with ExitStack() as stack:
        stack.enter_context(
            patch("custom_components.jellyfin_assist.orchestration._action", new=fake_action)
        )
        stack.enter_context(
            patch(
                "custom_components.jellyfin_assist.orchestration.async_prepare_play_session",
                new=AsyncMock(return_value={"success": True}),
            )
        )
        stack.enter_context(
            patch(
                "custom_components.jellyfin_assist.orchestration.async_play_item",
                new=_fake_play_recorder(play_calls or []),
            )
        )
        return run(
            async_resume_series(
                _make_fake_hass(), runtime, series_id=_SERIES, media_player=_PLAYER
            )
        )


def test_b5_missing_total_is_not_completeness_evidence() -> None:
    # B5: without a valid TotalRecordCount there is no positive evidence the
    # episode list is complete -> refuse; no queue/tracking state change.
    episodes = _episodes(0, seasons=[(1, 3)])
    services_called: list[str] = []

    async def _fake_action(
        hass: Any, rt: Any, service: str, data: Any, *, context: Any = None
    ) -> dict[str, Any]:
        services_called.append(service)
        if service == SERVICE_SEARCH_SERIES:
            return {"status": 200, "content": {"Items": episodes}}  # no total
        if service in (SERVICE_QUEUE_CLEAR, SERVICE_QUEUE_ADD):
            return {"status": 200, "content": {"success": True}}
        raise AssertionError(f"Unexpected service call: {service!r}")

    result = _run_resume_with_action(_make_runtime(), _fake_action)

    assert result["success"] is False
    assert result["status"] == "series_list_unavailable"
    assert SERVICE_QUEUE_CLEAR not in services_called
    assert SERVICE_QUEUE_ADD not in services_called


def test_b5_invalid_episode_ids_reject_list() -> None:
    # B5: an item without a usable Id, or a duplicated Id, is not a valid
    # episode list -> refuse before any queue/tracking state change.
    base = _episodes(0, seasons=[(1, 3)])

    def _run_with(mutate) -> dict[str, Any]:
        episodes = deepcopy(base)
        mutate(episodes)
        services_called: list[str] = []

        async def _fake_action(
            hass: Any, rt: Any, service: str, data: Any, *, context: Any = None
        ) -> dict[str, Any]:
            services_called.append(service)
            if service == SERVICE_SEARCH_SERIES:
                return {
                    "status": 200,
                    "content": {
                        "Items": episodes,
                        "TotalRecordCount": len(episodes),
                    },
                }
            if service in (SERVICE_QUEUE_CLEAR, SERVICE_QUEUE_ADD):
                return {"status": 200, "content": {"success": True}}
            raise AssertionError(f"Unexpected service call: {service!r}")

        result = _run_resume_with_action(_make_runtime(), _fake_action)
        assert result["success"] is False
        assert result["status"] == "series_list_unavailable"
        assert SERVICE_QUEUE_CLEAR not in services_called
        return result

    _run_with(lambda eps: eps[1].__setitem__("Id", ""))
    _run_with(lambda eps: eps[1].__setitem__("Id", eps[0]["Id"]))


def test_b5_restart_reset_failure_reports_failure() -> None:
    # B5: a failed tracking reset must not silently succeed the restart —
    # the restart reports failure and mutates no queue state.
    class _SaveFailsBackend(MemoryBackend):
        async def async_save(self, data: Any) -> None:
            raise OSError("storage unavailable")

    store = _store_with(_SaveFailsBackend())
    runtime = _make_runtime(series_tracking_store=store)
    episodes = _episodes(0, seasons=[(1, 3)])
    services_called: list[str] = []
    play_calls: list[dict[str, Any]] = []

    async def _fake_action(
        hass: Any, rt: Any, service: str, data: Any, *, context: Any = None
    ) -> dict[str, Any]:
        services_called.append(service)
        if service == SERVICE_SEARCH_SERIES:
            return {
                "status": 200,
                "content": {"Items": episodes, "TotalRecordCount": len(episodes)},
            }
        if service in (SERVICE_QUEUE_CLEAR, SERVICE_QUEUE_ADD):
            return {"status": 200, "content": {"success": True}}
        raise AssertionError(f"Unexpected service call: {service!r}")

    with ExitStack() as stack:
        stack.enter_context(
            patch("custom_components.jellyfin_assist.orchestration._action", new=_fake_action)
        )
        stack.enter_context(
            patch(
                "custom_components.jellyfin_assist.orchestration.async_prepare_play_session",
                new=AsyncMock(return_value={"success": True}),
            )
        )
        stack.enter_context(
            patch(
                "custom_components.jellyfin_assist.orchestration.async_play_item",
                new=_fake_play_recorder(play_calls),
            )
        )
        result = run(
            async_restart_series(
                _make_fake_hass(), runtime, series_id=_SERIES, media_player=_PLAYER
            )
        )

    assert result["success"] is False
    assert result["status"] == "tracking_reset_failed"
    assert SERVICE_QUEUE_CLEAR not in services_called
    assert SERVICE_QUEUE_ADD not in services_called
    assert play_calls == []