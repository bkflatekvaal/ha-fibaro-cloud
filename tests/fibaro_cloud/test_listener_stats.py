"""Offline regression tests for the downloadable listener timeline."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiohttp
import pytest
from test_ha import entry, hass  # noqa: F401

from custom_components.fibaro_cloud.coordinator import RESYNC, FibaroCoordinator
from custom_components.fibaro_cloud.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.fibaro_cloud.listener import ListenerTransportError, _read
from custom_components.fibaro_cloud.listener_stats import ListenerStats


@pytest.mark.parametrize(
    "error",
    [
        aiohttp.ConnectionTimeoutError("PRIVATE"),
        aiohttp.SocketTimeoutError("PRIVATE"),
        aiohttp.ServerDisconnectedError("PRIVATE"),
        aiohttp.ClientConnectorDNSError(Mock(), OSError("PRIVATE")),
        aiohttp.ClientConnectorSSLError(Mock(), OSError("PRIVATE")),
        aiohttp.ClientConnectorError(Mock(), OSError("PRIVATE")),
        ConnectionResetError("PRIVATE"),
        TimeoutError("PRIVATE"),
    ],
)
@pytest.mark.asyncio
async def test_transport_timeline(monkeypatch, error):
    stats = ListenerStats()
    stats.refresh_finished("fallback_polling", None)
    clock = Mock(side_effect=[0, 1, 12, 57])
    monkeypatch.setattr(
        "custom_components.fibaro_cloud.listener_stats.monotonic", clock
    )
    stats.connecting()
    await stats.observe_read(AsyncMock(return_value=(12345, {})), 0)
    stats.refresh_finished("live", None)
    stats.resync_started()
    session = Mock()
    session.get.return_value = AsyncMock()
    session.get.return_value.__aenter__.side_effect = error

    async def read(last):
        return await _read(session, "https://home.fibaro.com/?temp=PRIVATE", {})

    with pytest.raises(ListenerTransportError) as caught:
        await stats.observe_read(read, 12345)
    assert stats.interrupted(caught.value, 60) == "transport"
    before = stats.export()
    stats.refresh_finished("fallback_polling", None)
    stats.refresh_finished("live", None)
    result = stats.export()
    assert before["recent_interruptions"][0]["fallback_at"] is None
    assert result["transport_error_types"] == {type(error).__name__: 1}
    assert result["last_transport_error_type"] == type(error).__name__
    assert result["last_failed_request_duration_ms"] == 45000
    (event,) = result["recent_interruptions"]
    assert event["listener_age_ms"] == 57000
    assert event["http_stage"] == "connect_or_headers"
    assert event["phase"] == "follow_up"
    assert event["interrupted_at"] == result["last_transport_error_at"]
    assert event["fallback_at"] == result["last_fallback_at"]
    assert event["recovered_at"] == result["last_live_connected_at"]
    assert event["last_resync_at"] == result["last_resync_at"]
    assert event["last_successful_response_at"] == result["last_successful_response_at"]
    assert "PRIVATE" not in json.dumps(result)
    session.get.assert_called_once()


@pytest.mark.asyncio
async def test_body_failure_and_cancel():
    session = Mock()
    response = Mock(status=200)
    response.content.iter_chunked.side_effect = aiohttp.ClientPayloadError("PRIVATE")
    session.get.return_value = AsyncMock()
    session.get.return_value.__aenter__.return_value = response
    with pytest.raises(ListenerTransportError) as caught:
        await _read(session, "https://home.fibaro.com/", {})
    assert caught.value.stage == "body"
    assert caught.value.error_type == "ClientPayloadError"
    session.get.return_value.__aenter__.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await _read(session, "https://home.fibaro.com/", {})


@pytest.mark.asyncio
async def test_bounded_history_no_extra_io_or_recorder_updates():
    class PrivateError(OSError):
        pass

    stats = ListenerStats()
    stats.refresh_finished("fallback_polling", None)
    for i in range(130):
        stats.connecting()
        stats.interrupted(PrivateError("PRIVATE"), 60 if i < 2 else 120)
    assert stats.attributes()["listener_fallback_count"] == 0
    stats.refresh_finished("live", None)
    before = stats.attributes()
    read = AsyncMock(return_value=(7, {}))
    await stats.observe_read(read, 0)
    stats.resync_started()
    runtime = SimpleNamespace(data={}, last_update_success=True, listener_stats=stats)
    config = SimpleNamespace(data={}, options={}, runtime_data=runtime)
    result = (await async_get_config_entry_diagnostics(None, config))["listener"]
    assert stats.attributes() == before
    assert not set(stats.attributes()).intersection(
        {"recent_interruptions", "transport_error_types"}
    )
    assert len(result["recent_interruptions"]) == 128
    assert all(
        e["retry_delay_seconds"] == 120
        and e["recovered_at"]
        and e["fallback_at"] is None
        for e in result["recent_interruptions"]
    )
    assert result["transport_error_types"] == {"OSError": 130}
    assert "private" not in json.dumps(result).lower()
    read.assert_awaited_once_with(0)


@pytest.mark.asyncio
async def test_scheduled_resync_only(hass):  # noqa: F811
    connection = Mock()
    connection.snapshot.return_value = {}
    coordinator = FibaroCoordinator(hass, entry(), connection)
    try:
        await coordinator._handle_refresh_interval()
        coordinator.update_interval = RESYNC
        await coordinator.async_refresh()
        assert coordinator.listener_stats.export()["last_resync_at"] is None
        await coordinator._handle_refresh_interval()
        assert coordinator.listener_stats.export()["last_resync_at"]
        assert connection.snapshot.call_count == 3
    finally:
        await coordinator.async_shutdown()
