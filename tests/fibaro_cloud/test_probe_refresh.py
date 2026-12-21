"""Exercise the actual proxy request builder with a fake HTTPS transport."""
from unittest.mock import MagicMock
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import pytest

from scripts.probe_refresh import CloudClient, Probe, ProbeError


@pytest.fixture
def probe():
    client = CloudClient()
    client.session = {"user": "private", "tempKey": "private"}
    client.refresh_session = MagicMock()
    client.opener = MagicMock()
    response = client.opener.open.return_value.__enter__.return_value
    response.geturl.return_value = "https://home.fibaro.com/newProxyLite"
    return Probe(dict(hub_serial="private", hub_username="user", hub_password="private"),
                 client), response


def test_delta(probe, capsys):
    connection, response = probe
    response.read.return_value = (
        b'{"last":12,"changes":[{"id":7,"properties":{"value":true,"name":"private"}}]}'
    )
    assert connection.measure("Test", 9, 7, "true") == (12, False, True)
    request = connection._client.opener.open.call_args.args[0]
    assert request.get_method() == "GET"
    assert parse_qs(urlsplit(request.full_url).query)["req"] == ["/api/refreshStates?last=9"]
    assert request.has_header("Authorization")
    response.read.return_value = b'{"last":12,"changes":[]}'
    assert connection.measure("Idle", 12, 7, "true") == (12, False, False)
    assert "private" not in capsys.readouterr().out


@pytest.mark.parametrize("value", [True, -1, 1.5, "1&req=/api/devices", 2**63])
def test_bad_cursor(probe, value):
    connection, _ = probe
    with pytest.raises(ProbeError):
        connection.measure("Test", value, 7, "true")
    connection._client.opener.open.assert_not_called()


@pytest.mark.parametrize("error,reason", [
    (None, "Expected JSON"),
    (TimeoutError("private"), "timed out"),
    (HTTPError("private", 403, "private", {}, None), "403"),
    (HTTPError("private", 404, "private", {}, None), "404"),
])
def test_stop_without_retry(probe, capsys, error, reason):
    connection, response = probe
    response.read.return_value = b""
    transport = connection._client.opener.open
    transport.side_effect = error
    with pytest.raises(ProbeError, match=reason) as caught:
        connection.measure("Test", 1, 7, "true")
    transport.assert_called_once()
    assert "private" not in str(caught.value) + capsys.readouterr().out


def test_immediate_reads_use_returned_cursors(probe, monkeypatch):
    from scripts import probe_refresh

    connection, response = probe
    answers = iter(["hub", "user", "pw", "user", "pw", "7", "true"])
    monkeypatch.setattr(probe_refresh.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(probe_refresh, "getpass", lambda prompt: next(answers))
    monkeypatch.setattr("builtins.input", lambda prompt: "")
    monkeypatch.setattr(probe_refresh, "CloudClient", lambda timeout: connection._client)
    response.read.side_effect = [b'{"last":11}', b'{"last":11}', b'{"last":17}',
                                 b'{"last":18,"changes":[{"id":7,"value":true}]}']
    probe_refresh.main()
    calls = connection._client.opener.open.call_args_list
    assert [parse_qs(urlsplit(c.args[0].full_url).query)["req"][0] for c in calls] == [
        f"/api/refreshStates?last={n}" for n in (0, 11, 11, 17)
    ]


@pytest.mark.parametrize("value", [False, 0, "0", "false"])
def test_off_event(value, capsys):
    from scripts.probe_refresh import summarize

    data = {"last": 2, "events": [
        {"type": "DevicePropertyUpdatedEvent",
         "data": {"id": "7", "property": "value", "newValue": value}},
        {"type": "private", "data": {"property": "private", "value": "private"}},
    ], "changes": [{"id": 8, "properties": {"power": 54321, "value": True}}]}
    assert summarize(data, 7, "false") == (2, 1, True)
    log = capsys.readouterr().out
    assert "DevicePropertyUpdatedEvent device=target" in log and "state=off" in log
    assert "device=other" in log and "power" in log
    assert "private" not in log and "54321" not in log


def test_unrelated_or_ambiguous_off():
    from scripts.probe_refresh import summarize

    for change in ({"id": 8, "value": False}, {"id": 7, "power": 0},
                   {"id": 7, "value": "private"}):
        assert not summarize({"last": 2, "changes": [change]}, 7, "false")[2]


def test_off_from_both_channels():
    from scripts.probe_refresh import summarize

    data = {"last": 3, "changes": [{"id": 7, "value": False, "state": False}],
            "events": [{"type": "DeviceActionRanEvent", "data": {"deviceId": 7}},
                       {"type": "DevicePropertyUpdatedEvent",
                        "data": {"id": 7, "property": "value", "newValue": False}},
                       {"type": "DevicePropertyUpdatedEvent",
                        "data": {"id": 7, "property": "state", "newValue": False}}]}
    assert summarize(data, 7, "false")[2]
    assert not summarize(data, 7, "true")[2]
