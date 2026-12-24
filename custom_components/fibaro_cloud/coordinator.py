"""Cloud polling and serialized device actions with post-command confirmation."""
import asyncio
from datetime import timedelta
import logging

from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .cloud import AuthenticationError, ProbeError
from .listener_stats import ListenerStats
from .selection import selected_device_ids
from .states import merge_states, read_batch

POLL = timedelta(seconds=60)
RESYNC = timedelta(minutes=15)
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

    def _async_refresh_finished(self):
        """Observe the schedule HA is about to publish, including failed snapshots."""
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
        if self._listener_task is None:
            self._listener_task = self.entry.async_create_background_task(
                self.hass, self._listen(), "Fibaro state updates"
            )

    async def _listen(self):
        delay = 60
        while True:
            if not self.last_update_success:
                if isinstance(self.last_exception, ConfigEntryAuthFailed):
                    return
                await asyncio.sleep(60)
                continue
            try:
                reader = await self.hass.async_add_executor_job(self.connection.state_reader)
                last, _ = await self.hass.async_add_executor_job(read_batch, reader, 0)
                # Close the gap between the first snapshot and cursor acquisition.
                self.update_interval = RESYNC
                await self.async_refresh()
                stalled = 0
                while self.last_update_success and self.update_interval == RESYNC:
                    start = self.hass.loop.time()
                    new = await self._receive(reader, last)
                    elapsed = self.hass.loop.time() - start
                    self.listener_stats.responses += 1
                    if new == last and elapsed < 1:
                        self.listener_stats.fast_empty += 1
                        stalled += 1
                        if stalled >= 3:
                            raise ProbeError("State cursor stalled.", reason="cursor_stalled")
                    else:
                        stalled = 0
                        delay = 60
                    last = new
                    await asyncio.sleep(max(0, 1 - elapsed))
            except Exception as exc:  # noqa: BLE001 - isolate optional listener failures
                # A rejected optional endpoint alone must never trigger reauth.
                # Snapshot auth owns renewal. Do not log exception details.
                reason = self.listener_stats.interrupted(exc, delay)
                _LOGGER.debug("State listener interrupted (%s), retry delay %s s", reason, delay)
            if self.update_interval != POLL:
                self.update_interval = POLL
                if self.last_update_success:
                    await self.async_refresh()
            self.listener_stats.retry_delay = delay
            await asyncio.sleep(delay)
            self.listener_stats.retry_delay = 0
            delay = min(delay * 2, 900)

    async def _receive(self, reader, last):
        version = self._snapshot_version
        new, updates = await self.hass.async_add_executor_job(read_batch, reader, last)
        if not self.last_update_success or not updates:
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
        self._snapshot_version += 1
        try:
            return await self.hass.async_add_executor_job(self.connection.snapshot)
        except AuthenticationError:
            raise ConfigEntryAuthFailed('Cloud or hub credentials need verification') from None
        except ProbeError as exc:
            self.update_interval = POLL
            self.listener_stats.snapshot_error(exc)
            raise UpdateFailed(str(exc)) from None
        finally:
            self._snapshot_version += 1

    async def async_action(self, device_id, action, args):
        device = self.data.get('devices', {}).get(device_id, {})
        main = str(device.get('main_id', device_id))
        if main not in selected_device_ids(self.data, self.entry.options):
            raise HomeAssistantError('This Fibaro device is not selected')
        if not device.get('available', False) or not self.last_update_success:
            raise HomeAssistantError('This Fibaro device is unavailable')
        try:
            await self.hass.async_add_executor_job(self.connection.action, device_id, action, args)
        except AuthenticationError:
            self.entry.async_start_reauth(self.hass)
            raise HomeAssistantError('Fibaro authentication failed; reauthentication is required') from None
        except ProbeError as exc:
            # A timed-out action may already have happened. Never replay it.
            raise HomeAssistantError(str(exc)) from None
        # Display only hub-confirmed state, and poll again after propagation delay.
        if self._cancel_confirmation:
            self._cancel_confirmation()
        self._cancel_confirmation = async_call_later(self.hass, 2, self._confirm)
        await self.async_refresh()

    async def _confirm(self, _now):
        self._cancel_confirmation = None
        await self.async_refresh()

    async def async_shutdown(self):
        if self._listener_task is not None:
            self._listener_task.cancel()
            await asyncio.gather(self._listener_task, return_exceptions=True)
            self._listener_task = None
        if self._cancel_confirmation:
            self._cancel_confirmation()
            self._cancel_confirmation = None
        await super().async_shutdown()
