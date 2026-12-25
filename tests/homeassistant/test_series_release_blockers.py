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
    # copy lives in the series tracking store keyed by (user, series).
    payload = {
        "schema_version": SERIES_TRACKING_SCHEMA_VERSION,
        "series": {},
        "restart_cycles": {
            _USER: {_SERIES: {"episode_ids": ["s1e2"], "updated_at": 1.0}},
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
    # cycle; the cycle is per (user, series), independent of the player
    # queue.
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
    # The persisted cycle for (user, series) is untouched as well.
    assert store.restart_cycle_ids(_USER, _SERIES) == cycle


def test_b2_unrelated_play_on_other_player_does_not_clear_cycle() -> None:
    # B2: an unrelated fresh play on another player must not clear the
    # restart cycle -- it is per (user, series), independent of the
    # player queue.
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


def test_b2_acceptance_same_player_resume_forces_zero_without_new_cycle_progress() -> (
    None
):
    # Acceptance case (Fred's re-review of 0d44d77): restart a series,
    # complete episode 1, interrupt before watching episode 2, then resume.
    # Jellyfin still holds STALE pre-cycle positions (50s for episode 2,
    # 60s for episode 3). Episode 2 has NO progress recorded in the new
    # cycle, so it must start at 0:00 -- not resume from the stale saved
    # position. Red at 0d44d77: the resume path exempted the resume target
    # from the 0:00 forcing unconditionally (ticks None -> Jellyfin resumes
    # at the stale 50s position).
    store = _store_with()
    runtime = _make_runtime(series_tracking_store=store)
    episodes = _episodes(0, seasons=[(1, 4)])
    chromecast_calls: list[dict[str, Any]] = []

    with ExitStack() as stack:
        for m in _real_flow_patches(episodes, chromecast_calls=chromecast_calls):
            stack.enter_context(m)
        restart = run(
            async_restart_series(
                _make_fake_hass(), runtime, series_id=_SERIES, media_player=_PLAYER
            )
        )
    assert restart["status"] == "playing"
    assert chromecast_calls[-1] == {"item_id": "s1e1", "ticks": 0}

    # Episode 1 completed in the new cycle; episode 2 never watched.
    run(store.mark_complete(_USER, _SERIES, "s1e1"))
    run(store.set_pointer(_USER, _SERIES, "s1e1", order=(1.0, 1.0)))

    # Resume on the SAME player: real flow, real store, real consumer.
    with ExitStack() as stack:
        for m in _real_flow_patches(episodes, chromecast_calls=chromecast_calls):
            stack.enter_context(m)
        result = run(
            async_resume_series(
                _make_fake_hass(), runtime, series_id=_SERIES, media_player=_PLAYER
            )
        )
    assert result["status"] == "playing"
    # Episode 2 is the resume target with no new-cycle progress -> 0:00.
    assert chromecast_calls[-1] == {"item_id": "s1e2", "ticks": 0}


def test_b2_acceptance_different_player_resume_forces_zero() -> None:
    # Acceptance case (Fred): same scenario, resume on a DIFFERENT player.
    # Cycle state is per (user, series), independent of the player queue:
    # episodes 2 and 3 have no new-cycle progress, so they must start at
    # 0:00 -- not the stale 50s/60s marks. Red at 0d44d77: the cycle was
    # keyed (user, player), so the other player saw no cycle at all and
    # Jellyfin resumed from the stale positions.
    store = _store_with()
    player_x = "media_player.x"
    player_y = "media_player.y"
    runtime = _make_runtime(
        series_tracking_store=store, playback_targets=(player_x, player_y)
    )
    episodes = _episodes(0, seasons=[(1, 4)])
    chromecast_calls: list[dict[str, Any]] = []

    with ExitStack() as stack:
        for m in _real_flow_patches(episodes, chromecast_calls=chromecast_calls):
            stack.enter_context(m)
        restart = run(
            async_restart_series(
                _make_fake_hass(), runtime, series_id=_SERIES, media_player=player_x
            )
        )
    assert restart["status"] == "playing"

    run(store.mark_complete(_USER, _SERIES, "s1e1"))
    run(store.set_pointer(_USER, _SERIES, "s1e1", order=(1.0, 1.0)))

    # Resume on player Y.
    with ExitStack() as stack:
        for m in _real_flow_patches(episodes, chromecast_calls=chromecast_calls):
            stack.enter_context(m)
        result = run(
            async_resume_series(
                _make_fake_hass(), runtime, series_id=_SERIES, media_player=player_y
            )
        )
    assert result["status"] == "playing"
    assert chromecast_calls[-1] == {"item_id": "s1e2", "ticks": 0}

    # Queue advancement to episode 3 (played without an explicit ticks
    # argument): still no new-cycle progress -> 0:00, not the stale 60s.
    with ExitStack() as stack:
        for m in _real_flow_patches(episodes, chromecast_calls=chromecast_calls):
            stack.enter_context(m)
        run(
            media_actions.async_play_item(
                _make_fake_hass(),
                runtime,
                item={"id": "s1e3", "name": "S01E03", "type": "Episode"},
                media_player=player_y,
            )
        )
    assert chromecast_calls[-1] == {"item_id": "s1e3", "ticks": 0}


def test_b2_acceptance_ha_restart_resume_forces_zero() -> None:
    # Acceptance case (Fred): an HA restart between the interruption and the
    # resume must not invalidate the distinction. The persisted cycle (per
    # (user, series)) survives; episode 2 has no new-cycle progress, so it
    # must still start at 0:00. Red at 0d44d77: the persisted cycle was keyed
    # (user, player) and the resume exempted the target, so the stale saved
    # position applied.
    store = _store_with()
    runtime = _make_runtime(series_tracking_store=store)
    episodes = _episodes(0, seasons=[(1, 4)])
    chromecast_calls: list[dict[str, Any]] = []

    with ExitStack() as stack:
        for m in _real_flow_patches(episodes, chromecast_calls=chromecast_calls):
            stack.enter_context(m)
        restart = run(
            async_restart_series(
                _make_fake_hass(), runtime, series_id=_SERIES, media_player=_PLAYER
            )
        )
    assert restart["status"] == "playing"

    run(store.mark_complete(_USER, _SERIES, "s1e1"))
    run(store.set_pointer(_USER, _SERIES, "s1e1", order=(1.0, 1.0)))

    # HA restart: a fresh runtime loses the in-memory marker; the store is
    # the only durable source.
    runtime2 = _make_runtime(series_tracking_store=store)
    with ExitStack() as stack:
        for m in _real_flow_patches(episodes, chromecast_calls=chromecast_calls):
            stack.enter_context(m)
        result = run(
            async_resume_series(
                _make_fake_hass(), runtime2, series_id=_SERIES, media_player=_PLAYER
            )
        )
    assert result["status"] == "playing"
    assert chromecast_calls[-1] == {"item_id": "s1e2", "ticks": 0}


def test_b2_acceptance_fresh_play_never_invalidates_cycle() -> None:
    # Acceptance case (Fred): playing unrelated media must not invalidate the
    # cycle distinction. Restart, complete episode 1, fresh-play a movie on
    # the SAME player (which at 0d44d77 cleared the cycle it owned), then
    # resume: episode 2 must still start at 0:00. The cycle is per
    # (user, series), independent of the player queue.
    store = _store_with()
    runtime = _make_runtime(series_tracking_store=store)
    episodes = _episodes(0, seasons=[(1, 4)])
    chromecast_calls: list[dict[str, Any]] = []

    with ExitStack() as stack:
        for m in _real_flow_patches(episodes, chromecast_calls=chromecast_calls):
            stack.enter_context(m)
        restart = run(
            async_restart_series(
                _make_fake_hass(), runtime, series_id=_SERIES, media_player=_PLAYER
            )
        )
    assert restart["status"] == "playing"

    run(store.mark_complete(_USER, _SERIES, "s1e1"))
    run(store.set_pointer(_USER, _SERIES, "s1e1", order=(1.0, 1.0)))

    # Unrelated fresh play on the SAME player: a movie.
    movie = {"id": "movie-1", "name": "Movie", "type": "Movie"}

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
        raise AssertionError(f"Unexpected service call: {service!r}")

    with ExitStack() as stack:
        stack.enter_context(
            patch(
                "custom_components.jellyfin_assist.orchestration._action",
                new=_fake_action,
            )
        )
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
                media_player=_PLAYER,
            )
        )

    # The cycle distinction survives the unrelated play.
    assert store.restart_cycle_ids(_USER, _SERIES) == frozenset(
        {"s1e1", "s1e2", "s1e3", "s1e4"}
    )

    # Resume: episode 2 still has no new-cycle progress -> 0:00.
    with ExitStack() as stack:
        for m in _real_flow_patches(episodes, chromecast_calls=chromecast_calls):
            stack.enter_context(m)
        result = run(
            async_resume_series(
                _make_fake_hass(), runtime, series_id=_SERIES, media_player=_PLAYER
            )
        )
    assert result["status"] == "playing"
    assert chromecast_calls[-1] == {"item_id": "s1e2", "ticks": 0}


def test_b2_partial_progress_on_other_player_resumes_from_new_cycle_position() -> (
    None
):
    # Preservation (Fred): genuine new-cycle progress must survive a player
    # change. Episode 2 was partially watched in the new cycle (the pointer
    # sits on it -- advanced only by a real position write, BR4), so resuming
    # on a DIFFERENT player must keep its saved (new-cycle) position: the
    # evidence-based exemption is per (user, series), not per player.
    store = _store_with()
    player_x = "media_player.x"
    player_y = "media_player.y"
    runtime = _make_runtime(
        series_tracking_store=store, playback_targets=(player_x, player_y)
    )
    episodes = _episodes(0, seasons=[(1, 4)])
    chromecast_calls: list[dict[str, Any]] = []

    with ExitStack() as stack:
        for m in _real_flow_patches(episodes, chromecast_calls=chromecast_calls):
            stack.enter_context(m)
        restart = run(
            async_restart_series(
                _make_fake_hass(), runtime, series_id=_SERIES, media_player=player_x
            )
        )
    assert restart["status"] == "playing"

    run(store.mark_complete(_USER, _SERIES, "s1e1"))
    run(store.set_pointer(_USER, _SERIES, "s1e2", order=(1.0, 2.0)))

    # Resume on player Y: episode 2 has genuine new-cycle progress (pointer)
    # -> it resumes from its saved position (ticks None), not 0:00.
    with ExitStack() as stack:
        for m in _real_flow_patches(episodes, chromecast_calls=chromecast_calls):
            stack.enter_context(m)
        result = run(
            async_resume_series(
                _make_fake_hass(), runtime, series_id=_SERIES, media_player=player_y
            )
        )
    assert result["status"] == "playing"
    assert chromecast_calls[-1] == {"item_id": "s1e2", "ticks": None}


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


# ---------------------------------------------------------------------------
# Fred's follow-up review of b29de0b: B2 cycle preservation (primary) and
# B1/B4/B5 hardening. Same surfaces, red-first regressions.
# ---------------------------------------------------------------------------


def _real_flow_patches(
    episodes: list[dict[str, Any]],
    *,
    chromecast_calls: list[dict[str, Any]],
    services_called: list[str] | None = None,
) -> list[Any]:
    """Patch set for the REAL resume/restart flow (B2 must not mock away
    the cycle consumer): fake HA action + prepare, the real
    ``orchestration.async_play_item`` -> real ``media_actions.async_play_item``
    with ``async_play_on_chromecast`` recorded."""

    async def _fake_chromecast(
        hass: Any,
        rt: Any,
        *,
        target_entity_id: str,
        item_id: str,
        start_position_ticks: Any = None,
    ) -> dict[str, Any]:
        chromecast_calls.append({"item_id": item_id, "ticks": start_position_ticks})
        return {"success": True}

    return [
        patch(
            "custom_components.jellyfin_assist.orchestration._action",
            new=_make_fake_action(episodes, services_called=services_called),
        ),
        patch(
            "custom_components.jellyfin_assist.orchestration.async_prepare_play_session",
            new=AsyncMock(return_value={"success": True}),
        ),
        patch(
            "custom_components.jellyfin_assist.media_actions.async_play_on_chromecast",
            new=_fake_chromecast,
        ),
    ]


def test_b1_delayed_seed_after_restart_never_reimports_history() -> None:
    # B1 (hardening): the caller's has_record gate runs BEFORE the seed
    # write; a restart landing in between must not be undone. The
    # check-and-seed is atomic under the store's mutation lock: an
    # initialized record is never re-seeded from prior Jellyfin history.
    store = _store_with()
    # The delayed seed's gate runs first: no record exists yet.
    assert store.has_record(_USER, _SERIES) is False
    # An explicit restart lands before the delayed seed writes.
    run(store.reset_series(_USER, _SERIES))
    # The delayed seed now writes the OLD Jellyfin history.
    run(
        store.seed_record(
            _USER,
            _SERIES,
            completed_episode_ids=["s1e1", "s1e2"],
            pointer_episode_id="s1e2",
            pointer_order=(1.0, 2.0),
        )
    )
    # No reimport: the initialized-but-empty restart record stands.
    assert store.has_record(_USER, _SERIES) is True
    assert store.completed_ids(_USER, _SERIES) == frozenset()
    assert store.pointer(_USER, _SERIES) is None
    # Control: an UNinitialized (hook-created) record still seeds -- the
    # initialized skip never breaks fresh seeding (existing B1 test covers
    # the merge; here only the skip boundary is asserted).
    store2 = _store_with()
    run(store2.mark_complete(_USER, _SERIES, "s1e9"))
    assert store2.has_record(_USER, _SERIES) is False
    run(
        store2.seed_record(
            _USER,
            _SERIES,
            completed_episode_ids=["s1e1"],
            pointer_episode_id="s1e1",
            pointer_order=(1.0, 1.0),
        )
    )
    assert store2.completed_ids(_USER, _SERIES) == frozenset({"s1e1", "s1e9"})


def test_b2_same_player_resume_preserves_cycle_and_partial_position() -> None:
    # B2 (Fred, items a+b): same-player interruption -> resume keeps the
    # cycle intact and the resumed episode keeps its actual partial
    # position: 0:00 forcing is evidence-based at play time, and the
    # pointer on the resumed episode IS the new-cycle progress evidence.
    # The not-yet-viewed cycle episodes keep the forcing; the cycle itself
    # survives the resume.
    store = _store_with()
    runtime = _make_runtime(series_tracking_store=store)
    episodes = _episodes(0, seasons=[(1, 4)])
    hass = _make_fake_hass()
    services_called: list[str] = []
    chromecast_calls: list[dict[str, Any]] = []
    # Real restart: the cycle spans the whole series, e1 starts at 0:00.
    with ExitStack() as stack:
        for m in _real_flow_patches(
            episodes, chromecast_calls=chromecast_calls, services_called=services_called
        ):
            stack.enter_context(m)
        restart = run(
            async_restart_series(
                hass, runtime, series_id=_SERIES, media_player=_PLAYER
            )
        )
    assert restart["status"] == "playing"
    assert runtime.restart_cycle_episode_ids == frozenset(
        {"s1e1", "s1e2", "s1e3", "s1e4"}
    )
    assert store.restart_cycle_ids(_USER, _SERIES) == frozenset(
        {"s1e1", "s1e2", "s1e3", "s1e4"}
    )
    assert chromecast_calls[-1] == {"item_id": "s1e1", "ticks": 0}
    # Mid-cycle: e1/e2 watched to completion, e3 partially watched.
    run(store.mark_complete(_USER, _SERIES, "s1e1"))
    run(store.mark_complete(_USER, _SERIES, "s1e2"))
    run(store.set_pointer(_USER, _SERIES, "s1e3", order=(1.0, 3.0)))
    # Resume on the SAME player -- real flow, real store, real consumer.
    with ExitStack() as stack:
        for m in _real_flow_patches(
            episodes, chromecast_calls=chromecast_calls, services_called=services_called
        ):
            stack.enter_context(m)
        result = run(
            async_resume_series(
                hass, runtime, series_id=_SERIES, media_player=_PLAYER
            )
        )
    assert result["status"] == "playing"
    # (a) the cycle survives the resume intact -- forcing is evidence-based
    # at play time, so the cycle no longer needs per-episode mutation.
    assert runtime.restart_cycle_episode_ids == frozenset(
        {"s1e1", "s1e2", "s1e3", "s1e4"}
    )
    assert store.restart_cycle_ids(_USER, _SERIES) == frozenset(
        {"s1e1", "s1e2", "s1e3", "s1e4"}
    )
    # (a) the resumed episode continues from its actual partial position
    # (no forced 0:00).
    assert chromecast_calls[-1] == {"item_id": "s1e3", "ticks": None}
    # (b) the next not-yet-viewed cycle episode still starts at 0:00.
    with ExitStack() as stack:
        for m in _real_flow_patches(
            episodes, chromecast_calls=chromecast_calls, services_called=services_called
        ):
            stack.enter_context(m)
        run(
            media_actions.async_play_item(
                hass,
                runtime,
                item={"id": "s1e4", "name": "S1 E4"},
                media_player=_PLAYER,
            )
        )
    assert chromecast_calls[-1] == {"item_id": "s1e4", "ticks": 0}


def test_b2_ha_restart_mid_cycle_resume_preserves_cycle_and_partial_position() -> None:
    # B2 (Fred, item d): an HA restart mid-cycle preserves the cycle AND
    # the partial position. The persisted (user, series) cycle survives
    # the process restart; resume keeps the resumed episode's actual
    # partial position (the pointer is the new-cycle progress evidence)
    # and the 0:00 forcing for the rest of the cycle.
    store = _store_with()
    runtime = _make_runtime(series_tracking_store=store)
    episodes = _episodes(0, seasons=[(1, 4)])
    hass = _make_fake_hass()
    services_called: list[str] = []
    chromecast_calls: list[dict[str, Any]] = []
    with ExitStack() as stack:
        for m in _real_flow_patches(
            episodes, chromecast_calls=chromecast_calls, services_called=services_called
        ):
            stack.enter_context(m)
        restart = run(
            async_restart_series(
                hass, runtime, series_id=_SERIES, media_player=_PLAYER
            )
        )
    assert restart["status"] == "playing"
    # Mid-cycle progress: e1/e2 complete, e3 partially watched.
    run(store.mark_complete(_USER, _SERIES, "s1e1"))
    run(store.mark_complete(_USER, _SERIES, "s1e2"))
    run(store.set_pointer(_USER, _SERIES, "s1e3", order=(1.0, 3.0)))
    # HA restart: a FRESH runtime (in-memory marker + owner lost; the
    # persisted cycle is the source of truth), same store.
    runtime2 = _make_runtime(series_tracking_store=store)
    with ExitStack() as stack:
        for m in _real_flow_patches(
            episodes, chromecast_calls=chromecast_calls, services_called=services_called
        ):
            stack.enter_context(m)
        result = run(
            async_resume_series(
                hass, runtime2, series_id=_SERIES, media_player=_PLAYER
            )
        )
    assert result["status"] == "playing"
    # (d) the interrupted episode resumes from its actual partial position.
    assert chromecast_calls[-1] == {"item_id": "s1e3", "ticks": None}
    # (d) the cycle survives the resume intact.
    assert store.restart_cycle_ids(_USER, _SERIES) == frozenset(
        {"s1e1", "s1e2", "s1e3", "s1e4"}
    )
    # (d) the next cycle episode still starts at 0:00.
    with ExitStack() as stack:
        for m in _real_flow_patches(
            episodes, chromecast_calls=chromecast_calls, services_called=services_called
        ):
            stack.enter_context(m)
        run(
            media_actions.async_play_item(
                hass,
                runtime2,
                item={"id": "s1e4", "name": "S1 E4"},
                media_player=_PLAYER,
            )
        )
    assert chromecast_calls[-1] == {"item_id": "s1e4", "ticks": 0}


def test_b4_non_finite_order_never_overwrites_established_pointer() -> None:
    # B4 (hardening): ordering evidence must be finite and comparable.
    # inf compares "forward" against every established order and nan
    # comparisons are undefined -- neither may move the pointer.
    store = _store_with()
    run(store.set_pointer(_USER, _SERIES, "s1e1", order=(1.0, 1.0)))
    run(store.set_pointer(_USER, _SERIES, "s2e5", order=(float("inf"), 5.0)))
    assert store.pointer(_USER, _SERIES) == "s1e1"
    run(store.set_pointer(_USER, _SERIES, "s2e5", order=(float("nan"), 5.0)))
    assert store.pointer(_USER, _SERIES) == "s1e1"
    # Control: valid finite forward order still advances the pointer.
    run(store.set_pointer(_USER, _SERIES, "s2e5", order=(2.0, 5.0)))
    assert store.pointer(_USER, _SERIES) == "s2e5"


def test_b5_malformed_episode_metadata_controlled_failure() -> None:
    # B5 (hardening): malformed episode metadata must return a controlled
    # failure WITHOUT changing existing tracking or the queue -- no reset
    # before a fully validated plan. Red at b29de0b: restart reset the
    # tracking first, then the non-numeric episode number crashed plan
    # construction (uncontrolled); a missing name queued an unplayable
    # item.
    episodes = _episodes(0, seasons=[(1, 3)])

    def _crash(raw: dict[str, Any]) -> None:
        raw["IndexNumber"] = "not-a-number"

    def _noname(raw: dict[str, Any]) -> None:
        raw.pop("Name")

    for label, mutate in (("crash", _crash), ("noname", _noname)):
        # --- restart: established progress must survive the refusal.
        store = _store_with()
        run(store.mark_complete(_USER, _SERIES, "s1e1"))
        runtime = _make_runtime(series_tracking_store=store)
        bad = deepcopy(episodes)
        mutate(bad[1])
        services_called: list[str] = []
        play_calls: list[dict[str, Any]] = []
        with ExitStack() as stack:
            stack.enter_context(
                patch(
                    "custom_components.jellyfin_assist.orchestration._action",
                    new=_make_fake_action(bad, services_called=services_called),
                )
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
            try:
                result = run(
                    async_restart_series(
                        _make_fake_hass(),
                        runtime,
                        series_id=_SERIES,
                        media_player=_PLAYER,
                    )
                )
            except Exception as err:
                raise AssertionError(
                    f"restart raised {err!r} instead of a controlled failure"
                ) from err
        assert result["success"] is False, label
        assert result["status"] == "series_list_unavailable", label
        assert SERVICE_QUEUE_CLEAR not in services_called
        assert SERVICE_QUEUE_ADD not in services_called
        assert play_calls == []
        # The refusal never reset tracking: established progress stands.
        assert store.completed_ids(_USER, _SERIES) == frozenset({"s1e1"})
        assert store.pointer(_USER, _SERIES) is None
        # --- resume: same controlled refusal, tracking + queue untouched.
        store2 = _store_with()
        runtime2 = _make_runtime(series_tracking_store=store2)
        bad2 = deepcopy(episodes)
        mutate(bad2[1])
        services_called2: list[str] = []
        play_calls2: list[dict[str, Any]] = []
        with ExitStack() as stack:
            stack.enter_context(
                patch(
                    "custom_components.jellyfin_assist.orchestration._action",
                    new=_make_fake_action(bad2, services_called=services_called2),
                )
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
                    new=_fake_play_recorder(play_calls2),
                )
            )
            try:
                result2 = run(
                    async_resume_series(
                        _make_fake_hass(),
                        runtime2,
                        series_id=_SERIES,
                        media_player=_PLAYER,
                    )
                )
            except Exception as err:
                raise AssertionError(
                    f"resume raised {err!r} instead of a controlled failure"
                ) from err
        assert result2["success"] is False, label
        assert result2["status"] == "series_list_unavailable", label
        assert SERVICE_QUEUE_CLEAR not in services_called2
        assert SERVICE_QUEUE_ADD not in services_called2
        assert play_calls2 == []
        assert store2.completed_ids(_USER, _SERIES) == frozenset()
        assert store2.pointer(_USER, _SERIES) is None