"""Runtime data owned by one Jellyfin Media Assistant config entry."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .album_tracking_store import AlbumTrackingStore
from .api import JellyfinApiClient, JellyfinConnectionInfo
from .playlist_tracking_store import PlaylistTrackingStore
from .queue_store import NativeQueueStore
from .search import CatalogManager
from .series_tracking_store import SeriesTrackingStore

if TYPE_CHECKING:
    from collections.abc import Callable

    from .voice_sentences import VoiceSentenceState

_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class JellyfinAssistRuntime:
    """Objects kept alive for the lifetime of one loaded config entry."""

    client: JellyfinApiClient
    catalog_manager: CatalogManager
    connection_info: JellyfinConnectionInfo | None
    entry_id: str = ""
    user_id: str = ""
    startup_used_offline_cache: bool = False
    default_media_player: str | None = None
    playback_targets: tuple[str, ...] = ()
    queue_client: NativeQueueStore | None = None
    queue_storage_key: str | None = None
    album_tracking_store: AlbumTrackingStore | None = None
    playlist_tracking_store: PlaylistTrackingStore | None = None
    # Per-user, per-series episode-completion set + resume pointer (Stage 3,
    # design 2026-12-23-jma-tv-movie-tracking). ``None`` until the store is
    # wired at setup; hooks in advancement/orchestration no-op when absent.
    series_tracking_store: SeriesTrackingStore | None = None

    # Stage 3 (BR1/§2.4): episode IDs queued by the most recent
    # ``restart_series`` cycle, plus the series they belong to. While the
    # restart queue is the active queue, ``async_play_item`` forces
    # start-ticks 0 for cycle IDs that have no evidence of genuine
    # new-cycle progress (queue advancement plays them without an explicit
    # ticks argument, and ``async_prepare_playback_item`` refetches
    # UserData, so without this forcing a restarted episode would seek back
    # to a stale Jellyfin position). The cycle is per (user, series),
    # independent of the player queue -- changing players or playing
    # unrelated media never invalidates it; the durable copy lives in the
    # series tracking store and survives an HA restart (B2).
    restart_cycle_episode_ids: frozenset[str] = frozenset()
    restart_cycle_series_id: str | None = None
    # Set by the play/resume playlist wiring (card 3) to the playlist id
    # whose tracks are currently loaded in the queue, so the completion hook
    # can mark a completed track against that playlist. ``None`` means no
    # playlist is queued (album/native queue path) — the playlist store is
    # then never touched, keeping the album flow byte-for-byte unchanged.
    queued_playlist_id: str | None = None
    pending_media_request: dict[str, Any] | None = None
    pending_selection: dict[str, Any] | None = None
    last_player_resolution: dict[str, Any] | None = None
    queue_advancement_targets: tuple[str, ...] = ()
    last_queue_advancement: dict[str, Any] | None = None
    playback_sessions: dict[str, dict[str, Any]] = field(default_factory=dict)
    playback_write_locks: dict[str, asyncio.Lock] = field(default_factory=dict)
    voice_sentence_provisioning: "VoiceSentenceState | None" = None
    # Handle returned by ``homeassistant.helpers.llm.async_register_api`` when
    # the optional read-only AI discovery tools (``jma.discover``) are
    # registered for this entry. Calling it unregisters the API. ``None``
    # means AI tools are not registered (the default, opt-in state). Consumed
    # on teardown / by later cards (D10).
    ai_tools_unregister: "Callable[[], None] | None" = None
    # Recursion guard (D2): context ids currently inside an AI recovery hook.
    # A recovery in flight for a given context id refuses a second recovery
    # on that same id (exactly-once, no recursion). Added before recovery and
    # removed in a ``finally`` block. Empty in the AI-off path.
    ai_recovery_in_flight: set[str] = field(default_factory=set)
    _config_entry: "Any | None" = field(default=None, repr=False)
    _hass: "Any | None" = field(default=None, repr=False)

    def async_bind_entry(self, config_entry: Any, hass: Any) -> None:
        """Bind the owning config entry and HomeAssistant core.

        Stored on the runtime so the re-auth trigger below can reference
        ``ConfigEntry.async_start_reauth`` without the advancement module
        reaching for the HA core directly.
        """

        self._config_entry = config_entry
        self._hass = hass

    async def async_trigger_reauth(self) -> None:
        """Start the config-entry re-authentication flow.

        Called when progress lacks valid user authentication. Home Assistant
        schedules an interactive flow; this does not synchronously mint or
        replace a token. Failures here must not interrupt playback.
        """

        entry = self._config_entry
        if entry is None:
            _LOGGER.warning(
                "No config entry bound; cannot trigger reauth for entry %s",
                self.entry_id,
            )
            return
        try:
            entry.async_start_reauth(self._hass)
        except Exception:  # noqa: BLE001 - best-effort trigger, never raise into the sync loop
            _LOGGER.warning(
                "Could not start re-authentication for %s; skipping",
                getattr(entry, "entry_id", "<unknown>"),
                exc_info=True,
            )


__all__ = ["JellyfinAssistRuntime"]
