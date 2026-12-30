"""Cloud polling and serialized device actions with post-command confirmation."""
import asyncio
from datetime import timedelta
import logging
from time import monotonic

from homeassistant.core import HassJob, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .cloud import AuthenticationError, ProbeError
from .listener import ListenerTransportError, state_reader
from .listener_stats import ListenerStats
from .selection import selected_device_ids
from .states import merge_states

POLL = timedelta(seconds=60)
RESYNC = timedelta(minutes=15)
FAST_RETRY = 5
FAST_COOLDOWN = 300
IDLE_LIMIT = POLL.total_seconds() / 2
_LOGGER = logging.getLogger(__name__)


class FibaroCoordinator(DataUpdateCoordinator):
    def __init__(self, hass, entry, connection):
        super().__init__(hass, _LOGGER, name='FIBARO / Yubii Cloud',
                         update_interval=POLL, config_entry=entry)
        self.connection = connection
        self.entry = entry
        self._cancel_confirmation = None
        self._listener_task = None
        self._snapshot_version = 0
        self.listener_stats = ListenerStats()
        self._stopped = False
        self._snapshot_job = None
        entry.async_on_unload(hass.async_add_shutdown_job(HassJob(self.async_shutdown)))

    @property
    def stopping(self):
        return self._stopped or self.hass.is_stopping

    @callback
    def _schedule_refresh(self):
        # A refresh already in progress may finish after shutdown.
        if not self.stopping:
            super()._schedule_refresh()

    async def _async_refresh(self, *args, **kwargs):
        """Observe only HA's scheduled live resyncs, excluding command refreshes."""
        if kwargs.get("scheduled") and self.update_interval == RESYNC and not self.stopping:
            self.listener_stats.resync_started()
        await super()._async_refresh(*args, **kwargs)

    @callback
    def async_update_listeners(self):
        if not self.stopping:
            super().async_update_listeners()

    @callback
    def _async_refresh_finished(self):
        """Observe the schedule HA is about to publish, including failed snapshots."""
        if self.stopping:
            return
        super()._async_refresh_finished()
        self.listener_stats.refresh_finished(
            self.active_update_method if self.last_update_success else "unavailable",
            self.last_exception,
        )

    @property
    def active_update_method(self):
        """The active schedule, independent of individual command snapshots."""
        return "live" if self.update_interval == RESYNC else "fallback_polling"

    def start_listener(self):
        """One config entry per hub serial, one task per entry."""
        if self._listener_task is None and not self.stopping:
            self._listener_task = self.entry.async_create_background_task(
                self.hass, self._listen(), "Fibaro state updates"
            )

    async def _listen(self):
        delay = 60
        fast_pending = False
        fast_allowed_at = 0
        stats = self.listener_stats
        while not self.stopping:
            if not self.last_update_success:
                fast_pending = False
                if isinstance(self.last_exception, ConfigEntryAuthFailed):
                    return
                await asyncio.sleep(60)
                continue
            fast_attempt = fast_pending
            fast_pending = False
            if fast_attempt:
                stats.fast_reconnect_attempts += 1
                fast_allowed_at = monotonic() + FAST_COOLDOWN
            healthy = False
            try:
                stats.connecting()
                async with state_reader(self.hass, self.connection) as reader:
                    if self.stopping:
                        return
                    last, _ = await self.listener_stats.observe_read(reader, 0)
                    if self.stopping:
                        return
                    # Close the gap between the first snapshot and cursor acquisition.
                    self.update_interval = RESYNC
                    await self.async_refresh()
                    if fast_attempt:
                        if self.last_update_success and self.update_interval == RESYNC:
                            stats.fast_reconnect_successes += 1
                        else:
                            stats.fast_reconnect_failures += 1
                        fast_attempt = False
                    fast_empty = 0
                    idle_since = 0
                    interval = 1
                    while not self.stopping and self.last_update_success and self.update_interval == RESYNC:
                        start = monotonic()
                        new = await self._receive(reader, last)
                        elapsed = monotonic() - start
                        stats.responses += 1
                        # read_batch rejects repeated cursors with any content.
                        if new == last and elapsed < 1:
                            stats.fast_empty += 1
                            fast_empty += 1
                            if fast_empty == 1:
                                idle_since = start
                            if fast_empty >= 3:
                                if fast_empty == 3:
                                    stats.cursor_stalls_avoided += 1
                                if start + elapsed - idle_since >= POLL.total_seconds():
                                    raise ProbeError("State cursor stalled.", reason="cursor_stalled")
                                interval = min(interval * 2, IDLE_LIMIT)
                                stats.adaptive_idle_count += 1
                        else:
                            fast_empty = 0
                            interval = 1
                            healthy = True
                            delay = 60
                        last = new
                        await asyncio.sleep(max(0, interval - elapsed))
            except Exception as exc:  # noqa: BLE001 - isolate optional listener failures
                if self.stopping:
                    return
                # A rejected optional endpoint alone must never trigger reauth.
                # Snapshot auth owns renewal. Do not log exception details.
                if fast_attempt:
                    stats.fast_reconnect_failures += 1
                fast_pending = (
                    healthy
                    and self.last_update_success
                    and self.update_interval == RESYNC
                    and isinstance(exc, ListenerTransportError)
                    and exc.error_type == "SocketTimeoutError"
                    and monotonic() >= fast_allowed_at
                )
                reason = stats.interrupted(exc, FAST_RETRY if fast_pending else delay)
                _LOGGER.debug("State listener interrupted (%s)", reason)
            if self.stopping:
                return
            if self.update_interval != POLL:
                self.update_interval = POLL
                if self.last_update_success:
                    await self.async_refresh()
            if self.stopping:
                return
            if fast_pending and not self.last_update_success:
                fast_pending = False
                stats.revise_retry(delay)
            wait = FAST_RETRY if fast_pending else delay
            _LOGGER.debug("State listener retry in %s s", wait)
            stats.retry_delay = wait
            try:
                await asyncio.sleep(wait)
            finally:
                stats.retry_delay = 0
            if not fast_pending:
                delay = min(delay * 2, 900)

    async def _receive(self, reader, last):
        version = self._snapshot_version
        new, updates = await self.listener_stats.observe_read(reader, last)
        if self.stopping or not self.last_update_success or not updates:
            return new
        if version != self._snapshot_version or version % 2:
            # Odd versions denote a snapshot in flight. Never replay a stale
            # change over a newer command confirmation or drop a concurrent one.
            await self.async_refresh()
            return new
        data = merge_states(self.data, updates)
        if data is not self.data:
            # Notify without postponing the independent full resync deadline.
            self.data = data
            self.async_update_listeners()
        return new

    async def _async_update_data(self):
        if self.stopping:
            raise asyncio.CancelledError
        self._snapshot_version += 1
        try:
            self._snapshot_job = self.hass.async_add_executor_job(self.connection.snapshot)
            return await self._snapshot_job
        except AuthenticationError:
            raise ConfigEntryAuthFailed('Cloud or hub credentials need verification') from None
        except ProbeError as exc:
            self.update_interval = POLL
            self.listener_stats.snapshot_error(exc)
            raise UpdateFailed(str(exc)) from None
        finally:
            self._snapshot_job = None
            self._snapshot_version += 1

    async def async_action(self, device_id, action, args):
        if self.stopping:
            raise HomeAssistantError("Fibaro Cloud is stopping")
        device = self.data.get('devices', {}).get(device_id, {})
        main = str(device.get('main_id', device_id))
        if main not in selected_device_ids(self.data, self.entry.options):
            raise HomeAssistantError('This Fibaro device is not selected')
        if not device.get('available', False) or not self.last_update_success:
            raise HomeAssistantError('This Fibaro device is unavailable')
        try:
            await self.hass.async_add_executor_job(self.connection.action, device_id, action, args)
        except AuthenticationError:
            if not self.stopping:
                self.entry.async_start_reauth(self.hass)
            raise HomeAssistantError('Fibaro authentication failed; reauthentication is required') from None
        except ProbeError as exc:
            # A timed-out action may already have happened. Never replay it.
            raise HomeAssistantError(str(exc)) from None
        if self.stopping:
            return
        # Display only hub-confirmed state, and poll again after propagation delay.
        if self._cancel_confirmation:
            self._cancel_confirmation()
        self._cancel_confirmation = async_call_later(self.hass, 2, self._confirm)
        await self.async_refresh()

    async def _confirm(self, _now):
        self._cancel_confirmation = None
        if not self.stopping:
            await self.async_refresh()

    async def async_shutdown(self):
        """Stop scheduling work before yielding, then drain the listener."""
        if not self._stopped:
            self._stopped = True
            self.connection.stop()
            if self._cancel_confirmation:
                self._cancel_confirmation()
                self._cancel_confirmation = None
            if self._listener_task is not None:
                self._listener_task.cancel()
            if self._snapshot_job is not None:
                self._snapshot_job.cancel()
            await super().async_shutdown()
        if self._listener_task is not None:
            await asyncio.gather(self._listener_task, return_exceptions=True)
            self._listener_task = None
