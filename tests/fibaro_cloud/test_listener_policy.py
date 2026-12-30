"""Simulated time and cloud responses for listener pacing and recovery."""

import asyncio
from contextlib import asynccontextmanager
from unittest.mock import Mock

import aiohttp
import pytest
from test_controls import snapshot
from test_ha import entry, hass  # noqa: F401

from custom_components.fibaro_cloud import coordinator as module
from custom_components.fibaro_cloud.cloud import AuthenticationError, ProbeError
from custom_components.fibaro_cloud.listener import ListenerTransportError
from custom_components.fibaro_cloud.states import read_batch


def timeout():
    return ListenerTransportError(aiohttp.SocketTimeoutError(), reading_body=False)


@asynccontextmanager
async def simulate(hass, monkeypatch, replies, *, failed_snapshot=None):  # noqa: F811
    now = 0
    waits = []
    finished = asyncio.Event()
    calls = []
    responses = iter(replies)
    connection = Mock()

    def full_read():
        if connection.snapshot.call_count == failed_snapshot:
            raise ProbeError("offline", reason="transport")
        return snapshot()

    connection.snapshot.side_effect = full_read

    @asynccontextmanager
    async def open_reader(hass, connection):
        async def read(last):
            nonlocal now
            item = next(responses, None)
            if item is None:
                finished.set()
                await asyncio.Event().wait()
            calls.append(last)
            if isinstance(item, Exception):
                raise item
            seconds, new = item
            now += seconds
            return read_batch({"last": new, "changes": [], "events": []}, last)

        yield read

    async def pause(seconds):
        nonlocal now
        waits.append(seconds)
        now += seconds
        if not coordinator.last_update_success:
            finished.set()
            await asyncio.Event().wait()

    monkeypatch.setattr(module, "state_reader", open_reader)
    monkeypatch.setattr(module, "monotonic", lambda: now)
    monkeypatch.setattr(module, "asyncio", Mock(sleep=pause, gather=asyncio.gather))
    coordinator = module.FibaroCoordinator(hass, entry(), connection)
    await coordinator.async_config_entry_first_refresh()
    coordinator.start_listener()
    try:
        await asyncio.wait_for(finished.wait(), 5)
        yield coordinator, waits, calls
    finally:
        await coordinator.async_shutdown()


@pytest.mark.asyncio
async def test_idle_then_advance(hass, monkeypatch):  # noqa: F811
    replies = [(0, 7)] + [(0.25, 7)] * 3 + [(0.25, 8), (1, 8), (25, 8)]
    async with simulate(hass, monkeypatch, replies) as (c, waits, calls):
        assert waits == [0.75, 0.75, 1.75, 0.75, 0, 0]
        assert calls == [0, 7, 7, 7, 7, 8, 8]
        assert c.update_interval == module.RESYNC
        assert c.connection.snapshot.call_count == 2
        stats = c.listener_stats.export()
        assert stats["adaptive_idle_count"] == stats["cursor_stalls_avoided"] == 1
        assert stats["listener_fallback_count"] == 0


@pytest.mark.asyncio
async def test_fast_retry_and_cooldown(hass, monkeypatch):  # noqa: F811
    normal = [(0, 7), (1, 7)]
    replies = (
        normal
        + [timeout()]
        + normal
        + [timeout()]
        + [(0, 7)]
        + [(30, 7)] * 10
        + [timeout(), (0, 8)]
    )
    async with simulate(hass, monkeypatch, replies) as (c, waits, calls):
        assert [w for w in waits if w] == [5, 60, 5]
        assert len(calls) == len(replies)
        assert c.connection.snapshot.call_count == 8
        stats = c.listener_stats.export()
        assert (
            stats["fast_reconnect_attempts"] == stats["fast_reconnect_successes"] == 2
        )
        assert stats["fast_reconnect_failures"] == 0
        assert stats["transport_error_count"] == 3
        assert [e["retry_delay_seconds"] for e in stats["recent_interruptions"]] == [
            5,
            60,
            5,
        ]


@pytest.mark.asyncio
async def test_failed_retry_backoff(hass, monkeypatch):  # noqa: F811
    replies = [(0, 7), (0, 8)] + [timeout() for _ in range(7)]
    async with simulate(hass, monkeypatch, replies) as (c, waits, _):
        assert waits == [1, 5, 60, 120, 240, 480, 900, 900]
        assert c.listener_stats.fast_reconnect_failures == 1
        assert c.listener_stats.fast_reconnect_attempts == 1
        assert c.listener_stats.fast_reconnect_successes == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "replies",
    [
        [timeout()],
        [(0, 7), timeout()],
        [(0, 7), (1, 7), AuthenticationError()],
        [
            (0, 7),
            (1, 7),
            ListenerTransportError(
                aiohttp.ConnectionTimeoutError(), reading_body=False
            ),
        ],
        [(0, 7), (1, 7), ProbeError(reason="cursor_reset")],
    ],
)
async def test_regular_retry(hass, monkeypatch, replies):  # noqa: F811
    async with simulate(hass, monkeypatch, replies) as (c, waits, _):
        assert [w for w in waits if w] == [60]
        assert not c.listener_stats.fast_reconnect_attempts


@pytest.mark.asyncio
@pytest.mark.parametrize("failure,delay", [(3, 60), (4, 5)])
async def test_snapshot_failure(hass, monkeypatch, failure, delay):  # noqa: F811
    replies = [(0, 7), (1, 7), timeout(), (0, 9)]
    async with simulate(hass, monkeypatch, replies, failed_snapshot=failure) as (
        c,
        waits,
        _,
    ):
        assert waits[1] == delay
        assert waits[-1] == 60
        assert c.listener_stats.history[-1]["retry_delay_seconds"] == delay
        assert c.listener_stats.fast_reconnect_failures == int(failure == 4)
        assert not c.listener_stats.fast_reconnect_successes
        assert not c.last_update_success


@pytest.mark.asyncio
async def test_hour_of_fast_empty_responses(hass, monkeypatch):  # noqa: F811
    # Eight follow-ups per attempt at 0, 1, 2, 4, 8, 16, 32 and 62 seconds.
    # With backoff, the next attempt after these seven is outside hour one.
    replies = [(0, 7)] * 63
    async with simulate(hass, monkeypatch, replies) as (c, waits, calls):
        assert calls == [0, *([7] * 8)] * 7
        assert sum(waits[:-1]) < 3600 < sum(waits)
        assert [w for w in waits if w >= 60] == [60, 120, 240, 480, 900, 900, 900]
        assert c.listener_stats.cursor_stalls_avoided == 7
        assert c.listener_stats.direct == {"cursor_stalled": 7}
        assert c.connection.snapshot.call_count == 15
