"""RED/GREEN regression matrix (R1-R4 + G1-G8) for the album-queue-stall fix.

RED matrix (R1-R4) — written against the UNMODIFIED repo at HEAD 5de409d to
prove the two defects exist before the D1-D6 fix:

- The ``album_complete`` early return in ``_async_process_completion``
  (advancement.py:742-754) is gated only on ``not repeat_queue``. It returns
  BEFORE ``queue_client.async_next`` runs, so:
  * the store is never advanced (no history append, ``current_index`` left at
    the last track, ``completed_count`` not incrementing, ``current`` not
    cleared)  -- defect 2;
  * with ``repeat_item=True`` at the final position the finished item is
    stopped instead of replayed               -- defect 1.
- The album-complete side effects use the unsupported HA service names
  ``media_player.announce`` / ``media_player.stop`` instead of
  ``media_player.media_stop`` -- D5.  (The "Album complete" persistent
  notification was a debug leftover and has since been removed: album
  completion fires NO persistent notification.)

GREEN matrix (G1-G8) — written after the D1-D6 fix; must all PASS:

- G1 (a): regular song, complete album, items behind → ``async_next`` called,
  next item plays, album marked complete, no stop/notify, album ids not reset.
- G2 (a): inserted song, complete album, items behind → same explicit negatives.
- G3 (b): single-track album, that track is the final queue item → genuine
  exhaustion: ``media_stop`` exactly once, NO persistent notification,
  ``status=="album_complete"``, store bookkeeping intact.
- G4 (c): ``repeat_item=True`` at final position, album complete → finished
  item replays; ``upcoming_count`` unchanged; NO stop/notify; no reset.
- G5 (e): genuine exhaustion, album complete, no repeats → stop exactly
  once, NO persistent notification, ``status=="album_complete"``, full
  bookkeeping per R4.
- G6 (e): genuine exhaustion, album NOT complete → existing
  ``status=="queue_complete"`` fires; no stop, no "Album complete" notify.
- G7 (f): ``repeat_queue=True``, complete album, final position → store wraps,
  ``next_item`` == track 1, track 1 plays, ``reset_album`` called, NO
  stop/notify. F1: ``persistent_notification.create`` is NOT called with
  title "Album complete".
- G8: non-album smoke test — a track with no album membership completes and
  advances normally (no regression in the play-next path).
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

from tests.homeassistant.ha_stubs import (
    FakeHass,
    install_homeassistant_stubs,
)

install_homeassistant_stubs()

from custom_components.jellyfin_assist.advancement import (
    _async_process_completion,
)
from custom_components.jellyfin_assist.queue_store import NativeQueueStore
from custom_components.jellyfin_assist.runtime import JellyfinAssistRuntime

PLAYER = "media_player.test"
ALBUM_ID = "album-1"


def run(coro: Any) -> Any:
    # Run a coroutine on a fresh event loop (matches the sibling test file).
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# Helpers / fakes
# ---------------------------------------------------------------------------


class _MemoryBackend:
    """In-memory QueueStoreBackend; persists nothing beyond this process."""

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}

    async def async_load(self) -> dict[str, Any] | None:
        return dict(self._data)

    async def async_save(self, data: "Mapping[str, Any]") -> None:
        self._data = dict(data)


class _SpyQueueStore(NativeQueueStore):
    """Real store that records every ``async_next`` invocation and response.

    Using the REAL ``NativeQueueStore`` (not an ``AsyncMock``) keeps the
    authoritative advance semantics intact -- the point of the RED matrix is
    to observe whether ``async_next`` runs and what it returns.
    """

    def __init__(self, backend: _MemoryBackend, *, storage_key: str) -> None:
        super().__init__(backend, storage_key=storage_key)
        self.next_calls = 0
        self.last_next_response: dict[str, Any] | None = None

    async def async_next(self, player: str) -> dict[str, Any]:
        self.next_calls += 1
        response = await super().async_next(player)
        self.last_next_response = response
        return response


class _FakeAlbumStore:
    """In-memory album tracking store (same pattern as the sibling test)."""

    def __init__(self, completed: set[str] | None = None) -> None:
        self._completed: dict[str, set[str]] = {}
        if completed is not None:
            self._completed[ALBUM_ID] = set(completed)
        self.marked: list[tuple[str, str, str]] = []
        self.reset_called_with: list[tuple[str, str]] = []

    def completed_ids(self, user_id: str, album_id: str) -> frozenset[str]:
        return frozenset(self._completed.get(album_id, set()))

    async def mark_complete(self, user_id: str, album_id: str, item_id: str) -> None:
        self._completed.setdefault(album_id, set()).add(item_id)
        self.marked.append((user_id, album_id, item_id))

    async def reset_album(self, user_id: str, album_id: str) -> None:
        self._completed[album_id] = set()
        self.reset_called_with.append((user_id, album_id))


def _make_runtime(**overrides: Any) -> JellyfinAssistRuntime:
    base: dict[str, Any] = {
        "client": AsyncMock(),
        "catalog_manager": AsyncMock(),
        "connection_info": None,
        "user_id": "user-1",
        "playback_targets": (PLAYER,),
        "queue_client": None,
        "playback_sessions": {},
        "playback_write_locks": {},
        "pending_selection": None,
        "album_tracking_store": None,
        "queue_advancement_targets": (),
        "last_queue_advancement": None,
    }
    base.update(overrides)
    return JellyfinAssistRuntime(**base)


def _make_fake_hass() -> FakeHass:
    return FakeHass(Path("/tmp/test_root"))


def _make_client(finished_id: str, album_tracks: list[dict[str, Any]]) -> AsyncMock:
    """Fake Jellyfin client resolving the finished item and the album tracks."""
    client = AsyncMock()
    client.async_get_item = AsyncMock(
        return_value={
            "Id": finished_id,
            "Type": "Audio",
            "AlbumId": ALBUM_ID,
            "Album": "Test Album",
        }
    )
    client.async_get_items = AsyncMock(return_value={"Items": album_tracks})
    return client


def _album_tracks(*ids: str) -> list[dict[str, Any]]:
    return [{"Id": i, "Name": f"Track {i}"} for i in ids]


def _qitem(item_id: str) -> dict[str, Any]:
    return {"id": item_id, "name": f"Track {item_id}", "type": "Audio"}


def _seed_store(
    store: _SpyQueueStore,
    *,
    queue_items: list[dict[str, Any]],
    current_index: int,
    repeat_item: bool = False,
    repeat_queue: bool = False,
) -> None:
    """Seed a store's per-player state directly (deterministic queue setup)."""
    state: dict[str, Any] = {
        "queue": [dict(it) for it in queue_items],
        "current_index": current_index,
        "current": (
            dict(queue_items[current_index]) if current_index is not None else None
        ),
        "history": [],
        "last_completed": None,
        "repeat_item": repeat_item,
        "repeat_queue": repeat_queue,
    }
    store._data[PLAYER] = state
    store.loaded = True


def _make_states(item_id: str, title: str) -> tuple[Any, Any]:
    """old_state (playing ~100%) -> new_state (idle); enough for metadata completion."""
    old = SimpleNamespace(
        state="playing",
        last_changed=1000,
        attributes={
            "friendly_name": "Test Player",
            "media_title": title,
            "media_content_id": f"http://jellyfin.local/Audio/{item_id}",
            "media_duration": 200,
            "media_position": 200,
            "media_position_updated_at": 1000,
        },
    )
    new = SimpleNamespace(state="idle", last_changed=1001, attributes={})
    return old, new


def _service_calls(hass: FakeHass, domain: str, service: str) -> list[dict[str, Any]]:
    return [c for c in hass.services.calls if c["domain"] == domain and c["service"] == service]


def _album_complete_payload(
    store: _SpyQueueStore,
) -> dict[str, Any]:
    """The store's own authoritative ``async_get`` payload (the completion signal)."""
    return run(store.async_get(PLAYER))["content"]


# ---------------------------------------------------------------------------
# R1: regular song from a complete album, one item behind
# ---------------------------------------------------------------------------


class TestR1RegularOneBehind:
    """R1: a regular (non-repeat) song finishing with one item behind it must
    advance the queue. Today the early return suppresses ``async_next``."""

    def test_async_next_is_called(self) -> None:
        completed_pre = {"t2"}  # t2 done earlier; t1 is the last to finish
        store = _FakeAlbumStore(completed=completed_pre)
        store_client = _SpyQueueStore(_MemoryBackend(), storage_key="jma_queue")
        _seed_store(
            store_client,
            queue_items=[_qitem("t1"), _qitem("t2")],
            current_index=0,  # t1 current, t2 upcoming -> one item behind
        )
        runtime = _make_runtime(
            album_tracking_store=store,
            queue_client=store_client,
            client=_make_client("t1", _album_tracks("t1", "t2")),
        )
        hass = _make_fake_hass()
        old, new = _make_states("t1", "Track t1")

        run(
            _async_process_completion(
                hass, runtime, player=PLAYER, old_state=old, new_state=new
            )
        )

        # The fix requires ``async_next`` to ALWAYS run. Today it does not.
        assert store_client.next_calls >= 1, (
            "async_next was not called; the album_complete early return "
            "suppressed queue advancement"
        )


# ---------------------------------------------------------------------------
# R2: inserted song from a complete album, two items behind
# ---------------------------------------------------------------------------


class TestR2InsertedTwoBehind:
    """R2: a song finishing with two items behind it (inserted ahead) must
    advance the queue. Same suppression as R1."""

    def test_async_next_is_called(self) -> None:
        completed_pre = {"t2", "t3"}  # t2+t3 done earlier; t1 is the last
        store = _FakeAlbumStore(completed=completed_pre)
        store_client = _SpyQueueStore(_MemoryBackend(), storage_key="jma_queue")
        _seed_store(
            store_client,
            queue_items=[_qitem("t1"), _qitem("t2"), _qitem("t3")],
            current_index=0,  # t1 current, t2+t3 upcoming -> two items behind
        )
        runtime = _make_runtime(
            album_tracking_store=store,
            queue_client=store_client,
            client=_make_client("t1", _album_tracks("t1", "t2", "t3")),
        )
        hass = _make_fake_hass()
        old, new = _make_states("t1", "Track t1")

        run(
            _async_process_completion(
                hass, runtime, player=PLAYER, old_state=old, new_state=new
            )
        )

        assert store_client.next_calls >= 1, (
            "async_next was not called; the album_complete early return "
            "suppressed queue advancement"
        )


# ---------------------------------------------------------------------------
# R3 (defect 1): repeat_item at the final position must replay, not stop
# ---------------------------------------------------------------------------


class TestR3RepeatItemFinalPosition:
    """R3: with ``repeat_item=True`` at the final queue position and a complete
    album, the finished item must be replayed (``async_next`` re-sets
    ``current`` to the finished item) and the player must NOT be stopped.

    Today the early return both suppresses ``async_next`` and stops the player
    via the invalid ``media_player.stop`` service.
    """

    def test_finished_item_replays_and_no_stop(self) -> None:
        completed_pre = {"t1"}  # t1 done earlier; t2 (final position) is last
        store = _FakeAlbumStore(completed=completed_pre)
        store_client = _SpyQueueStore(_MemoryBackend(), storage_key="jma_queue")
        _seed_store(
            store_client,
            queue_items=[_qitem("t1"), _qitem("t2")],
            current_index=1,  # t2 is the finished item at the final position
            repeat_item=True,
            repeat_queue=False,
        )
        runtime = _make_runtime(
            album_tracking_store=store,
            queue_client=store_client,
            client=_make_client("t2", _album_tracks("t1", "t2")),
        )
        hass = _make_fake_hass()
        old, new = _make_states("t2", "Track t2")

        run(
            _async_process_completion(
                hass, runtime, player=PLAYER, old_state=old, new_state=new
            )
        )

        # (a) async_next must run and, under repeat_item, re-set ``current``
        # to the finished item (queue_store.py:369-370) so it plays again.
        assert store_client.next_calls >= 1, (
            "async_next was not called; the album_complete early return "
            "suppressed the repeat-item replay"
        )
        next_response = store_client.last_next_response
        assert next_response is not None
        next_content = next_response["content"]
        assert next_content["current"] is not None and (
            next_content["current"]["id"] == "t2"
        ), (
            f"async_next did not re-set current to the finished item 't2'; "
            f"got current={next_content['current']!r}"
        )

        # (b) The player must NOT be stopped (it loops the item).
        stop_calls = _service_calls(hass, "media_player", "stop")
        assert stop_calls == [], (
            "media_player.stop was called; repeat_item should replay, not stop"
        )


# ---------------------------------------------------------------------------
# R4 (defect 2 + D5): genuine exhaustion must do store bookkeeping + D5 actions
# ---------------------------------------------------------------------------


class TestR4GenuineExhaustion:
    """R4: a complete album finishing at a genuine queue exhaustion (no
    repeats) must let the store do its bookkeeping AND fire the supported
    stop -- ``media_player.media_stop`` -- and must NOT create a persistent
    notification (the "Album complete" notification was a debug leftover,
    removed) nor use the invalid ``media_player.announce`` /
    ``media_player.stop`` names.

    Today the early return bypasses the store (``current``/``current_index``
    unchanged, ``completed_count`` not incremented) and uses the invalid
    service names.
    """

    def test_store_bookkeeping_and_d5_actions(self) -> None:
        completed_pre = set()  # single-track album; t1 is the only/last track
        store = _FakeAlbumStore(completed=completed_pre)
        store_client = _SpyQueueStore(_MemoryBackend(), storage_key="jma_queue")
        _seed_store(
            store_client,
            queue_items=[_qitem("t1")],
            current_index=0,  # t1 current at the final position
            repeat_item=False,
            repeat_queue=False,
        )
        runtime = _make_runtime(
            album_tracking_store=store,
            queue_client=store_client,
            client=_make_client("t1", _album_tracks("t1")),
        )
        hass = _make_fake_hass()
        old, new = _make_states("t1", "Track t1")

        run(
            _async_process_completion(
                hass, runtime, player=PLAYER, old_state=old, new_state=new
            )
        )

        payload = _album_complete_payload(store_client)

        # Store bookkeeping after the run (the authoritative exhaustion signal).
        assert payload["current"] is None, (
            f"store 'current' not cleared on genuine exhaustion; "
            f"got {payload['current']!r}"
        )
        assert payload["current_index"] is None, (
            f"store 'current_index' not cleared; got {payload['current_index']!r}"
        )
        assert payload["completed_count"] == 1, (
            f"completed_count not incremented; got {payload['completed_count']!r}"
        )
        assert payload["upcoming_count"] == 0, (
            f"upcoming_count expected 0; got {payload['upcoming_count']!r}"
        )

        # Album completion must NOT create a persistent notification (the
        # "Album complete" debug leftover was removed).
        notify_calls = _service_calls(hass, "persistent_notification", "create")
        assert notify_calls == [], (
            "album completion created a persistent notification; it was "
            f"removed as a debug leftover; got {notify_calls!r}"
        )
        stop_calls = _service_calls(hass, "media_player", "media_stop")
        assert len(stop_calls) >= 1, (
            "media_player.media_stop (the supported stop) was not called"
        )

        # The invalid legacy service names must NOT be used.
        announce_calls = _service_calls(hass, "media_player", "announce")
        assert announce_calls == [], (
            "media_player.announce (invalid) was called; album completion "
            "fires no notification and no announce"
        )
        legacy_stop_calls = _service_calls(hass, "media_player", "stop")
        assert legacy_stop_calls == [], (
            "media_player.stop (invalid) was called; use media_player.media_stop"
        )


# ---------------------------------------------------------------------------
# G1-G8: GREEN matrix — must all PASS after the D1-D6 fix
# ---------------------------------------------------------------------------


class TestG1RegularOneBehind:
    """G1: a regular (non-repeat) song finishing with one item behind it must
    advance the queue; the album is marked complete; NO stop/notify; album
    ids NOT reset (sticky progress preserved, D6)."""

    def test_advance_no_stop_no_notify_ids_intact(self) -> None:
        completed_pre = {"t2"}  # t2 done earlier; t1 is the last to finish
        store = _FakeAlbumStore(completed=completed_pre)
        store_client = _SpyQueueStore(_MemoryBackend(), storage_key="jma_queue")
        _seed_store(
            store_client,
            queue_items=[_qitem("t1"), _qitem("t2")],
            current_index=0,
        )
        runtime = _make_runtime(
            album_tracking_store=store,
            queue_client=store_client,
            client=_make_client("t1", _album_tracks("t1", "t2")),
        )
        hass = _make_fake_hass()
        old, new = _make_states("t1", "Track t1")
        play = AsyncMock(return_value={"success": True})

        with patch(
            "custom_components.jellyfin_assist.advancement.async_play_item",
            new=play,
        ):
            run(
                _async_process_completion(
                    hass, runtime, player=PLAYER, old_state=old, new_state=new
                )
            )

        # Queue advanced to t2; t2 plays.
        assert store_client.next_calls >= 1
        assert runtime.last_queue_advancement["status"] == "playing_next"
        assert play.await_count == 1

        # t1 was marked complete (album now fully complete).
        ids = store.completed_ids("user-1", ALBUM_ID)
        assert sorted(ids) == ["t1", "t2"]

        # NO reset (sticky progress, D6).
        assert store.reset_called_with == []

        # NO stop, NO notify.
        assert _service_calls(hass, "media_player", "media_stop") == []
        assert _service_calls(hass, "persistent_notification", "create") == []


class TestG2InsertedTwoBehind:
    """G2: a song finishing with two items behind it (inserted ahead) must
    advance the queue; same explicit negatives as G1."""

    def test_advance_no_stop_no_notify_ids_intact(self) -> None:
        completed_pre = {"t2", "t3"}  # t2+t3 done earlier; t1 is the last
        store = _FakeAlbumStore(completed=completed_pre)
        store_client = _SpyQueueStore(_MemoryBackend(), storage_key="jma_queue")
        _seed_store(
            store_client,
            queue_items=[_qitem("t1"), _qitem("t2"), _qitem("t3")],
            current_index=0,
        )
        runtime = _make_runtime(
            album_tracking_store=store,
            queue_client=store_client,
            client=_make_client("t1", _album_tracks("t1", "t2", "t3")),
        )
        hass = _make_fake_hass()
        old, new = _make_states("t1", "Track t1")
        play = AsyncMock(return_value={"success": True})

        with patch(
            "custom_components.jellyfin_assist.advancement.async_play_item",
            new=play,
        ):
            run(
                _async_process_completion(
                    hass, runtime, player=PLAYER, old_state=old, new_state=new
                )
            )

        # Queue advanced to t2; t2 plays.
        assert store_client.next_calls >= 1
        assert runtime.last_queue_advancement["status"] == "playing_next"
        assert play.await_count == 1

        # t1 was marked complete (album now fully complete).
        ids = store.completed_ids("user-1", ALBUM_ID)
        assert sorted(ids) == ["t1", "t2", "t3"]

        # NO reset (sticky progress, D6).
        assert store.reset_called_with == []

        # NO stop, NO notify.
        assert _service_calls(hass, "media_player", "media_stop") == []
        assert _service_calls(hass, "persistent_notification", "create") == []


class TestG3SingleTrackFinal:
    """G3: a single-track album where that track is the final queue item
    (the only item) must fire genuine exhaustion: ``media_stop`` exactly
    once, NO persistent notification, ``status=="album_complete"``, store
    bookkeeping intact, and album ids NOT reset (D6)."""

    def test_exhaustion_stop_no_notify_status_bookkeeping(self) -> None:
        completed_pre = set()  # single-track album; t1 is the only/last track
        store = _FakeAlbumStore(completed=completed_pre)
        store_client = _SpyQueueStore(_MemoryBackend(), storage_key="jma_queue")
        _seed_store(
            store_client,
            queue_items=[_qitem("t1")],
            current_index=0,
        )
        runtime = _make_runtime(
            album_tracking_store=store,
            queue_client=store_client,
            client=_make_client("t1", _album_tracks("t1")),
        )
        hass = _make_fake_hass()
        old, new = _make_states("t1", "Track t1")

        run(
            _async_process_completion(
                hass, runtime, player=PLAYER, old_state=old, new_state=new
            )
        )

        # Genuine exhaustion: status is album_complete (NOT queue_complete).
        assert runtime.last_queue_advancement["status"] == "album_complete"

        # Store bookkeeping (authoritative exhaustion signal).
        payload = _album_complete_payload(store_client)
        assert payload["current"] is None
        assert payload["current_index"] is None
        assert payload["completed_count"] == 1
        assert payload["upcoming_count"] == 0

        # Exactly one stop; NO persistent notification.
        stop_calls = _service_calls(hass, "media_player", "media_stop")
        assert len(stop_calls) == 1
        assert stop_calls[0]["data"]["entity_id"] == PLAYER

        notify_calls = _service_calls(hass, "persistent_notification", "create")
        assert notify_calls == [], (
            "album completion created a persistent notification; it was "
            f"removed as a debug leftover; got {notify_calls!r}"
        )

        # Invalid legacy names must NOT be used.
        assert _service_calls(hass, "media_player", "stop") == []
        assert _service_calls(hass, "media_player", "announce") == []

        # Album ids NOT reset (sticky progress, D6).
        ids = store.completed_ids("user-1", ALBUM_ID)
        assert sorted(ids) == ["t1"]
        assert store.reset_called_with == []


class TestG4RepeatItemReplays:
    """G4: ``repeat_item=True`` at the final position with a complete album
    must replay the finished item; ``upcoming_count`` unchanged; NO
    stop/notify; album ids NOT reset (D3)."""

    def test_repeat_item_replays_no_stop_no_notify(self) -> None:
        completed_pre = {"t1"}  # t1 done earlier; t2 (final position) is last
        store = _FakeAlbumStore(completed=completed_pre)
        store_client = _SpyQueueStore(_MemoryBackend(), storage_key="jma_queue")
        _seed_store(
            store_client,
            queue_items=[_qitem("t1"), _qitem("t2")],
            current_index=1,  # t2 is the finished item at the final position
            repeat_item=True,
        )
        runtime = _make_runtime(
            album_tracking_store=store,
            queue_client=store_client,
            client=_make_client("t2", _album_tracks("t1", "t2")),
        )
        hass = _make_fake_hass()
        old, new = _make_states("t2", "Track t2")
        play = AsyncMock(return_value={"success": True})

        with patch(
            "custom_components.jellyfin_assist.advancement.async_play_item",
            new=play,
        ):
            run(
                _async_process_completion(
                    hass, runtime, player=PLAYER, old_state=old, new_state=new
                )
            )

        # The finished item IS replayed: ``async_next``'s repeat branch
        # re-sets ``current`` to t2 and returns ``repeat_item: true``, so
        # this is NOT genuine queue exhaustion and the play-next path fires.
        assert store_client.next_calls >= 1
        assert runtime.last_queue_advancement["status"] == "playing_next"
        assert play.await_count == 1

        # ``upcoming_count`` unchanged: ``repeat_item`` keeps the index put
        # at the finished item (t2, index 1), so nothing is upcoming.
        payload = _album_complete_payload(store_client)
        assert payload["upcoming_count"] == 0

        # NO stop, NO notify.
        assert _service_calls(hass, "media_player", "media_stop") == []
        assert _service_calls(hass, "media_player", "stop") == []
        assert _service_calls(hass, "persistent_notification", "create") == []

        # Album ids NOT reset (sticky progress, D6).
        ids = store.completed_ids("user-1", ALBUM_ID)
        assert sorted(ids) == ["t1", "t2"]
        assert store.reset_called_with == []


class TestG5TrueExhaustionCompleteAlbum:
    """G5: genuine exhaustion with a complete album and no repeats must fire
    ``media_stop`` exactly once and NO persistent notification,
    ``status=="album_complete"``, full bookkeeping per R4, and album ids NOT
    reset (D6)."""

    def test_exhaustion_complete_album_stop_once_no_notify(self) -> None:
        completed_pre = {"t1"}  # t1 done earlier; t2 (final) is last
        store = _FakeAlbumStore(completed=completed_pre)
        store_client = _SpyQueueStore(_MemoryBackend(), storage_key="jma_queue")
        _seed_store(
            store_client,
            queue_items=[_qitem("t1"), _qitem("t2")],
            current_index=1,  # t2 is the finished item at the final position
        )
        runtime = _make_runtime(
            album_tracking_store=store,
            queue_client=store_client,
            client=_make_client("t2", _album_tracks("t1", "t2")),
        )
        hass = _make_fake_hass()
        old, new = _make_states("t2", "Track t2")

        run(
            _async_process_completion(
                hass, runtime, player=PLAYER, old_state=old, new_state=new
            )
        )

        # Genuine exhaustion: status is album_complete.
        assert runtime.last_queue_advancement["status"] == "album_complete"

        # Store bookkeeping.
        payload = _album_complete_payload(store_client)
        assert payload["current"] is None
        assert payload["current_index"] is None
        assert payload["completed_count"] == 1  # t2 appended by async_next
        assert payload["upcoming_count"] == 0

        # Exactly one stop; NO persistent notification.
        stop_calls = _service_calls(hass, "media_player", "media_stop")
        assert len(stop_calls) == 1
        notify_calls = _service_calls(hass, "persistent_notification", "create")
        assert notify_calls == [], (
            "album completion created a persistent notification; it was "
            f"removed as a debug leftover; got {notify_calls!r}"
        )

        # Invalid legacy names must NOT be used.
        assert _service_calls(hass, "media_player", "stop") == []
        assert _service_calls(hass, "media_player", "announce") == []

        # Album ids NOT reset (sticky progress, D6).
        ids = store.completed_ids("user-1", ALBUM_ID)
        assert sorted(ids) == ["t1", "t2"]
        assert store.reset_called_with == []


class TestG6ExhaustionAlbumNotComplete:
    """G6: genuine exhaustion with an album NOT complete must fire the
    existing ``status=="queue_complete"`` branch; NO stop, NO "Album
    complete" notify (D2)."""

    def test_exhaustion_incomplete_album_queue_complete(self) -> None:
        # Album has 3 tracks (t1, t2, t3); only t1 is done, t2 is finishing.
        completed_pre = {"t1"}
        store = _FakeAlbumStore(completed=completed_pre)
        store_client = _SpyQueueStore(_MemoryBackend(), storage_key="jma_queue")
        _seed_store(
            store_client,
            queue_items=[_qitem("t1"), _qitem("t2")],
            current_index=1,  # t2 is the finished item at the final position
        )
        runtime = _make_runtime(
            album_tracking_store=store,
            queue_client=store_client,
            # Album has 3 tracks; t3 is missing → album NOT complete.
            client=_make_client("t2", _album_tracks("t1", "t2", "t3")),
        )
        hass = _make_fake_hass()
        old, new = _make_states("t2", "Track t2")

        run(
            _async_process_completion(
                hass, runtime, player=PLAYER, old_state=old, new_state=new
            )
        )

        # Genuine exhaustion, but album NOT complete → queue_complete fires.
        assert runtime.last_queue_advancement["status"] == "queue_complete"

        # Store bookkeeping.
        payload = _album_complete_payload(store_client)
        assert payload["current"] is None
        assert payload["current_index"] is None
        assert payload["completed_count"] == 1  # t2 appended by async_next
        assert payload["upcoming_count"] == 0

        # NO stop, NO "Album complete" notify.
        assert _service_calls(hass, "media_player", "media_stop") == []
        notify_calls = _service_calls(hass, "persistent_notification", "create")
        album_notifies = [
            c for c in notify_calls if c["data"].get("title") == "Album complete"
        ]
        assert album_notifies == []

        # Invalid legacy names must NOT be used.
        assert _service_calls(hass, "media_player", "stop") == []
        assert _service_calls(hass, "media_player", "announce") == []


class TestG7RepeatQueueWraps:
    """G7: ``repeat_queue=True`` with a complete album at the final position
    must let the store wrap to track 1, play track 1, call ``reset_album``,
    and fire NO stop/notify.

    F1 (explicit negative): ``persistent_notification.create`` is NOT called
    with title "Album complete"""

    def test_repeat_queue_wraps_track1_plays_no_notify(self) -> None:
        completed_pre = {"t1"}  # t1 done earlier; t2 (final) is last
        store = _FakeAlbumStore(completed=completed_pre)
        store_client = _SpyQueueStore(_MemoryBackend(), storage_key="jma_queue")
        _seed_store(
            store_client,
            queue_items=[_qitem("t1"), _qitem("t2")],
            current_index=1,  # t2 is the finished item at the final position
            repeat_queue=True,
        )
        runtime = _make_runtime(
            album_tracking_store=store,
            queue_client=store_client,
            client=_make_client("t2", _album_tracks("t1", "t2")),
        )
        hass = _make_fake_hass()
        old, new = _make_states("t2", "Track t2")
        play = AsyncMock(return_value={"success": True})

        with patch(
            "custom_components.jellyfin_assist.advancement.async_play_item",
            new=play,
        ):
            run(
                _async_process_completion(
                    hass, runtime, player=PLAYER, old_state=old, new_state=new
                )
            )

        # Store wrapped to track 1; t1 plays.
        assert store_client.next_calls >= 1
        assert runtime.last_queue_advancement["status"] == "playing_next"
        assert play.await_count == 1

        # reset_album was called (the detector resets tracking for the wrap).
        assert store.reset_called_with == [("user-1", ALBUM_ID)]

        # NO stop.
        assert _service_calls(hass, "media_player", "media_stop") == []
        assert _service_calls(hass, "media_player", "stop") == []

        # F1: NO "Album complete" notification.
        notify_calls = _service_calls(hass, "persistent_notification", "create")
        album_notifies = [
            c for c in notify_calls if c["data"].get("title") == "Album complete"
        ]
        assert album_notifies == [], (
            "F1: persistent_notification.create with title 'Album complete' "
            "must NOT fire when repeat_queue=True wraps the queue"
        )


class TestG8NonAlbumSmoke:
    """G8: a track with no album membership (no album_tracking_store) completes
    and advances normally — no regression in the play-next path."""

    def test_non_album_advances_normally(self) -> None:
        store_client = _SpyQueueStore(_MemoryBackend(), storage_key="jma_queue")
        _seed_store(
            store_client,
            queue_items=[_qitem("t1"), _qitem("t2")],
            current_index=0,
        )
        # No album tracking store → album detection is skipped.
        runtime = _make_runtime(
            album_tracking_store=None,
            queue_client=store_client,
            client=AsyncMock(),  # not used (no album membership)
        )
        hass = _make_fake_hass()
        old, new = _make_states("t1", "Track t1")
        play = AsyncMock(return_value={"success": True})

        with patch(
            "custom_components.jellyfin_assist.advancement.async_play_item",
            new=play,
        ):
            run(
                _async_process_completion(
                    hass, runtime, player=PLAYER, old_state=old, new_state=new
                )
            )

        # Queue advanced to t2; t2 plays.
        assert store_client.next_calls >= 1
        assert runtime.last_queue_advancement["status"] == "playing_next"
        assert play.await_count == 1

        # NO stop, NO notify.
        assert _service_calls(hass, "media_player", "media_stop") == []
        assert _service_calls(hass, "persistent_notification", "create") == []
        assert _service_calls(hass, "media_player", "stop") == []
        assert _service_calls(hass, "media_player", "announce") == []
