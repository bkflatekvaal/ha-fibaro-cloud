"""Exercise real TCP cancellation with a loopback-only Fibaro stand-in."""

import asyncio
from contextlib import asynccontextmanager
from threading import Event
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import parse_qs, urlsplit

import pytest
from homeassistant import loader
from homeassistant.bootstrap import async_load_base_functionality
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError
from homeassistant.setup import async_setup_component
from test_controls import raw_devices, snapshot
from test_ha import (
    CONFIG,
    entry,
    hass,  # noqa: F401
)

from custom_components.fibaro_cloud import listener
from custom_components.fibaro_cloud.cloud import (
    AuthenticationError,
    CloudClient,
    ProbeError,
)
from custom_components.fibaro_cloud.coordinator import FibaroCoordinator
from custom_components.fibaro_cloud.runtime import CloudConnection


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["seed", "headers", "body"])
@pytest.mark.parametrize("restart", [False, True], ids=["shutdown", "reload"])
async def test_pending_http(hass, monkeypatch, stage, restart, caplog):  # noqa: F811
    """Wait for a real peer EOF, without releasing the outstanding response."""
    loader.async_setup(hass)
    assert await async_load_base_functionality(hass)
    config = entry()
    config._async_set_state(hass, ConfigEntryState.NOT_LOADED, None)
    hass.config_entries._entries[config.entry_id] = config
    pending = asyncio.Queue()
    closed = asyncio.Queue()
    requests = []

    async def serve(reader, writer):
        try:
            request = await reader.readuntil(b"\r\n\r\n")
            requests.append(request)
            if stage != "seed" and b"last%3D0" in request:
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n"
                    b'Connection: close\r\n\r\n{"last":7}'
                )
                await writer.drain()
                return
            if stage == "body":
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n{")
                await writer.drain()
            pending.put_nowait(request)
            try:
                closed.put_nowait(await reader.read(1))
            except ConnectionResetError:
                closed.put_nowait(b"")
        finally:
            writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    # Only reroute the validated proxy URL, leaving real aiohttp and HA cleanup in place.
    original_read = listener._read

    async def loopback(session, url, headers):
        query = parse_qs(urlsplit(url).query)
        assert query["temp"] == ["x+y"]
        assert query["hc"] == ["TEST"]
        assert session.timeout.sock_read == 45
        return await original_read(
            session,
            url.replace("https://home.fibaro.com", f"http://127.0.0.1:{port}"),
            headers,
        )

    monkeypatch.setattr(listener, "_read", loopback)
    monkeypatch.setattr(
        "homeassistant.helpers.aiohttp_client._async_get_or_create_resolver",
        lambda _: Mock(),
    )
    connections = []

    def build(config):
        client = CloudClient()
        client.session = {"user": "dummy", "tempKey": "x+y"}
        client.refresh_session = Mock()
        client.read_api = Mock(
            side_effect=lambda serial, path, **kw: (
                raw_devices() if path == "/api/devices" else {"serialNumber": serial}
            )
        )
        client.call_action = Mock()
        client.opener.open = Mock(
            side_effect=AssertionError("Unexpected blocking HTTP")
        )
        connection = CloudConnection(config, client)
        connections.append(connection)
        return connection

    async with server:
        with patch(
            "custom_components.fibaro_cloud.runtime.CloudConnection", side_effect=build
        ):
            assert await async_setup_component(hass, "fibaro_cloud", {})
            for generation in range(2 if restart else 1):
                request = await asyncio.wait_for(pending.get(), 3)
                assert b"Authorization: Basic " in request
                assert b"X-Fibaro-Version: 2" in request
                coordinator = config.runtime_data
                task = coordinator._listener_task
                client = connections[generation]._client
                # The waiting listener must never hold the command lock.
                await asyncio.wait_for(coordinator.async_action(12, "turnOn", []), 2)
                client.call_action.assert_called_once()
                assert coordinator._cancel_confirmation
                if not restart:
                    await asyncio.wait_for(hass.async_stop(force=True), 3)
                elif generation == 0:
                    assert await asyncio.wait_for(
                        hass.config_entries.async_reload(config.entry_id), 3
                    )
                else:
                    assert await asyncio.wait_for(
                        hass.config_entries.async_unload(config.entry_id), 3
                    )
                assert await asyncio.wait_for(closed.get(), 1) == b""
                assert task.cancelled()
                assert coordinator._listener_task is None
                assert coordinator._cancel_confirmation is None
                assert coordinator._unsub_refresh is None
                assert not coordinator.listener_stats.interruptions
                assert client.stopped.is_set()
                calls = client.read_api.call_count
                coordinator.start_listener()
                await coordinator._confirm(None)
                await coordinator.async_refresh()
                await coordinator.async_shutdown()
                with pytest.raises(HomeAssistantError):
                    await coordinator.async_action(12, "turnOn", [])
                assert coordinator._listener_task is None
                assert client.read_api.call_count == calls
                client.opener.open.assert_not_called()
    assert len(requests) == (1 if stage == "seed" else 2) * len(connections)
    assert "still running at shutdown" not in caplog.text


def test_stopped_client_cannot_send():
    client = CloudClient()
    client.opener.open = Mock()
    connection = CloudConnection(CONFIG, client)
    connection.stop()
    with pytest.raises(ProbeError):
        connection.snapshot()
    client.opener.open.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["action", "snapshot"])
async def test_late_result_cannot_restart_work(hass, operation):  # noqa: F811
    started, release = asyncio.Event(), Event()

    def blocked(*args):
        hass.loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        return snapshot()

    connection = Mock()
    coordinator = FibaroCoordinator(hass, entry(), connection)
    coordinator.async_set_updated_data(snapshot())
    notified = Mock()
    remove = coordinator.async_add_listener(notified)
    getattr(connection, operation).side_effect = blocked
    task = asyncio.create_task(
        coordinator.async_refresh()
        if operation == "snapshot"
        else coordinator.async_action(12, "turnOn", [])
    )
    try:
        await asyncio.wait_for(started.wait(), 2)
        await coordinator.async_shutdown()
        if operation == "snapshot":
            await asyncio.wait_for(task, 1)
            assert coordinator.listener_stats.snapshot_failures == 0
    finally:
        release.set()
        remove()
    await task
    notified.assert_not_called()
    if operation == "action":
        connection.snapshot.assert_not_called()
    assert coordinator._cancel_confirmation is None
    assert coordinator._unsub_refresh is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "location", "error", "reason"),
    [
        (401, "", AuthenticationError, "protocol"),
        (403, "", AuthenticationError, "protocol"),
        (302, "https://id.yubii.cloud/login", AuthenticationError, "protocol"),
        (307, "https://example.org/login", ProbeError, "protocol"),
        (503, "", ProbeError, "http_error"),
    ],
)
async def test_listener_does_not_follow_redirects(status, location, error, reason):
    session = Mock()
    response = AsyncMock(status=status, headers={"Location": location})
    session.get.return_value = AsyncMock()
    session.get.return_value.__aenter__.return_value = response
    with pytest.raises(error) as caught:
        await listener._read(
            session, "https://home.fibaro.com/newProxyLite?temp=SECRET", {}
        )
    assert type(caught.value) is error
    assert caught.value.reason == reason
    assert "SECRET" not in str(caught.value)
    session.get.assert_called_once()
    assert session.get.call_args.kwargs["allow_redirects"] is False


@pytest.mark.asyncio
async def test_listener_cookie_scope_and_session_cleanup(hass, monkeypatch):  # noqa: F811
    from email.message import Message
    from urllib.request import Request

    from yarl import URL

    client = CloudClient()
    client.session = {"user": "test", "tempKey": "dummy"}
    for host, cookie in [
        ("home.fibaro.com", "allowed=abc; Path=/; Secure"),
        ("home.fibaro.com", "other=private; Path=/cmh"),
        ("id.cloud.fibaro.com", "identity=private; Path=/"),
    ]:
        headers = Message()
        headers.add_header("Set-Cookie", cookie)
        client.cookies.extract_cookies(
            Mock(info=Mock(return_value=headers)), Request("https://" + host)
        )
    monkeypatch.setattr(
        "homeassistant.helpers.aiohttp_client._async_get_or_create_resolver",
        lambda _: Mock(),
    )
    read = AsyncMock(return_value=b'{"last": 42}')
    monkeypatch.setattr(listener, "_read", read)
    async with listener.state_reader(hass, CloudConnection(CONFIG, client)) as reader:
        assert await reader(0) == (42, {})
        session, url, _ = read.call_args.args
        assert set(session.cookie_jar.filter_cookies(URL(url))) == {"allowed"}
        assert not session.closed
        with pytest.raises(ProbeError):
            await reader(True)
        read.assert_awaited_once()
    assert session.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [False, RuntimeError("platform failed")])
async def test_failed_unload_preserves_listener(hass, monkeypatch, failure):  # noqa: F811
    """A failed platform unload must leave the existing coordinator usable."""
    loader.async_setup(hass)
    assert await async_load_base_functionality(hass)
    config = entry()
    config._async_set_state(hass, ConfigEntryState.NOT_LOADED, None)
    hass.config_entries._entries[config.entry_id] = config
    pending = asyncio.Event()

    @asynccontextmanager
    async def open_reader(hass, connection):
        async def read(last):
            if last:
                pending.set()
                await asyncio.Event().wait()
            return 7, {}

        yield read

    monkeypatch.setattr(
        "custom_components.fibaro_cloud.coordinator.state_reader", open_reader
    )
    connection = Mock()
    connection.snapshot.side_effect = snapshot
    with patch(
        "custom_components.fibaro_cloud.runtime.CloudConnection",
        return_value=connection,
    ):
        assert await async_setup_component(hass, "fibaro_cloud", {})
    await asyncio.wait_for(pending.wait(), 3)
    coordinator = config.runtime_data
    task = coordinator._listener_task
    try:
        with patch.object(
            type(hass.config_entries),
            "async_unload_platforms",
            new=AsyncMock(side_effect=[failure]),
        ):
            assert not await hass.config_entries.async_unload(config.entry_id)
        assert config.state is ConfigEntryState.FAILED_UNLOAD
        assert config.runtime_data is coordinator
        connection.stop.assert_not_called()
        assert coordinator._listener_task is task and not task.done()
        calls = connection.snapshot.call_count
        await coordinator.async_refresh()
        assert connection.snapshot.call_count == calls + 1
    finally:
        await coordinator.async_shutdown()
    assert task.cancelled()
