"""Per-user, per-series episode-completion + resume-pointer store.

Mirrors the music album-tracking pattern (``album_tracking_store.py``): a
versioned HA Store payload keeps boolean completion state and the resume
pointer locally, keyed by ``(series, user)``::

    {
        "schema_version": 1,
        "series": {
            "<series_id>": {
                "<user_id>": {
                    "completed_episode_ids": [...],
                    "resume_pointer": "<episode_id>" | None,
                    "initialized": true | false,
                    "updated_at": <epoch float>,
                }
            }
        },
        "restart_cycles": {
            "<user_id>": {
                "<series_id>": {"episode_ids": [...], "updated_at": <epoch float>}
            }
        },
    }

The resume pointer is the chronologically-furthest episode with established
progress for the user (``max``-advance; an earlier episode never moves it
back, and a write without usable ordering evidence never moves it at all).
It is advanced by the playback hooks only -- never from queueing or
selection.

``initialized`` distinguishes a record seeded/created from real history
(``mark_complete``, ``seed_record``, ``reset_series``) from a hook-created
shell: ``has_record`` is True only for initialized records, so a playback
hook that touches tracking first can never block the one-time Jellyfin
history seed (B1).

``restart_cycles`` persists the BR1 restart-cycle episode ids per
``(user, series)`` so a fresh cycle survives an HA restart and stays
independent of the player queue -- changing players or playing unrelated
media never invalidates it (B2). At play time the cycle ids decide 0:00
forcing: a cycle episode WITHOUT evidence of genuine new-cycle progress
(completed in the new cycle, or the resume pointer -- both reset by a
restart and written only by real playback, BR4) is forced to 0:00, so a
stale pre-cycle Jellyfin position never leaks into the new cycle.

No Jellyfin API call is made here and no Jellyfin position is touched: this
is local state only.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Mapping
from typing import Any, Protocol

# Bump when the payload layout changes; older versions are treated as empty.
SERIES_TRACKING_SCHEMA_VERSION = 1


class SeriesTrackingStoreBackend(Protocol):
    """Storage surface required by :class:`SeriesTrackingStore`."""

    async def async_load(self) -> dict[str, Any] | None: ...

    async def async_save(self, data: Mapping[str, Any]) -> None: ...


class SeriesTrackingStoreError(RuntimeError):
    """Raised when series tracking state cannot be loaded or saved."""


def _text(value: Any) -> str | None:
    """Return a stripped string value, or None when blank."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value or None


def _normalized_pointer_order(value: Any) -> tuple[float, ...] | None:
    """Return a monotonic-comparable order tuple, or None when invalid.

    The order keeps the max-advance invariant across reloads; only sequences
    of finite real numbers (never bool) are trusted. Non-finite values are
    not comparable evidence (B4): inf would compare "forward" against every
    established order and nan comparisons are undefined. An absent or
    invalid order degrades to "replace unconditionally".
    """
    if not isinstance(value, (list, tuple)):
        return None
    numbers: list[float] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            return None
        number = float(item)
        if not math.isfinite(number):
            return None
        numbers.append(number)
    return tuple(numbers) or None


def _normalized_series_entry(state: Any) -> dict[str, Any] | None:
    """Validate one ``(series, user)`` entry; None when structurally invalid."""
    if not isinstance(state, Mapping):
        return None
    completed = state.get("completed_episode_ids")
    if not isinstance(completed, list):
        return None
    updated_at = state.get("updated_at")
    # bool is a subclass of int; timestamps must be real, non-negative numbers.
    if isinstance(updated_at, bool) or not isinstance(updated_at, (int, float)) or updated_at < 0:
        return None
    completed_ids: list[str] = []
    seen: set[str] = set()
    for episode_id in completed:
        normalized = _text(episode_id)
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        completed_ids.append(normalized)
    # The pointer is optional; a blank or non-string value is treated as null.
    pointer = _text(state.get("resume_pointer"))
    return {
        "completed_episode_ids": completed_ids,
        "resume_pointer": pointer,
        "pointer_order": _normalized_pointer_order(state.get("resume_pointer_order")),
        # B1: only history-seeded / history-mutated records count as
        # initialized; a hook-created shell stays False.
        "initialized": state.get("initialized") is True,
        "updated_at": float(updated_at),
    }


def _normalized_series(raw: Any) -> dict[str, dict[str, Any]]:
    """Return valid ``{series_id: {user_id: entry}}`` tracking state."""
    series_state: dict[str, dict[str, Any]] = {}
    if not isinstance(raw, Mapping):
        return series_state
    for series_id, users in raw.items():
        normalized_series = _text(series_id)
        if not normalized_series or not isinstance(users, Mapping):
            continue
        users_state: dict[str, Any] = {}
        for user_id, state in users.items():
            normalized_user = _text(user_id)
            if not normalized_user:
                continue
            entry = _normalized_series_entry(state)
            if entry is not None:
                users_state[normalized_user] = entry
        # An unknown/empty series containing no valid entries drops out.
        if users_state:
            series_state[normalized_series] = users_state
    return series_state


def _normalized_restart_cycles(raw: Any) -> dict[str, dict[str, frozenset[str]]]:
    """Return valid ``{user_id: {series_id: frozenset(episode_ids)}}`` cycles.

    B2: the durable restart-cycle state. Malformed series/entries drop out;
    an entry with no usable episode ids is treated as absent.
    """
    cycles: dict[str, dict[str, frozenset[str]]] = {}
    if not isinstance(raw, Mapping):
        return cycles
    for user_id, series_map in raw.items():
        normalized_user = _text(user_id)
        if not normalized_user or not isinstance(series_map, Mapping):
            continue
        per_series: dict[str, frozenset[str]] = {}
        for series_id, state in series_map.items():
            normalized_series = _text(series_id)
            if not normalized_series or not isinstance(state, Mapping):
                continue
            episode_ids = state.get("episode_ids")
            if not isinstance(episode_ids, list):
                continue
            normalized_ids = frozenset(
                episode_id
                for episode_id in (_text(raw_id) for raw_id in episode_ids)
                if episode_id
            )
            if normalized_ids:
                per_series[normalized_series] = normalized_ids
        if per_series:
            cycles[normalized_user] = per_series
    return cycles


class SeriesTrackingStore:
    """Load/save and mutate the per-user, per-series completion set + pointer.

    Every mutation rewrites the whole document under an asyncio lock,
    mirroring the album store's write discipline.
    """

    def __init__(self, backend: SeriesTrackingStoreBackend, *, storage_key: str) -> None:
        self._backend = backend
        self._storage_key = storage_key
        self._lock = asyncio.Lock()
        self._series: dict[str, dict[str, Any]] = {}
        self._restart_cycles: dict[str, dict[str, frozenset[str]]] = {}

    async def async_load(self) -> None:
        """Load the tracking document from storage into memory."""
        try:
            data = await self._backend.async_load()
        except Exception as err:  # pragma: no cover - HA storage boundary
            raise SeriesTrackingStoreError(
                f"Could not load series tracking storage: {err}"
            ) from err
        if not isinstance(data, Mapping) or data.get("schema_version") != SERIES_TRACKING_SCHEMA_VERSION:
            self._series = {}
            self._restart_cycles = {}
            return
        self._series = _normalized_series(data.get("series"))
        self._restart_cycles = _normalized_restart_cycles(data.get("restart_cycles"))

    def _ensure_keys(self, user_id: str, series_id: str, *, episode_id: str | None = None) -> None:
        """Validate identifiers the same way the album store validates ids."""
        normalized_user = _text(user_id)
        if not normalized_user:
            raise ValueError("User id is required")
        normalized_series = _text(series_id)
        if not normalized_series:
            raise ValueError("Series id is required")
        if episode_id is not None and not _text(episode_id):
            raise ValueError("Episode id is required")

    async def mark_complete(self, user_id: str, series_id: str, episode_id: str) -> None:
        """Mark an episode completed for the user; idempotent, pointer untouched."""
        self._ensure_keys(user_id, series_id, episode_id=episode_id)
        async with self._lock:
            entry = self._entry(user_id, series_id)
            normalized = _text(episode_id)
            assert normalized is not None
            if normalized in entry["completed_episode_ids"]:
                return
            entry["completed_episode_ids"].append(normalized)
            # B1: a playback hook never marks the record initialized -- only
            # history seeding / explicit restart do -- so a hook-created
            # shell can never block the one-time Jellyfin-history seed.
            entry["updated_at"] = time.time()
            await self._save()

    async def set_pointer(self, user_id: str, series_id: str, episode_id: str, *, order: Any = None) -> None:
        """Advance the resume pointer to the chronologically-furthest episode.

        ``order`` is the episode's ``(season, episode)`` position in the
        full ordered episode list. The pointer only moves strictly forward:
        a write without usable ordering evidence (missing/invalid/incomparable)
        never moves an established pointer, and a non-forward order never does
        either (B4).
        """
        self._ensure_keys(user_id, series_id, episode_id=episode_id)
        normalized = _text(episode_id)
        assert normalized is not None
        async with self._lock:
            entry = self._entry(user_id, series_id)
            new_order = _normalized_pointer_order(order)
            if new_order is None:
                # B4: no usable ordering evidence -> the pointer never moves.
                return
            if entry["pointer_order"] is not None and new_order <= entry["pointer_order"]:
                # Rewatch / non-forward write: the pointer never regresses.
                return
            entry["resume_pointer"] = normalized
            entry["pointer_order"] = new_order
            entry["updated_at"] = time.time()
            await self._save()

    async def reset_series(self, user_id: str, series_id: str) -> None:
        """Write an initialized-but-empty record for one user/series (BR1).

        The record keeps existing (empty completed set + null pointer) so a
        later lazy seed cannot reimport prior Jellyfin history.
        """
        self._ensure_keys(user_id, series_id)
        async with self._lock:
            normalized_user = _text(user_id)
            normalized_series = _text(series_id)
            assert normalized_user is not None and normalized_series is not None
            users = self._series.setdefault(normalized_series, {})
            # BR1: always write a fresh initialized-but-empty record, even
            # when prior state exists -- never keep stale progress.
            users[normalized_user] = {
                "completed_episode_ids": [],
                "resume_pointer": None,
                "pointer_order": None,
                "initialized": True,
                "updated_at": time.time(),
            }
            await self._save()

    async def seed_record(
        self,
        user_id: str,
        series_id: str,
        *,
        completed_episode_ids: Any,
        pointer_episode_id: Any = None,
        pointer_order: Any = None,
    ) -> None:
        """Bulk-write a one-time bootstrap record from Jellyfin UserData (BR3).

        Writes the completed set and the resume pointer in a single save.
        The initialization check is atomic under the mutation lock: an
        initialized-but-empty record (the BR1 reset) is never re-seeded
        from prior Jellyfin history, even when the caller's ``has_record``
        gate ran before a restart landed.
        """
        if pointer_episode_id is not None and _text(pointer_episode_id) is None:
            raise ValueError("Episode id is required")
        normalized_pointer = _text(pointer_episode_id)
        self._ensure_keys(user_id, series_id, episode_id=normalized_pointer)
        normalized_user = _text(user_id)
        normalized_series = _text(series_id)
        assert normalized_user is not None and normalized_series is not None
        async with self._lock:
            entry = self._entry(normalized_user, normalized_series)
            # B1: check-and-seed is atomic under the mutation lock -- an
            # initialized record (history-seeded or an explicit BR1 reset)
            # is never re-seeded, even when the caller's has_record gate
            # ran before a restart landed between gate and write.
            if entry.get("initialized") is True:
                return
            # B1: merge with any hook-recorded history -- seeding never
            # discards progress a playback hook already captured.
            completed: list[str] = []
            seen: set[str] = set()
            for raw_id in (
                *entry["completed_episode_ids"],
                *(completed_episode_ids or ()),
            ):
                episode = _text(raw_id)
                if episode and episode not in seen:
                    seen.add(episode)
                    completed.append(episode)
            entry["completed_episode_ids"] = completed
            # B4/B1: the seeded pointer never regresses an established one.
            new_order = _normalized_pointer_order(pointer_order)
            current_order = entry["pointer_order"]
            if current_order is None or (
                new_order is not None and new_order > current_order
            ):
                entry["resume_pointer"] = normalized_pointer
                entry["pointer_order"] = new_order
            entry["initialized"] = True
            entry["updated_at"] = time.time()
            await self._save()

    def _entry(self, user_id: str, series_id: str) -> dict[str, Any]:
        """Return the mutable entry for ``(series, user)``, creating it empty."""
        normalized_user = _text(user_id)
        normalized_series = _text(series_id)
        assert normalized_user is not None and normalized_series is not None
        users = self._series.setdefault(normalized_series, {})
        entry = users.get(normalized_user)
        if entry is None:
            entry = {
                "completed_episode_ids": [],
                "resume_pointer": None,
                "pointer_order": None,
                "updated_at": time.time(),
            }
            users[normalized_user] = entry
        return entry

    async def _save(self) -> None:
        """Persist the whole document under the lock."""
        series_payload: dict[str, dict[str, Any]] = {}
        for series_id, users in self._series.items():
            users_payload: dict[str, Any] = {}
            for user_id, entry in users.items():
                users_payload[user_id] = {
                    "completed_episode_ids": list(entry["completed_episode_ids"]),
                    "resume_pointer": entry["resume_pointer"],
                    "resume_pointer_order": list(entry["pointer_order"]) if entry["pointer_order"] else None,
                    "initialized": bool(entry.get("initialized", False)),
                    "updated_at": entry["updated_at"],
                }
            if users_payload:
                series_payload[series_id] = users_payload
        cycles_payload: dict[str, dict[str, Any]] = {}
        for user_id, series_map in self._restart_cycles.items():
            per_series_payload: dict[str, Any] = {}
            for series_id, episode_ids in series_map.items():
                per_series_payload[series_id] = {
                    "episode_ids": sorted(episode_ids),
                    "updated_at": time.time(),
                }
            if per_series_payload:
                cycles_payload[user_id] = per_series_payload
        await self._backend.async_save(
            {
                "schema_version": SERIES_TRACKING_SCHEMA_VERSION,
                "series": series_payload,
                "restart_cycles": cycles_payload,
            }
        )

    async def set_restart_cycle(
        self, user_id: str, series_id: str, episode_ids: Any
    ) -> None:
        """Persist the BR1 restart-cycle episode ids for ``(user, series)``.

        An empty ``episode_ids`` clears the entry. The cycle is isolated per
        user and series, independent of the player queue, so changing
        players or playing unrelated media can never clear or leak it (B2).
        No Jellyfin position is touched.
        """
        normalized_user = _text(user_id)
        normalized_series = _text(series_id)
        if not normalized_user or not normalized_series:
            raise ValueError("User id and series id are required")
        ids = frozenset(
            episode_id
            for episode_id in (_text(raw) for raw in episode_ids or ())
            if episode_id
        )
        async with self._lock:
            series_map = self._restart_cycles.setdefault(normalized_user, {})
            if ids:
                series_map[normalized_series] = ids
            else:
                series_map.pop(normalized_series, None)
                if not series_map:
                    self._restart_cycles.pop(normalized_user, None)
            await self._save()

    def restart_cycle_ids(self, user_id: str, series_id: str) -> frozenset[str]:
        """Return the persisted restart-cycle ids for ``(user, series)``."""
        users = self._restart_cycles.get(_text(user_id) or "", {})
        return users.get(_text(series_id) or "", frozenset())

    def find_restart_cycle_series(self, user_id: str, episode_id: str) -> str | None:
        """Return the series whose restart cycle for ``user_id`` holds ``episode_id``.

        Queue items do not carry the series id, so the play consumer uses
        this to locate the cycle an episode belongs to. Jellyfin episode ids
        are globally unique, so at most one cycle can match.
        """
        normalized_episode_id = _text(episode_id)
        if not normalized_episode_id:
            return None
        users = self._restart_cycles.get(_text(user_id) or "", {})
        for series_id, ids in users.items():
            if normalized_episode_id in ids:
                return series_id
        return None

    async def clear_restart_cycle(self, user_id: str, series_id: str) -> None:
        """Remove the persisted restart cycle for ``(user, series)``."""
        await self.set_restart_cycle(user_id, series_id, ())

    def completed_ids(self, user_id: str, series_id: str) -> frozenset[str]:
        """Return the completed episode ids for one user/series."""
        self._ensure_keys(user_id, series_id)
        users = self._series.get(_text(series_id) or "", {})
        entry = users.get(_text(user_id) or "")
        if entry is None:
            return frozenset()
        return frozenset(entry["completed_episode_ids"])

    def pointer(self, user_id: str, series_id: str) -> str | None:
        """Return the resume pointer episode id for one user/series, or None."""
        self._ensure_keys(user_id, series_id)
        users = self._series.get(_text(series_id) or "", {})
        entry = users.get(_text(user_id) or "")
        if entry is None:
            return None
        return entry["resume_pointer"]

    def has_record(self, user_id: str, series_id: str) -> bool:
        """Return whether an initialized record exists for ``(series, user)``.

        B1: only history-seeded / explicit-restart records count. A
        playback-hook-created shell (e.g. from an advancement completion or
        pointer write before any seed) stays uninitialized so the one-time
        Jellyfin-history seed can still run.
        """
        self._ensure_keys(user_id, series_id)
        users = self._series.get(_text(series_id) or "", {})
        entry = users.get(_text(user_id) or "")
        return bool(entry) and entry.get("initialized") is True


__all__ = [
    "SERIES_TRACKING_SCHEMA_VERSION",
    "SeriesTrackingStore",
    "SeriesTrackingStoreBackend",
    "SeriesTrackingStoreError",
]