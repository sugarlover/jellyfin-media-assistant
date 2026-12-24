"""Tests for the per-user, per-series episode-completion + resume-pointer store."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from typing import Any, Mapping

import pytest

from custom_components.jellyfin_assist.series_tracking_store import (
    SERIES_TRACKING_SCHEMA_VERSION,
    SeriesTrackingStore,
    SeriesTrackingStoreError,
)

USER = "user-1"
SERIES = "series-1"
EP_A = "ep-a"
EP_B = "ep-b"
OTHER_SERIES = "series-2"


def run(coro: Any) -> Any:
    return asyncio.run(coro)


class MemoryBackend:
    def __init__(self, data: Mapping[str, Any] | None = None) -> None:
        self.data = deepcopy(dict(data) if data is not None else None)
        self.save_count = 0

    async def async_load(self) -> dict[str, Any] | None:
        return deepcopy(self.data)

    async def async_save(self, data: Mapping[str, Any]) -> None:
        self.data = deepcopy(dict(data))
        self.save_count += 1


class BrokenBackend(MemoryBackend):
    async def async_load(self) -> dict[str, Any] | None:
        raise OSError("storage unavailable")


def store(backend: MemoryBackend | None = None) -> tuple[SeriesTrackingStore, MemoryBackend]:
    backend = backend or MemoryBackend()
    tracking = SeriesTrackingStore(backend, storage_key="jellyfin_assist.series-tracking.entry")
    run(tracking.async_load())
    return tracking, backend


def test_mark_complete_persists_completed_episode_ids() -> None:
    tracking, backend = store()
    run(tracking.mark_complete(USER, SERIES, EP_A))
    run(tracking.mark_complete(USER, SERIES, EP_B))

    assert tracking.completed_ids(USER, SERIES) == {EP_A, EP_B}
    # Every change persists to the backend.
    assert backend.save_count == 2
    # The persisted payload is the versioned nested shape.
    assert backend.data["schema_version"] == SERIES_TRACKING_SCHEMA_VERSION
    entry = backend.data["series"][SERIES][USER]
    assert set(entry["completed_episode_ids"]) == {EP_A, EP_B}
    assert isinstance(entry["updated_at"], float)
    assert entry["updated_at"] >= 0


def test_mark_complete_is_idempotent_for_an_episode() -> None:
    tracking, backend = store()
    run(tracking.mark_complete(USER, SERIES, EP_A))
    run(tracking.mark_complete(USER, SERIES, EP_A))

    assert tracking.completed_ids(USER, SERIES) == {EP_A}
    # Re-marking the same episode must not duplicate it in the stored list.
    assert backend.data["series"][SERIES][USER]["completed_episode_ids"] == [EP_A]


def test_mark_complete_never_advances_the_pointer() -> None:
    # BR4 at the store level: marking completion alone must not move the
    # resume pointer; only set_pointer (completion/position-write hooks) does.
    tracking, _ = store()
    run(tracking.mark_complete(USER, SERIES, EP_A))
    run(tracking.mark_complete(USER, SERIES, EP_B))

    assert tracking.pointer(USER, SERIES) is None


def test_completion_state_is_keyed_separately_per_user_and_series() -> None:
    tracking, _ = store()
    run(tracking.mark_complete(USER, SERIES, EP_A))
    run(tracking.mark_complete("user-2", SERIES, EP_B))
    run(tracking.mark_complete(USER, OTHER_SERIES, EP_B))

    assert tracking.completed_ids(USER, SERIES) == {EP_A}
    assert tracking.completed_ids("user-2", SERIES) == {EP_B}
    assert tracking.completed_ids(USER, OTHER_SERIES) == {EP_B}
    # An untouched (user, series) pair has no completions.
    assert tracking.completed_ids("user-3", OTHER_SERIES) == frozenset()


def test_save_load_round_trip_restores_state() -> None:
    tracking, backend = store()
    run(tracking.mark_complete(USER, SERIES, EP_A))
    run(tracking.set_pointer(USER, SERIES, EP_A, order=(1, 1)))
    run(tracking.mark_complete("user-2", SERIES, EP_B))

    restored = SeriesTrackingStore(backend, storage_key="jellyfin_assist.series-tracking.entry")
    run(restored.async_load())

    assert restored.completed_ids(USER, SERIES) == {EP_A}
    assert restored.pointer(USER, SERIES) == EP_A
    assert restored.completed_ids("user-2", SERIES) == {EP_B}


def test_pointer_is_null_for_an_unknown_pair() -> None:
    tracking, _ = store()
    assert tracking.pointer(USER, SERIES) is None
    assert not tracking.has_record(USER, SERIES)


def test_set_pointer_is_monotonic_max_advance() -> None:
    # T1/AC1: the pointer is the chronologically-furthest established
    # progress; an earlier episode never moves it back.
    tracking, _ = store()
    run(tracking.set_pointer(USER, SERIES, EP_A, order=(1, 1)))
    assert tracking.pointer(USER, SERIES) == EP_A

    run(tracking.set_pointer(USER, SERIES, EP_B, order=(1, 2)))
    assert tracking.pointer(USER, SERIES) == EP_B

    # Rewatch / position write for an earlier episode: no regression.
    run(tracking.set_pointer(USER, SERIES, EP_A, order=(1, 1)))
    assert tracking.pointer(USER, SERIES) == EP_B


def test_set_pointer_without_order_never_moves_pointer() -> None:
    # B4: a pointer write without usable ordering evidence never moves the
    # pointer -- not on an empty store, and never for an established one.
    tracking, _ = store()
    run(tracking.set_pointer(USER, SERIES, EP_B))
    assert tracking.pointer(USER, SERIES) is None
    run(tracking.set_pointer(USER, SERIES, EP_B, order=(2, 1)))
    assert tracking.pointer(USER, SERIES) == EP_B
    run(tracking.set_pointer(USER, SERIES, EP_A))
    assert tracking.pointer(USER, SERIES) == EP_B


def test_pointer_order_survives_reload_for_monotonicity() -> None:
    # AC5: the persisted order keeps the max-advance invariant across an
    # HA restart (a reloaded store still refuses to regress the pointer).
    tracking, backend = store()
    run(tracking.set_pointer(USER, SERIES, EP_B, order=(2, 1)))

    restored = SeriesTrackingStore(backend, storage_key="jellyfin_assist.series-tracking.entry")
    run(restored.async_load())
    assert restored.pointer(USER, SERIES) == EP_B

    run(restored.set_pointer(USER, SERIES, EP_A, order=(1, 5)))
    assert restored.pointer(USER, SERIES) == EP_B


def test_reset_series_writes_initialized_empty_record() -> None:
    # BR1/T2/AC7: restart writes an initialized-but-empty record (empty set +
    # null pointer) so lazy seeding cannot reimport prior Jellyfin history.
    tracking, backend = store()
    run(tracking.mark_complete(USER, SERIES, EP_A))
    run(tracking.set_pointer(USER, SERIES, EP_B, order=(1, 2)))

    run(tracking.reset_series(USER, SERIES))

    assert tracking.has_record(USER, SERIES)
    assert tracking.completed_ids(USER, SERIES) == frozenset()
    assert tracking.pointer(USER, SERIES) is None
    entry = backend.data["series"][SERIES][USER]
    assert entry["completed_episode_ids"] == []
    assert entry["resume_pointer"] is None


def test_reset_series_clears_only_that_users_series() -> None:
    tracking, _ = store()
    run(tracking.mark_complete(USER, SERIES, EP_A))
    run(tracking.mark_complete("user-2", SERIES, EP_B))
    run(tracking.mark_complete(USER, OTHER_SERIES, EP_B))

    run(tracking.reset_series(USER, SERIES))

    assert tracking.completed_ids(USER, SERIES) == frozenset()
    # The other user's completions for the same series survive the reset.
    assert tracking.completed_ids("user-2", SERIES) == {EP_B}
    # The other series for the same user survives.
    assert tracking.completed_ids(USER, OTHER_SERIES) == {EP_B}


def test_reset_series_then_mark_recreates_state() -> None:
    tracking, _ = store()
    run(tracking.mark_complete(USER, SERIES, EP_A))
    run(tracking.reset_series(USER, SERIES))
    run(tracking.mark_complete(USER, SERIES, EP_B))

    assert tracking.completed_ids(USER, SERIES) == {EP_B}


def test_has_record_blocks_reseed_after_reset() -> None:
    # T10/AC9: a BR1 restart record counts as an existing record.
    tracking, _ = store()
    assert not tracking.has_record(USER, SERIES)
    run(tracking.reset_series(USER, SERIES))
    assert tracking.has_record(USER, SERIES)


def test_load_drops_unknown_ids_and_structurally_invalid_entries() -> None:
    backend = MemoryBackend(
        {
            "schema_version": SERIES_TRACKING_SCHEMA_VERSION,
            "series": {
                # Unknown series id / unknown user id that contain no valid
                # entries must drop out entirely.
                "junk-series": {
                    "junk-user": {
                        "completed_episode_ids": [],
                        "resume_pointer": None,
                        "updated_at": -1,
                    }
                },
                # A valid series/user entry coexists with junk that is dropped.
                SERIES: {
                    USER: {
                        "completed_episode_ids": [EP_A, "  ", None, 7, "ep-x", EP_B],
                        "resume_pointer": EP_B,
                        "updated_at": 123.0,
                    },
                    # Non-mapping user state is dropped.
                    "bad-user": "not-a-mapping",
                    # Missing/invalid updated_at is dropped.
                    "bad-user-2": {"completed_episode_ids": [EP_A]},
                    "bad-user-3": {"completed_episode_ids": [EP_A], "updated_at": "nope"},
                },
            },
        }
    )
    tracking, _ = store(backend)

    # Only the structurally valid (user, series), episodes are kept; junk
    # episode ids (empty, None, non-string) are dropped.
    assert tracking.completed_ids(USER, SERIES) == {EP_A, EP_B, "ep-x"}
    assert tracking.pointer(USER, SERIES) == EP_B
    # The junk series is gone.
    assert tracking.completed_ids("junk-user", "junk-series") == frozenset()
    assert not tracking.has_record("junk-user", "junk-series")
    # The invalid user entries are gone.
    assert tracking.completed_ids("bad-user", SERIES) == frozenset()
    assert tracking.completed_ids("bad-user-2", SERIES) == frozenset()
    assert tracking.completed_ids("bad-user-3", SERIES) == frozenset()


def test_load_keeps_initialized_empty_record() -> None:
    # BR1/B1: an initialized-but-empty record is structurally valid and must
    # survive a reload (the persisted initialized flag is what blocks lazy
    # re-seeding; a record without the flag is not evidence of init).
    backend = MemoryBackend(
        {
            "schema_version": SERIES_TRACKING_SCHEMA_VERSION,
            "series": {
                SERIES: {
                    USER: {
                        "completed_episode_ids": [],
                        "resume_pointer": None,
                        "initialized": True,
                        "updated_at": 10.0,
                    }
                }
            },
        }
    )
    tracking, _ = store(backend)

    assert tracking.has_record(USER, SERIES)
    assert tracking.completed_ids(USER, SERIES) == frozenset()
    assert tracking.pointer(USER, SERIES) is None


def test_load_drops_entries_when_schema_version_is_unknown() -> None:
    # An unrecognized schema version is treated as empty -- nothing is
    # trusted, so all tracking state is discarded on load.
    backend = MemoryBackend(
        {
            "schema_version": 999,
            "series": {SERIES: {USER: {"completed_episode_ids": [EP_A], "updated_at": 1.0}}},
        }
    )
    tracking, _ = store(backend)

    assert tracking.completed_ids(USER, SERIES) == frozenset()
    assert tracking.pointer(USER, SERIES) is None


def test_load_tolerates_absent_or_non_mapping_payload() -> None:
    empty, _ = store(MemoryBackend(None))
    assert empty.completed_ids(USER, SERIES) == frozenset()

    garbage, _ = store(MemoryBackend({"not": "a dict"}))
    assert garbage.completed_ids(USER, SERIES) == frozenset()


def test_remarks_after_load_preserve_persisted_order() -> None:
    backend = MemoryBackend(
        {
            "schema_version": SERIES_TRACKING_SCHEMA_VERSION,
            "series": {
                SERIES: {
                    USER: {
                        "completed_episode_ids": [EP_A, EP_B],
                        "resume_pointer": EP_B,
                        "updated_at": 10.0,
                    }
                }
            },
        }
    )
    tracking, _ = store(backend)
    # Load order is preserved for the surviving entries.
    assert tracking.completed_ids(USER, SERIES) == {EP_A, EP_B}
    assert backend.data["series"][SERIES][USER]["completed_episode_ids"] == [EP_A, EP_B]

    # A new mark appends after the loaded entries.
    run(tracking.mark_complete(USER, SERIES, "ep-c"))
    assert backend.data["series"][SERIES][USER]["completed_episode_ids"] == [
        EP_A,
        EP_B,
        "ep-c",
    ]


def test_mark_complete_rejects_blank_ids() -> None:
    tracking, _ = store()
    with pytest.raises(ValueError, match="User id"):
        run(tracking.mark_complete("  ", SERIES, EP_A))
    with pytest.raises(ValueError, match="Series id"):
        run(tracking.mark_complete(USER, " ", EP_A))
    with pytest.raises(ValueError, match="Episode id"):
        run(tracking.mark_complete(USER, SERIES, "   "))
    # A blank id never creates state.
    assert tracking.completed_ids(USER, SERIES) == frozenset()


def test_completed_ids_and_pointer_reject_blank_keys_without_state() -> None:
    tracking, _ = store()
    with pytest.raises(ValueError, match="User id"):
        tracking.completed_ids("", SERIES)
    with pytest.raises(ValueError, match="Series id"):
        tracking.completed_ids(USER, "")
    with pytest.raises(ValueError, match="User id"):
        tracking.pointer("", SERIES)
    with pytest.raises(ValueError, match="Series id"):
        tracking.pointer(USER, "")


def test_seed_record_writes_completed_and_pointer_in_one_save() -> None:
    # BR3/§2.5 one-time bootstrap: the Jellyfin UserData state lands in a
    # single save, not one save per episode.
    tracking, backend = store()
    run(
        tracking.seed_record(
            USER,
            SERIES,
            completed_episode_ids=[EP_A],
            pointer_episode_id=EP_B,
            pointer_order=(1, 2),
        )
    )

    assert tracking.completed_ids(USER, SERIES) == {EP_A}
    assert tracking.pointer(USER, SERIES) == EP_B
    assert tracking.has_record(USER, SERIES)
    assert backend.save_count == 1
    entry = backend.data["series"][SERIES][USER]
    assert entry["completed_episode_ids"] == [EP_A]
    assert entry["resume_pointer"] == EP_B
    assert entry["resume_pointer_order"] == [1, 2]


def test_seed_record_with_no_history_writes_initialized_empty_record() -> None:
    tracking, backend = store()
    run(
        tracking.seed_record(
            USER, SERIES, completed_episode_ids=[], pointer_episode_id=None
        )
    )

    assert tracking.has_record(USER, SERIES)
    assert tracking.completed_ids(USER, SERIES) == frozenset()
    assert tracking.pointer(USER, SERIES) is None
    assert backend.save_count == 1


def test_seed_record_deduplicates_completed_ids_preserving_first_seen_order() -> None:
    tracking, backend = store()
    run(
        tracking.seed_record(
            USER,
            SERIES,
            completed_episode_ids=[EP_B, EP_A, EP_B, "  "],
            pointer_episode_id=EP_B,
            pointer_order=(1, 2),
        )
    )
    assert backend.data["series"][SERIES][USER]["completed_episode_ids"] == [
        EP_B,
        EP_A,
    ]


def test_seed_record_rejects_blank_ids() -> None:
    tracking, _ = store()
    with pytest.raises(ValueError, match="User id"):
        run(tracking.seed_record(" ", SERIES, completed_episode_ids=[]))
    with pytest.raises(ValueError, match="Series id"):
        run(tracking.seed_record(USER, " ", completed_episode_ids=[]))
    with pytest.raises(ValueError, match="Episode id"):
        run(
            tracking.seed_record(
                USER, SERIES, completed_episode_ids=[], pointer_episode_id=" "
            )
        )
    assert not tracking.has_record(USER, SERIES)


def test_storage_load_failure_uses_series_tracking_error_boundary() -> None:
    tracking = SeriesTrackingStore(BrokenBackend(), storage_key="jellyfin_assist.series-tracking.entry")

    with pytest.raises(SeriesTrackingStoreError, match="Could not load series tracking storage"):
        run(tracking.async_load())