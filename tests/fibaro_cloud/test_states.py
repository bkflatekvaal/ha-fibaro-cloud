"""Cursor, projection, concurrency and HA listener lifecycle."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import Mock, patch

import pytest

from custom_components.fibaro_cloud.cloud import AuthenticationError, CloudClient, ProbeError
from custom_components.fibaro_cloud.coordinator import FibaroCoordinator, POLL, RESYNC
from custom_components.fibaro_cloud.runtime import CloudConnection
from custom_components.fibaro_cloud.states import merge_states, read_batch
from custom_components.fibaro_cloud.sensor import FibaroUpdateMethod
from test_controls import raw_devices, snapshot
from test_ha import CONFIG, entry, hass


@pytest.mark.parametrize("data", [
    None, {}, {"last": True}, {"last": 2**63}, {"last": 4}, {"last": 7, "error": "private"},
    {"last": 5, "changes": [{"id": 12, "value": False}]},
    {"last": 6, "changes": [{"id": True}]}, {"last": 6, "events": "private"},
    {"last": 6, "events": [{"type": "DevicePropertyUpdatedEvent"}]},
    {"last": 6, "events": [{"type": "DeviceRemovedEvent"}]},
])
def test_bad_stream(data):
    with pytest.raises(ProbeError):
        read_batch(lambda last: data, 5)


def test_merge():
    raw = raw_devices()
    raw[3]["properties"]["power"] = 1
    old = snapshot(raw)
    data = {"last": 7, "changes": [
        {"id": 12, "properties": {"value": True, "power": "12.5", "private": "secret"}},
        {"id": 11, "value": 21}, {"id": 14, "dead": True}, {"id": 999, "value": True}
    ], "events": [
        {"type": "DevicePropertyUpdatedEvent", "data": {"deviceId": "12", "property": "value", "newValue": False}},
        {"type": "DevicePropertyUpdatedEvent", "data": {"id": 15, "property": "value", "newValue": 0}},
        {"type": "DeviceActionRanEvent", "data": {"id": 13, "value": 1}},
    ]}
    last, updates = read_batch(lambda _: data, 5)
    new = merge_states(old, updates)
    devices = new["devices"]
    assert last == 7 and devices.keys() == old["devices"].keys()
    assert devices[12]["properties"]["value"] is True
    assert old["devices"][12]["properties"]["value"] is False
    assert devices[12]["readings"]["power"]["value"] == 12.5
    assert devices[11]["readings"]["value"]["value"] == 21
    assert devices[15]["properties"]["value"] == 0
    assert not devices[14]["available"]
    assert devices[13] is old["devices"][13]
    assert "secret" not in repr(new)
    assert merge_states(new, updates) is new


def test_blocked_reader_does_not_hold_command_lock():
    api = Mock(session={"user": "dummy", "tempKey": "dummy"}, cookies=[])
    api.read_api.side_effect = [{"serialNumber": "TEST"}, raw_devices()]
    connection = CloudConnection(CONFIG, api)
    connection.snapshot()
    started, release = Event(), Event()

    def hold(client, serial, last, *, basic_token):
        assert client.session == api.session and client.session is not api.session
        assert client.timeout == 45 and serial == "TEST"
        started.set()
        release.wait(5)

    with patch.object(CloudClient, "refresh_states", hold), ThreadPoolExecutor(2) as pool:
        future = pool.submit(connection.state_reader(), 7)
        try:
            assert started.wait(2)
            pool.submit(connection.action, 12, "turnOn", []).result(timeout=2)
            api.call_action.assert_called_once()
        finally:
            release.set()
        future.result()


@pytest.mark.asyncio
async def test_listener_fallback_recovery_and_unload(hass, monkeypatch, caplog):
    connection = Mock()
    connection.snapshot.side_effect = snapshot
    reader = Mock(side_effect=[{"last": 7}, AuthenticationError("private"),
                               {"last": 9}, {"last": 10, "changes": [{"id": 12, "value": True}]}])
    connection.state_reader.return_value = reader
    coordinator = FibaroCoordinator(hass, entry(), connection)
    await coordinator.async_config_entry_first_refresh()
    sensor = FibaroUpdateMethod(coordinator, coordinator.entry)
    modes = []
    remove = coordinator.async_add_listener(lambda: modes.append(sensor.native_value))
    delays = asyncio.Queue()
    resume = asyncio.Event()

    async def pause(seconds):
        delays.put_nowait(seconds)
        await resume.wait()
        resume.clear()

    clock = Mock(sleep=pause, gather=asyncio.gather)
    monkeypatch.setattr("custom_components.fibaro_cloud.coordinator.asyncio", clock)
    coordinator.start_listener()
    coordinator.start_listener()
    task = coordinator._listener_task
    try:
        assert await asyncio.wait_for(delays.get(), 3) == 60
        assert coordinator.update_interval == POLL and coordinator.last_update_success
        assert modes == ["live", "fallback_polling"]
        assert connection.snapshot.call_count == 3
        assert "private" not in caplog.text
        resume.set()
        assert 0 <= await asyncio.wait_for(delays.get(), 3) <= 1
        assert coordinator.update_interval == RESYNC
        assert coordinator.data["devices"][12]["properties"]["value"] is True
        assert connection.snapshot.call_count == 4
        assert modes[-1] == "live"
        attrs = sensor.extra_state_attributes
        assert attrs["fallback_reasons"] == {"listener_auth": 1}
        assert attrs["last_fallback_at"] and attrs["last_live_connected_at"]
        assert attrs["last_retry_delay_seconds"] == 60
        assert "private" not in str(coordinator.listener_stats.export())
        connection.snapshot.side_effect = ProbeError("offline", reason="transport")
        await coordinator.async_refresh()
        assert not sensor.available
        connection.snapshot.side_effect = snapshot
        await coordinator.async_refresh()
        assert sensor.available and modes[-1] == "fallback_polling"
        attrs = sensor.extra_state_attributes
        assert attrs["listener_fallback_count"] == 1
        assert attrs["snapshot_failure_count"] == 1
        assert attrs["last_snapshot_failure_reason"] == "transport"
        assert [c.args[0] for c in reader.call_args_list] == [0, 7, 0, 9]
        assert connection.snapshot.call_count == 6
    finally:
        remove()
        await coordinator.async_shutdown()
    assert task.done()


@pytest.mark.asyncio
async def test_snapshot_wins_over_overlapping_delta(hass):
    connection = Mock()
    connection.snapshot.side_effect = snapshot
    coordinator = FibaroCoordinator(hass, entry(), connection)
    await coordinator.async_config_entry_first_refresh()
    started, release = asyncio.Event(), Event()

    def read(last):
        hass.loop.call_soon_threadsafe(started.set)
        release.wait(5)
        return {"last": 8, "changes": [{"id": 12, "value": True}]}

    task = asyncio.create_task(coordinator._receive(read, 7))
    try:
        await asyncio.wait_for(started.wait(), 2)
        await coordinator.async_refresh()
        release.set()
        assert await task == 8
        assert coordinator.data["devices"][12]["properties"]["value"] is False
        assert connection.snapshot.call_count == 3
    finally:
        release.set()
        await coordinator.async_shutdown()


@pytest.mark.asyncio
async def test_stalled_reads_return_to_polling(hass, monkeypatch):
    connection = Mock()
    connection.snapshot.side_effect = snapshot
    reader = Mock(return_value={"last": 7})
    connection.state_reader.return_value = reader
    coordinator = FibaroCoordinator(hass, entry(), connection)
    await coordinator.async_config_entry_first_refresh()
    paused = asyncio.Event()

    async def pause(seconds):
        if seconds >= 60:
            paused.set()
            await asyncio.Event().wait()

    monkeypatch.setattr("custom_components.fibaro_cloud.coordinator.asyncio",
                        Mock(sleep=pause, gather=asyncio.gather))
    coordinator.start_listener()
    try:
        await asyncio.wait_for(paused.wait(), 3)
        stats = coordinator.listener_stats.export()
        assert stats["fast_unchanged_responses"] == stats["follow_up_responses"] == 3
        assert stats["cursor_stall_count"] == 1
        assert stats["last_fallback_reason"] == "cursor_stalled"
        assert stats["current_retry_delay_seconds"] == 60
        assert connection.snapshot.call_count == 3
        assert reader.call_count == 4
        assert coordinator.update_interval == POLL
        assert coordinator.last_update_success
    finally:
        await coordinator.async_shutdown()


@pytest.mark.asyncio
async def test_unload_discards_pending_read(hass):
    connection = Mock()
    connection.snapshot.side_effect = snapshot
    started, release = asyncio.Event(), Event()

    def read(last):
        if last == 0:
            return {"last": 7}
        hass.loop.call_soon_threadsafe(started.set)
        release.wait(5)
        return {"last": 8, "changes": [{"id": 12, "value": True}]}

    connection.state_reader.return_value = read
    coordinator = FibaroCoordinator(hass, entry(), connection)
    await coordinator.async_config_entry_first_refresh()
    coordinator.start_listener()
    try:
        await asyncio.wait_for(started.wait(), 3)
        await asyncio.wait_for(coordinator.async_shutdown(), 1)
    finally:
        release.set()
    await hass.async_block_till_done()
    assert coordinator.data["devices"][12]["properties"]["value"] is False
    assert coordinator._listener_task is None

@pytest.mark.parametrize(("data", "reason"), [
    ({}, "cursor_missing"),
    ({"last": True}, "cursor_invalid"),
    ({"last": 4}, "cursor_reset"),
    ({"last": 5, "events": [{}]}, "repeated_batch"),
    ({"last": 5, "changes": [{}]}, "repeated_batch"),
    ({"last": 6, "events": [{"type": "DeviceModifiedEvent"}]}, "inventory_changed"),
    ({"last": 6, "changes": [{"id": 12, "batteryLevel": 70}]}, "grouped_battery"),
    ({"last": 6, "changes": [{"id": 12, "unit": "new"}]}, "metadata_changed"),
    ({"last": 6, "changes": None}, "malformed_batch"),
    ({"success": False}, "rejected_response"),
])
def test_listener_reason(data, reason):
    with pytest.raises(ProbeError) as caught:
        _, updates = read_batch(lambda _: data, 5)
        merge_states(snapshot(), updates)
    assert caught.value.reason == reason


@pytest.mark.asyncio
async def test_listener_stats_backoff_and_privacy(hass, monkeypatch):
    connection = Mock()
    connection.snapshot.side_effect = snapshot
    reader = Mock(side_effect=[
        ProbeError("private", reason="private"), *[TimeoutError("private") for _ in range(5)],
        {"last": 7}, {"last": 8}, TimeoutError("private"),
    ])
    connection.state_reader.return_value = reader
    coordinator = FibaroCoordinator(hass, entry(), connection)
    await coordinator.async_config_entry_first_refresh()
    delays = []
    done = asyncio.Event()

    async def pause(seconds):
        if seconds >= 60:
            delays.append(seconds)
            if len(delays) == 7:
                done.set()
                await asyncio.Event().wait()

    monkeypatch.setattr("custom_components.fibaro_cloud.coordinator.asyncio",
                        Mock(sleep=pause, gather=asyncio.gather))
    coordinator.start_listener()
    try:
        await asyncio.wait_for(done.wait(), 3)
        stats = coordinator.listener_stats
        assert delays == [60, 120, 240, 480, 900, 900, 60]
        assert stats.export()["listener_interruptions"] == {"unexpected": 1, "transport": 6}
        assert stats.attributes()["fallback_reasons"] == {"transport": 1}
        assert "private" not in str(stats.export())
        before = stats.attributes()
        stats.responses += 1
        stats.fast_empty += 1
        assert stats.attributes() == before
        assert reader.call_count == 9
        assert connection.snapshot.call_count == 3
    finally:
        await coordinator.async_shutdown()
