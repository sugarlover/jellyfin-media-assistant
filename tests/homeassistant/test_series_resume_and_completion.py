"""Stage 3 regression tests: series completion + resume tracking (AC1–AC10, T1–T11).

Design: /workspace/server-expert/designs/2026-12-23-jma-tv-movie-tracking.md §5.

Covers:
- AC1/T1  pointer after rewatch (max-advance, resume = first uncompleted after P)
- AC2     beyond-window resume (never series_complete unless list exhausted)
- AC3/T3  Stage 1 independence (play path untouched by series tracking)
- AC4/T4  repeat preserved (no reset on play/resume; no resume-filter rebuild)
- AC5     HA restart persistence (real store round-trip; resume correct after)
- AC6/T7  retrieval failure (series_lookup_failed / series_list_unavailable,
          never series_complete, no queue mutation)
- AC7/T2/T8 restart record BR1 (initialized-empty record, 0:00 cycle,
          no destructive Jellyfin position calls asserted)
- AC8/T9  BR2 operation preserved through numbered selection
- AC9/T10 BR3 one-time bootstrap seed + restart record blocks re-seed
- AC10/T11 BR4 pointer invariant (queueing/selecting never advance pointer)

Music album/playlist tests are untouched; this file only exercises the
series surfaces.
"""

from __future__ import annotations

import asyncio
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

from tests.homeassistant.ha_stubs import FakeHass, install_homeassistant_stubs

install_homeassistant_stubs()

from custom_components.jellyfin_assist import advancement, voice
from custom_components.jellyfin_assist.const import (
    SERVICE_QUEUE_ADD,
    SERVICE_QUEUE_CLEAR,
    SERVICE_RESOLVE_MEDIA_PLAYER,
    SERVICE_SEARCH_SERIES,
)
from custom_components.jellyfin_assist.orchestration import (
    _series_resume_target,
    async_media_orchestrator,
    async_play_pending_media,
    async_restart_series,
    async_resume_series,
)
from custom_components.jellyfin_assist.runtime import JellyfinAssistRuntime
from custom_components.jellyfin_assist.series_tracking_store import SeriesTrackingStore

_PLAYER = "media_player.test"
_USER = "user-1"
_SERIES = "series-1"


def run(coro: Any) -> Any:
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------


def _make_runtime(**overrides: Any) -> JellyfinAssistRuntime:
    base: dict[str, Any] = {
        "client": AsyncMock(),
        "catalog_manager": AsyncMock(),
        "connection_info": None,
        "user_id": _USER,
        "playback_targets": (_PLAYER,),
        "queue_client": AsyncMock(),
        "playback_sessions": {},
        "playback_write_locks": {},
        "pending_selection": None,
        "album_tracking_store": None,
        "playlist_tracking_store": None,
        "series_tracking_store": None,
        "queued_playlist_id": None,
        "restart_cycle_episode_ids": frozenset(),
        "queue_advancement_targets": (),
        "last_queue_advancement": None,
    }
    base.update(overrides)
    return JellyfinAssistRuntime(**base)


def _make_fake_hass() -> FakeHass:
    return FakeHass(Path("/tmp/test_root"))


class _FakeSeriesStore:
    """In-memory series store mirroring the real max-advance pointer rules."""

    def __init__(
        self,
        *,
        completed: set[str] | None = None,
        pointer: str | None = None,
        pointer_order: tuple[float, ...] | None = None,
        has_record: bool = True,
        cycles: dict[tuple[str, str], set[str]] | None = None,
    ) -> None:
        self._completed: dict[str, Any] = {}
        if completed is not None:
            self._completed[_SERIES] = set(completed)
        self._pointer: dict[str, str] = {}
        if pointer is not None:
            self._pointer[_SERIES] = pointer
        self._pointer_order: dict[str, tuple[float, ...]] = {}
        if pointer_order is not None:
            self._pointer_order[_SERIES] = tuple(pointer_order)
        self._cycles: dict[tuple[str, str], set[str]] = {
            (user, series): set(ids)
            for (user, series), ids in (cycles or {}).items()
        }
        self._has_record = has_record
        self.reset_called_with: list[tuple[str, str]] = []
        self.marked: list[tuple[str, str, str]] = []
        self.pointers_set: list[tuple[str, str, str, tuple[float, ...] | None]] = []
        self.seeded: list[dict[str, Any]] = []

    def completed_ids(self, user_id: str, series_id: str) -> frozenset[str]:
        return frozenset(self._completed.get(series_id, set()))

    def pointer(self, user_id: str, series_id: str) -> str | None:
        return self._pointer.get(series_id)

    def has_record(self, user_id: str, series_id: str) -> bool:
        return self._has_record

    async def mark_complete(self, user_id: str, series_id: str, episode_id: str) -> None:
        self._completed.setdefault(series_id, set()).add(episode_id)
        self.marked.append((user_id, series_id, episode_id))

    async def set_pointer(
        self, user_id: str, series_id: str, episode_id: str, *, order: tuple[float, ...] | None = None
    ) -> None:
        prev = self._pointer_order.get(series_id)
        if order is None:
            pass  # unconditional replacement (real-store degrade rule)
        elif prev is not None and order <= prev:
            return  # max-advance: stale order never moves the pointer back
        self._pointer[series_id] = episode_id
        if order is not None:
            self._pointer_order[series_id] = tuple(order)
        self.pointers_set.append((user_id, series_id, episode_id, order))

    async def reset_series(self, user_id: str, series_id: str) -> None:
        self._completed[series_id] = set()
        self._pointer.pop(series_id, None)
        self._pointer_order.pop(series_id, None)
        self._has_record = True
        self.reset_called_with.append((user_id, series_id))

    async def seed_record(
        self,
        user_id: str,
        series_id: str,
        *,
        completed_episode_ids: list[str],
        pointer_episode_id: str | None = None,
        pointer_order: tuple[float, ...] | None = None,
    ) -> None:
        self._completed[series_id] = list(completed_episode_ids)
        if pointer_episode_id:
            self._pointer[series_id] = pointer_episode_id
            if pointer_order is not None:
                self._pointer_order[series_id] = tuple(pointer_order)
        self._has_record = True
        self.seeded.append(
            {
                "user_id": user_id,
                "series_id": series_id,
                "completed": list(completed_episode_ids),
                "pointer": pointer_episode_id,
                "order": pointer_order,
            }
        )

    def restart_cycle_ids(self, user_id: str, series_id: str) -> frozenset[str]:
        return frozenset(self._cycles.get((user_id, series_id), set()))

    async def set_restart_cycle(
        self, user_id: str, series_id: str, episode_ids: Any
    ) -> None:
        ids = {_text(raw) for raw in episode_ids or () if _text(raw)}
        if ids:
            self._cycles[(user_id, series_id)] = ids
        else:
            self._cycles.pop((user_id, series_id), None)

    def find_restart_cycle_series(self, user_id: str, episode_id: str) -> str | None:
        for (user, series), ids in self._cycles.items():
            if user == user_id and episode_id in ids:
                return series
        return None

    async def clear_restart_cycle(self, user_id: str, series_id: str) -> None:
        self._cycles.pop((user_id, series_id), None)


def _text(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def _make_raw_episode(
    item_id: str,
    season: int,
    episode: int,
    *,
    played: bool = False,
    ticks: int = 0,
    name: str | None = None,
) -> dict[str, Any]:
    return {
        "Id": item_id,
        "Name": name or f"S{season:02d}E{episode:02d}",
        "Type": "Episode",
        "SeriesId": _SERIES,
        "SeriesName": "Test Show",
        "ParentIndexNumber": season,
        "IndexNumber": episode,
        "UserData": {"Played": played, "PlaybackPositionTicks": ticks},
    }


def _episodes(count: int, *, seasons: list[tuple[int, int]] | None = None) -> list[dict[str, Any]]:
    """Build a chronological episode list; seasons=[(season, episodes), ...]."""
    if seasons is None:
        seasons = [(1, count)]
    items: list[dict[str, Any]] = []
    for season, n in seasons:
        for ep in range(1, n + 1):
            items.append(_make_raw_episode(f"s{season}e{ep}", season, ep))
    return items


def _make_fake_action(
    episodes: list[dict[str, Any]],
    *,
    total: int | None = None,
    fail: str | None = None,
    services_called: list[str] | None = None,
):
    async def _fake_action(
        hass: Any, runtime: Any, service: str, data: Any, *, context: Any = None
    ) -> dict[str, Any]:
        if services_called is not None:
            services_called.append(service)
        if service == SERVICE_SEARCH_SERIES:
            if fail == "raise":
                raise OSError("jellyfin unreachable")
            if fail == "non200":
                return {"status": 500, "content": {}}
            if fail == "mismatch":
                return {
                    "status": 200,
                    "content": {
                        "Items": episodes,
                        "TotalRecordCount": total if total is not None else len(episodes) + 1,
                    },
                }
            return {
                "status": 200,
                "content": {
                    "Items": episodes,
                    "TotalRecordCount": total if total is not None else len(episodes),
                },
            }
        if service in (SERVICE_QUEUE_CLEAR, SERVICE_QUEUE_ADD):
            return {"status": 200, "content": {"success": True}}
        if service == SERVICE_RESOLVE_MEDIA_PLAYER:
            return {
                "success": True,
                "media_player": _PLAYER,
                "media_player_name": "Test",
                "query": data.get("query"),
                "media_type": data.get("media_type") or "Series",
            }
        raise AssertionError(f"Unexpected service call: {service!r}")

    return _fake_action


def _flow_patches(
    episodes: list[dict[str, Any]],
    *,
    fail: str | None = None,
    total: int | None = None,
    services_called: list[str] | None = None,
    play_calls: list[dict[str, Any]] | None = None,
) -> list[Any]:
    async def _fake_play(hass: Any, runtime: Any, *, item: Any, media_player: str, start_position_ticks: Any = None):
        if play_calls is not None:
            play_calls.append({"item": dict(item), "ticks": start_position_ticks})
        return {"success": True}

    return [
        patch(
            "custom_components.jellyfin_assist.orchestration._action",
            new=_make_fake_action(
                episodes, fail=fail, total=total, services_called=services_called
            ),
        ),
        patch(
            "custom_components.jellyfin_assist.orchestration.async_prepare_play_session",
            new=AsyncMock(return_value={"success": True}),
        ),
        patch(
            "custom_components.jellyfin_assist.orchestration.async_play_item",
            new=_fake_play,
        ),
    ]


def _run_resume(
    runtime: JellyfinAssistRuntime,
    episodes: list[dict[str, Any]],
    *,
    fail: str | None = None,
    total: int | None = None,
    services_called: list[str] | None = None,
    play_calls: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    with ExitStack() as stack:
        for m in _flow_patches(
            episodes,
            fail=fail,
            total=total,
            services_called=services_called,
            play_calls=play_calls,
        ):
            stack.enter_context(m)
        return run(
            async_resume_series(
                _make_fake_hass(), runtime, series_id=_SERIES, media_player=_PLAYER
            )
        )


def _run_restart(
    runtime: JellyfinAssistRuntime,
    episodes: list[dict[str, Any]],
    *,
    fail: str | None = None,
    services_called: list[str] | None = None,
    play_calls: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    with ExitStack() as stack:
        for m in _flow_patches(
            episodes, fail=fail, services_called=services_called, play_calls=play_calls
        ):
            stack.enter_context(m)
        return run(
            async_restart_series(
                _make_fake_hass(), runtime, series_id=_SERIES, media_player=_PLAYER
            )
        )


# ---------------------------------------------------------------------------
# T1 / AC1 — pointer after rewatch (pure selector + max-advance hook)
# ---------------------------------------------------------------------------


def test_resume_target_first_uncompleted_after_pointer() -> None:
    plan = [{"id": f"e{i}"} for i in range(1, 6)]
    assert _series_resume_target(plan, frozenset({"e1"}), "e1") == (1, "target")


def test_resume_target_pointer_completed_scans_forward() -> None:
    plan = [{"id": f"e{i}"} for i in range(1, 6)]
    assert _series_resume_target(plan, frozenset({"e1", "e2", "e3"}), "e3") == (3, "target")


def test_resume_target_all_completed() -> None:
    plan = [{"id": "e1"}, {"id": "e2"}]
    assert _series_resume_target(plan, frozenset({"e1", "e2"}), "e2") == (None, "series_complete")


def test_resume_target_progress_at_end_when_pointer_past_remaining() -> None:
    plan = [{"id": f"e{i}"} for i in range(1, 6)]
    # Pointer e5 completed; e2 uncompleted but behind the pointer.
    assert _series_resume_target(plan, frozenset({"e1", "e3", "e4", "e5"}), "e5") == (
        None,
        "series_progress_at_end",
    )


def test_resume_target_removed_pointer_falls_back_to_first_uncompleted() -> None:
    plan = [{"id": f"e{i}"} for i in range(1, 4)]
    assert _series_resume_target(plan, frozenset({"e1"}), "e-gone") == (1, "target")


def test_ac1_rewatch_does_not_move_pointer_back_and_resumes_next() -> None:
    # Stronger AC1 case: S1E1..S1E10 + S2E1..S2E5 complete, P=S2E5.
    # Rewatch S1E1 -> pointer stays S2E5; resume = S2E6.
    episodes = _episodes(0, seasons=[(1, 10), (2, 6)])
    completed = {f"s1e{i}" for i in range(1, 11)} | {f"s2e{i}" for i in range(1, 6)}
    store = _FakeSeriesStore(completed=completed, pointer="s2e5", pointer_order=(2.0, 5.0))
    runtime = _make_runtime(series_tracking_store=store)

    # Rewatch S1E1 through the advancement hook path.
    runtime.client.async_get_item = AsyncMock(
        return_value=_make_raw_episode("s1e1", 1, 1)
    )
    run(advancement._async_advance_series_pointer(runtime, "s1e1"))
    assert store.pointer(_USER, _SERIES) == "s2e5"

    play_calls: list[dict[str, Any]] = []
    result = _run_resume(runtime, episodes, play_calls=play_calls)
    assert result["status"] == "playing"
    assert play_calls[0]["item"]["id"] == "s2e6"
    assert result["remaining_episodes"] == 1


def test_t1_position_write_advances_pointer() -> None:
    store = _FakeSeriesStore(completed=set(), pointer=None, has_record=False)
    runtime = _make_runtime(series_tracking_store=store)
    runtime.client.async_get_item = AsyncMock(
        return_value=_make_raw_episode("s1e5", 1, 5)
    )
    run(advancement._async_advance_series_pointer(runtime, "s1e5"))
    assert store.pointer(_USER, _SERIES) == "s1e5"
    # Stale position write never moves the pointer back.
    runtime.client.async_get_item = AsyncMock(
        return_value=_make_raw_episode("s1e2", 1, 2)
    )
    run(advancement._async_advance_series_pointer(runtime, "s1e2"))
    assert store.pointer(_USER, _SERIES) == "s1e5"


# ---------------------------------------------------------------------------
# AC2 — beyond the window
# ---------------------------------------------------------------------------


def test_ac2_beyond_window_resume_returns_next_season_not_complete() -> None:
    episodes = _episodes(0, seasons=[(1, 15), (2, 3)])
    completed = {f"s1e{i}" for i in range(1, 16)}
    store = _FakeSeriesStore(completed=completed, pointer="s1e15", pointer_order=(1.0, 15.0))
    runtime = _make_runtime(series_tracking_store=store)
    play_calls: list[dict[str, Any]] = []
    result = _run_resume(runtime, episodes, play_calls=play_calls)
    assert result["status"] == "playing"
    assert result["status"] != "series_complete"
    assert play_calls[0]["item"]["id"] == "s2e1"
    assert result["remaining_episodes"] == 3


def test_ac2_series_complete_only_when_full_list_exhausted() -> None:
    episodes = _episodes(0, seasons=[(1, 2), (2, 2)])
    completed = {"s1e1", "s1e2", "s2e1", "s2e2"}
    store = _FakeSeriesStore(completed=completed, pointer="s2e2", pointer_order=(2.0, 2.0))
    runtime = _make_runtime(series_tracking_store=store)
    result = _run_resume(runtime, episodes)
    assert result["status"] == "series_complete"
    assert result["success"] is False


# ---------------------------------------------------------------------------
# AC3 / T3 — Stage 1 independence
# ---------------------------------------------------------------------------


def test_ac3_plain_series_play_does_not_touch_series_store() -> None:
    store = _FakeSeriesStore(completed={"s1e1"}, pointer="s1e1", pointer_order=(1.0, 1.0))
    runtime = _make_runtime(series_tracking_store=store)
    episodes = _episodes(2)
    services_called: list[str] = []

    async def resolver(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "success": True,
            "jellyfin_id": "s1e1",
            "playback_plan": [dict(episodes[0])],
        }

    with ExitStack() as stack:
        for m in _flow_patches(episodes, services_called=services_called):
            stack.enter_context(m)
        stack.enter_context(
            patch(
                "custom_components.jellyfin_assist.orchestration.async_resolve_media_intent",
                new=AsyncMock(side_effect=resolver),
            )
        )
        result = run(
            async_media_orchestrator(
                _make_fake_hass(),
                runtime,
                query="test show",
                media_player=_PLAYER,
                operation="play",
                media_type="Series",
            )
        )
    # Play operation never enters the series resume/restart branch: no
    # series search, no reset, no pointer writes.
    assert SERVICE_SEARCH_SERIES not in services_called
    assert store.reset_called_with == []
    assert store.pointers_set == []
    assert result["operation"] == "play"


# ---------------------------------------------------------------------------
# AC4 / T4 — repeat preserved
# ---------------------------------------------------------------------------


def test_ac4_resume_never_resets_and_does_not_rebuild_full_queue() -> None:
    episodes = _episodes(4)
    store = _FakeSeriesStore(completed={"s1e1", "s1e2"}, pointer="s1e2", pointer_order=(1.0, 2.0))
    runtime = _make_runtime(series_tracking_store=store)
    play_calls: list[dict[str, Any]] = []
    result = _run_resume(runtime, episodes, play_calls=play_calls)
    assert result["status"] == "playing"
    assert store.reset_called_with == []
    # Queue holds only the remaining episodes (resume filter), first played.
    assert play_calls[0]["item"]["id"] == "s1e3"
    assert result["remaining_episodes"] == 2
    # Resume clears the restart-cycle marker and playlist origin.
    assert runtime.restart_cycle_episode_ids == frozenset()
    assert runtime.queued_playlist_id is None


def test_ac4_completion_mark_never_resets() -> None:
    store = _FakeSeriesStore(completed=set(), pointer=None, has_record=False)
    runtime = _make_runtime(series_tracking_store=store)
    runtime.client.async_get_item = AsyncMock(
        return_value=_make_raw_episode("s1e1", 1, 1)
    )
    run(advancement._async_mark_episode_completion(runtime, "s1e1"))
    assert store.marked == [(_USER, _SERIES, "s1e1")]
    assert store.reset_called_with == []


# ---------------------------------------------------------------------------
# AC5 — HA restart persistence (real store round-trip)
# ---------------------------------------------------------------------------


class _MemoryBackend:
    def __init__(self) -> None:
        self.data: dict[str, Any] | None = None

    async def async_load(self) -> dict[str, Any] | None:
        return deepcopy(self.data)

    async def async_save(self, data: Any) -> None:
        self.data = deepcopy(dict(data))


def test_ac5_store_survives_restart_and_resume_is_correct() -> None:
    backend = _MemoryBackend()
    store_before = SeriesTrackingStore(backend, storage_key="jellyfin_assist.test.series")
    run(store_before.async_load())
    run(store_before.mark_complete(_USER, _SERIES, "s1e1"))
    run(store_before.set_pointer(_USER, _SERIES, "s1e1", order=(1.0, 1.0)))

    # Simulate HA restart: a fresh store loads the persisted document.
    store_after = SeriesTrackingStore(backend, storage_key="jellyfin_assist.test.series")
    run(store_after.async_load())
    assert store_after.completed_ids(_USER, _SERIES) == {"s1e1"}
    assert store_after.pointer(_USER, _SERIES) == "s1e1"

    runtime = _make_runtime(series_tracking_store=store_after)
    episodes = _episodes(3)
    play_calls: list[dict[str, Any]] = []
    result = _run_resume(runtime, episodes, play_calls=play_calls)
    assert result["status"] == "playing"
    assert play_calls[0]["item"]["id"] == "s1e2"


# ---------------------------------------------------------------------------
# AC6 / T7 — retrieval failure
# ---------------------------------------------------------------------------


def test_ac6_query_error_is_lookup_failed_not_complete() -> None:
    episodes = _episodes(2)
    store = _FakeSeriesStore(completed=set(), pointer=None, has_record=False)
    runtime = _make_runtime(series_tracking_store=store)
    services_called: list[str] = []
    result = _run_resume(runtime, episodes, fail="raise", services_called=services_called)
    assert result["status"] == "series_lookup_failed"
    assert result["status"] != "series_complete"
    assert result["success"] is False
    # No queue mutation on failure.
    assert SERVICE_QUEUE_CLEAR not in services_called
    assert SERVICE_QUEUE_ADD not in services_called


def test_ac6_non_200_is_lookup_failed() -> None:
    runtime = _make_runtime(series_tracking_store=_FakeSeriesStore(has_record=False))
    result = _run_resume(runtime, _episodes(2), fail="non200")
    assert result["status"] == "series_lookup_failed"


def test_ac6_total_mismatch_is_list_unavailable() -> None:
    runtime = _make_runtime(series_tracking_store=_FakeSeriesStore(has_record=False))
    result = _run_resume(runtime, _episodes(3), fail="mismatch", total=10)
    assert result["status"] == "series_list_unavailable"
    assert result["status"] != "series_complete"


def test_ac6_restart_failures_mirror_resume() -> None:
    for fail, expected in (("raise", "series_lookup_failed"), ("mismatch", "series_list_unavailable")):
        runtime = _make_runtime(series_tracking_store=_FakeSeriesStore(has_record=False))
        services_called: list[str] = []
        result = _run_restart(
            runtime, _episodes(2), fail=fail, services_called=services_called
        )
        assert result["status"] == expected
        assert result["success"] is False
        assert SERVICE_QUEUE_CLEAR not in services_called


# ---------------------------------------------------------------------------
# AC7 / T2 / T8 — restart record (BR1)
# ---------------------------------------------------------------------------


def test_ac7_restart_writes_initialized_empty_record_and_plays_at_zero() -> None:
    episodes = _episodes(3)
    # Prior Jellyfin history exists; restart must block any re-import.
    episodes[0]["UserData"] = {"Played": True, "PlaybackPositionTicks": 0}
    episodes[1]["UserData"] = {"Played": True, "PlaybackPositionTicks": 0}
    store = _FakeSeriesStore(
        completed={"s1e1", "s1e2"}, pointer="s1e2", pointer_order=(1.0, 2.0)
    )
    runtime = _make_runtime(series_tracking_store=store)
    services_called: list[str] = []
    play_calls: list[dict[str, Any]] = []
    result = _run_restart(
        runtime, episodes, services_called=services_called, play_calls=play_calls
    )

    # BR1: initialized-but-empty record persisted first.
    assert store.reset_called_with == [(_USER, _SERIES)]
    assert store.completed_ids(_USER, _SERIES) == frozenset()
    assert store.pointer(_USER, _SERIES) is None
    assert store.seeded == []  # lazy seed never re-imports history

    # Full queue from episode 1, first episode played at an explicit 0:00.
    assert result["status"] == "playing"
    assert play_calls[0]["item"]["id"] == "s1e1"
    assert play_calls[0]["ticks"] == 0
    assert runtime.restart_cycle_episode_ids == frozenset({"s1e1", "s1e2", "s1e3"})
    assert result["remaining_episodes"] == 3


def test_ac7_no_destructive_jellyfin_position_calls() -> None:
    episodes = _episodes(2)
    runtime = _make_runtime(series_tracking_store=_FakeSeriesStore())
    services_called: list[str] = []
    _run_restart(runtime, episodes, services_called=services_called)
    allowed = {
        SERVICE_SEARCH_SERIES,
        SERVICE_QUEUE_CLEAR,
        SERVICE_QUEUE_ADD,
    }
    assert set(services_called) <= allowed, (
        "restart must not call any destructive Jellyfin position API"
    )


def test_ac7_resume_after_restart_returns_episode_one() -> None:
    episodes = _episodes(3)
    episodes[1]["UserData"] = {"Played": True, "PlaybackPositionTicks": 0}
    store = _FakeSeriesStore(has_record=False)
    runtime = _make_runtime(series_tracking_store=store)

    # Restart writes the initialized-empty record.
    _run_restart(runtime, episodes)
    # Resume afterwards: seed is blocked by the record; result = episode 1.
    play_calls: list[dict[str, Any]] = []
    result = _run_resume(runtime, episodes, play_calls=play_calls)
    assert result["status"] == "playing"
    assert play_calls[0]["item"]["id"] == "s1e1"
    assert store.seeded == []


def test_br1_restart_cycle_marker_forces_zero_in_play_item() -> None:
    # media_actions.async_play_item forces 0:00 for restart-cycle ids when
    # the caller passes no explicit ticks (queue-advancement path).
    from custom_components.jellyfin_assist import media_actions

    runtime = _make_runtime(restart_cycle_episode_ids=frozenset({"s1e2"}))
    chromecast_calls: list[dict[str, Any]] = []

    async def _fake_chromecast(hass, rt, *, target_entity_id, item_id, start_position_ticks=None):
        chromecast_calls.append({"item_id": item_id, "ticks": start_position_ticks})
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
    assert chromecast_calls[0]["ticks"] == 0


# ---------------------------------------------------------------------------
# AC8 / T9 — BR2 operation preserved through numbered selection
# ---------------------------------------------------------------------------


def _seed_pending(operation: str) -> dict[str, Any]:
    return {
        "items": [
            {
                "id": "series-a",
                "name": "Show A",
                "type": "Series",
                "year": 1999,
                "artist_name": None,
                "album": None,
                "album_artist": None,
            },
            {
                "id": "series-b",
                "name": "Show B",
                "type": "Series",
                "year": 2001,
                "artist_name": None,
                "album": None,
                "album_artist": None,
            },
        ],
        "media_player": _PLAYER,
        "operation": operation,
        "query": "show",
        "intent": "Series",
    }


def test_ac8_ambiguous_resume_stores_pending_selection() -> None:
    runtime = _make_runtime()

    async def resolver(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "success": False,
            "status": "multiple_matches",
            "query": "show",
            "items": [
                {"id": "series-a", "name": "Show A", "year": 1999},
                {"id": "series-b", "name": "Show B", "year": 2001},
            ],
        }

    with ExitStack() as stack:
        stack.enter_context(
            patch(
                "custom_components.jellyfin_assist.orchestration._action",
                new=_make_fake_action([]),
            )
        )
        stack.enter_context(
            patch(
                "custom_components.jellyfin_assist.orchestration.async_resolve_media_intent",
                new=AsyncMock(side_effect=resolver),
            )
        )
        result = run(
            async_media_orchestrator(
                _make_fake_hass(),
                runtime,
                query="show",
                media_player=_PLAYER,
                operation="resume",
                media_type="Series",
            )
        )
    assert result["status"] == "pending_selection"
    assert result["operation"] == "resume"
    pending = runtime.pending_selection
    assert pending is not None
    assert pending["operation"] == "resume"
    assert pending["intent"] == "Series"
    assert len(pending["items"]) == 2
    assert "1. Show A" in result["message"]
    assert "2. Show B" in result["message"]
    assert "Please select a number." in result["message"]


def test_ac8_ambiguous_restart_stores_pending_selection() -> None:
    runtime = _make_runtime()

    async def resolver(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "success": False,
            "status": "multiple_matches",
            "query": "show",
            "items": [
                {"id": "series-a", "name": "Show A"},
                {"id": "series-b", "name": "Show B"},
            ],
        }

    with ExitStack() as stack:
        stack.enter_context(
            patch(
                "custom_components.jellyfin_assist.orchestration._action",
                new=_make_fake_action([]),
            )
        )
        stack.enter_context(
            patch(
                "custom_components.jellyfin_assist.orchestration.async_resolve_media_intent",
                new=AsyncMock(side_effect=resolver),
            )
        )
        result = run(
            async_media_orchestrator(
                _make_fake_hass(),
                runtime,
                query="show",
                media_player=_PLAYER,
                operation="restart",
                media_type="Series",
            )
        )
    assert result["status"] == "pending_selection"
    assert runtime.pending_selection is not None
    assert runtime.pending_selection["operation"] == "restart"


def _pending_dispatch_patches(captured: dict[str, Any], selected_id: str) -> list[Any]:
    async def resolver(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {"success": True, "jellyfin_id": selected_id, "query": "show"}

    async def resume_spy(hass, rt, *, series_id, media_player, context=None):
        captured["resume"] = series_id
        return {"success": True, "status": "playing", "message": "ok", "playback_plan": []}

    async def restart_spy(hass, rt, *, series_id, media_player, context=None):
        captured["restart"] = series_id
        return {"success": True, "status": "playing", "message": "ok", "playback_plan": []}

    return [
        patch(
            "custom_components.jellyfin_assist.orchestration._action",
            new=_make_fake_action([]),
        ),
        patch(
            "custom_components.jellyfin_assist.orchestration.async_resolve_media_intent",
            new=AsyncMock(side_effect=resolver),
        ),
        patch(
            "custom_components.jellyfin_assist.orchestration.async_resume_series",
            new=resume_spy,
        ),
        patch(
            "custom_components.jellyfin_assist.orchestration.async_restart_series",
            new=restart_spy,
        ),
        patch(
            "custom_components.jellyfin_assist.orchestration._async_execute_playback_plan",
            new=AsyncMock(
                side_effect=AssertionError(
                    "generic play tail must not run for series resume/restart"
                )
            ),
        ),
    ]


def test_ac8_pending_resume_selection_dispatches_resume_series() -> None:
    runtime = _make_runtime()
    runtime.pending_selection = _seed_pending("resume")
    runtime.client.async_get_item = AsyncMock(
        side_effect=lambda user_id, item_id: {
            "Id": item_id,
            "Name": "Show B" if item_id == "series-b" else "Show A",
            "Type": "Series",
        }
    )
    captured: dict[str, Any] = {}
    with ExitStack() as stack:
        for m in _pending_dispatch_patches(captured, "series-b"):
            stack.enter_context(m)
        result = run(async_play_pending_media(_make_fake_hass(), runtime, selection=2))
    assert captured.get("resume") == "series-b"
    assert "restart" not in captured
    assert result["success"] is True
    assert runtime.pending_selection is None


def test_ac8_pending_restart_selection_dispatches_restart_series() -> None:
    runtime = _make_runtime()
    runtime.pending_selection = _seed_pending("restart")
    runtime.client.async_get_item = AsyncMock(
        side_effect=lambda user_id, item_id: {
            "Id": item_id,
            "Name": "Show B" if item_id == "series-b" else "Show A",
            "Type": "Series",
        }
    )
    captured: dict[str, Any] = {}
    with ExitStack() as stack:
        for m in _pending_dispatch_patches(captured, "series-a"):
            stack.enter_context(m)
        result = run(async_play_pending_media(_make_fake_hass(), runtime, selection=1))
    assert captured.get("restart") == "series-a"
    assert "resume" not in captured
    assert result["success"] is True
    assert runtime.pending_selection is None


# ---------------------------------------------------------------------------
# AC9 / T5 / T10 — BR3 one-time bootstrap seed
# ---------------------------------------------------------------------------


def test_ac9_seed_once_from_jellyfin_history() -> None:
    episodes = [
        _make_raw_episode("s1e1", 1, 1, played=True),
        _make_raw_episode("s1e2", 1, 2, ticks=500_000_000),
        _make_raw_episode("s1e3", 1, 3),
    ]
    store = _FakeSeriesStore(has_record=False)
    runtime = _make_runtime(series_tracking_store=store)

    # First resume seeds from history: completed = Played; pointer = furthest
    # episode with progress (s1e2, ticks > 0).
    play_calls: list[dict[str, Any]] = []
    result = _run_resume(runtime, episodes, play_calls=play_calls)
    assert len(store.seeded) == 1
    assert store.seeded[0]["completed"] == ["s1e1"]
    assert store.seeded[0]["pointer"] == "s1e2"
    # T5: first resume = established progress, never episode 1.
    assert play_calls[0]["item"]["id"] == "s1e2"
    assert result["status"] == "playing"

    # Second resume does not re-seed.
    _run_resume(runtime, episodes)
    assert len(store.seeded) == 1


def test_ac9_seed_doc_notes_out_of_jma_limitation() -> None:
    doc = advancement.__dict__.get("_async_seed_series_record")
    # The seed helper lives in orchestration; pin the documented limitation.
    from custom_components.jellyfin_assist import orchestration

    doc = orchestration._async_seed_series_record.__doc__ or ""
    assert "NOT continuously" in doc


# ---------------------------------------------------------------------------
# AC10 / T11 — BR4 pointer invariant
# ---------------------------------------------------------------------------


def test_ac10_queueing_and_selecting_never_advance_pointer() -> None:
    episodes = _episodes(3)
    store = _FakeSeriesStore(completed={"s1e1"}, pointer="s1e1", pointer_order=(1.0, 1.0))
    runtime = _make_runtime(series_tracking_store=store)
    _run_resume(runtime, episodes)
    _run_restart(runtime, episodes)
    # Neither flow writes the pointer; only advancement hooks do.
    assert store.pointers_set == []
    assert store.pointer(_USER, _SERIES) == "s1e1" or store.pointer(_USER, _SERIES) is None


def test_ac10_completion_hook_marks_and_advances() -> None:
    store = _FakeSeriesStore(completed=set(), pointer=None, has_record=False)
    runtime = _make_runtime(series_tracking_store=store)
    runtime.client.async_get_item = AsyncMock(
        return_value=_make_raw_episode("s1e3", 1, 3)
    )
    run(advancement._async_mark_episode_completion(runtime, "s1e3"))
    assert store.marked == [(_USER, _SERIES, "s1e3")]
    assert store.pointers_set == [(_USER, _SERIES, "s1e3", (1.0, 3.0))]


def test_ac10_non_episode_and_missing_series_skip_hooks() -> None:
    store = _FakeSeriesStore(has_record=False)
    runtime = _make_runtime(series_tracking_store=store)
    runtime.client.async_get_item = AsyncMock(
        return_value={"Id": "m1", "Type": "Movie", "Name": "Movie"}
    )
    run(advancement._async_mark_episode_completion(runtime, "m1"))
    run(advancement._async_advance_series_pointer(runtime, "m1"))
    assert store.marked == []
    assert store.pointers_set == []

    runtime.client.async_get_item = AsyncMock(
        return_value={"Id": "e1", "Type": "Episode", "Name": "E1"}  # no SeriesId
    )
    run(advancement._async_mark_episode_completion(runtime, "e1"))
    assert store.marked == []


def test_ac10_hook_failures_never_raise() -> None:
    class _BrokenStore(_FakeSeriesStore):
        async def mark_complete(self, user_id, series_id, episode_id):
            raise OSError("store down")

    runtime = _make_runtime(series_tracking_store=_BrokenStore())
    runtime.client.async_get_item = AsyncMock(
        return_value=_make_raw_episode("s1e1", 1, 1)
    )
    run(advancement._async_mark_episode_completion(runtime, "s1e1"))  # no raise

    runtime.client.async_get_item = AsyncMock(side_effect=OSError("client down"))
    run(advancement._async_advance_series_pointer(runtime, "s1e1"))  # no raise


# ---------------------------------------------------------------------------
# T6 — routing (voice intents, jma.play modes, orchestrator enum)
# ---------------------------------------------------------------------------


def test_t6_voice_intents_map_to_series_operations() -> None:
    assert voice._MEDIA_REQUESTS[voice.INTENT_SHOW_RESUME] == (
        "show_request",
        "Series",
        "resume",
    )
    assert voice._MEDIA_REQUESTS[voice.INTENT_SHOW_RESTART] == (
        "show_request",
        "Series",
        "restart",
    )


def test_t6_coerce_play_args_validates_resume_restart_modes() -> None:
    from custom_components.jellyfin_assist.ai_tools import coerce_play_args

    args, error = coerce_play_args({"item_ids": "s1", "mode": "resume"})
    assert error is None
    assert args["mode"] == "resume"

    args, error = coerce_play_args({"item_ids": ["a", "b"], "mode": "resume"})
    assert error is not None and "exactly one item_id" in error

    args, error = coerce_play_args(
        {"item_ids": "s1", "mode": "restart", "similar_to_current": True}
    )
    assert error is not None and "similar_to_current" in error


def test_t6_play_series_mode_dispatches_resume_and_restart() -> None:
    from custom_components.jellyfin_assist import ai_actions

    captured: dict[str, Any] = {}

    async def resume_spy(hass, rt, *, series_id, media_player):
        captured["resume"] = series_id
        return {"success": True, "status": "playing", "message": "ok", "playback_plan": []}

    async def restart_spy(hass, rt, *, series_id, media_player):
        captured["restart"] = series_id
        return {"success": True, "status": "playing", "message": "ok", "playback_plan": []}

    series_native = {"Id": "s1", "Name": "Test Show", "Type": "Series"}
    movie_native = {"Id": "s1", "Name": "Test Movie", "Type": "Movie"}

    base_patches = [
        patch(
            "custom_components.jellyfin_assist.ai_actions._catalog_membership",
            return_value=(["s1"], []),
        ),
        patch(
            "custom_components.jellyfin_assist.ai_actions.async_resume_series",
            new=resume_spy,
        ),
        patch(
            "custom_components.jellyfin_assist.ai_actions.async_restart_series",
            new=restart_spy,
        ),
    ]
    runtime = _make_runtime()
    hass = _make_fake_hass()

    with ExitStack() as stack:
        for m in base_patches:
            stack.enter_context(m)
        stack.enter_context(
            patch(
                "custom_components.jellyfin_assist.ai_actions._requery_native",
                new=AsyncMock(return_value=([series_native], [])),
            )
        )
        result = run(
            ai_actions._play_series_mode(
                hass, runtime, {"mode": "resume", "item_ids": ["s1"]},
                media_player=_PLAYER, media_player_name="Test",
            )
        )
    assert captured.get("resume") == "s1"
    assert result["valid"] is True

    with ExitStack() as stack:
        for m in base_patches:
            stack.enter_context(m)
        stack.enter_context(
            patch(
                "custom_components.jellyfin_assist.ai_actions._requery_native",
                new=AsyncMock(return_value=([series_native], [])),
            )
        )
        run(
            ai_actions._play_series_mode(
                hass, runtime, {"mode": "restart", "item_ids": ["s1"]},
                media_player=_PLAYER, media_player_name="Test",
            )
        )
    assert captured.get("restart") == "s1"

    with ExitStack() as stack:
        for m in base_patches:
            stack.enter_context(m)
        stack.enter_context(
            patch(
                "custom_components.jellyfin_assist.ai_actions._requery_native",
                new=AsyncMock(return_value=([movie_native], [])),
            )
        )
        result = run(
            ai_actions._play_series_mode(
                hass, runtime, {"mode": "resume", "item_ids": ["s1"]},
                media_player=_PLAYER, media_player_name="Test",
            )
        )
    assert result["valid"] is False
    assert result["status"] == "invalid_args"