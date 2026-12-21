"""Run with python -m scripts.probe_refresh in an interactive terminal."""
from concurrent.futures import ThreadPoolExecutor, wait
from getpass import GetPassWarning, getpass
import sys
from time import monotonic
import warnings

from custom_components.fibaro_cloud.cloud import CloudClient, ProbeError
from custom_components.fibaro_cloud.const import (
    CLOUD_PASSWORD, CLOUD_USERNAME, HUB_PASSWORD, HUB_SERIAL, HUB_USERNAME,
)
from custom_components.fibaro_cloud.runtime import CloudConnection


def cursor(value):
    if type(value) is not int or not 0 <= value < 2**63:
        raise ProbeError("Invalid or missing cursor.")
    return value


def switch_state(value):
    if type(value) in (bool, int, float, str):
        if str(value).lower() in ("false", "0", "0.0", "off"):
            return "off"
        if str(value).lower() in ("true", "1", "1.0", "on"):
            return "on"
    return "unknown"


def describe(source, item, device):
    # Only emit fixed labels. Even event types and property names are untrusted.
    event = item.get("type")
    kind = event if event in ("DevicePropertyUpdatedEvent", "CentralSceneEvent",
                               "DeviceActionRanEvent", "SceneStartedEvent",
                               "DeviceChangedEvent", "DeviceRemovedEvent") else "other"
    record = item.get("data") if source == "events" else item
    if not isinstance(record, dict):
        record = item
    ident = record.get("deviceId", record.get("id"))
    relation = "unknown"
    if type(ident) is int or (isinstance(ident, str) and ident.isdecimal()):
        relation = "target" if str(ident) == str(device) else "other"
    props = record.get("properties", record)
    if not isinstance(props, dict):
        props = {}
    known = ("value", "value2", "state", "targetLevel", "power", "energy",
             "dead", "batteryLevel", "lastBreached", "color")
    prop = record.get("property", record.get("propertyName"))
    if prop is not None:
        props = {prop: record.get("newValue", record.get("value"))} if prop in known else {}
    names = ",".join(key for key in known if key in props) or "other"
    label = f"{source} type={kind} device={relation} properties={names}"
    if relation == "target" and "value" in props and (
        source == "changes" or kind == "DevicePropertyUpdatedEvent"
    ):
        value = props["value"]
        state = switch_state(value)
        return f"{label} format={type(value).__name__} state={state}", state
    return label, None


def summarize(data, device, expected):
    if not isinstance(data, dict) or data.get("error") or data.get("success") is False:
        raise ProbeError("Invalid or rejected refresh response.")
    changes = data.get("changes", [])
    if not isinstance(changes, list) or not all(isinstance(c, dict) for c in changes):
        raise ProbeError("Invalid changes.")
    events = data.get("events") or []
    if not isinstance(events, list) or not all(isinstance(e, dict) for e in events):
        raise ProbeError("Invalid events.")
    print(f"events={len(events)}")
    labels = set()
    states = {}
    for source, records in (("changes", changes), ("events", events)):
        for record in records:
            label, state = describe(source, record, device)
            if state is not None:
                states[source] = state
            if label not in labels and (len(labels) < 10 or state is not None):
                labels.add(label)
                print(label)
    matched = bool(states) and all(s == switch_state(expected) for s in states.values())
    return cursor(data.get("last")), len(changes), matched


class Probe(CloudConnection):
    """Single serial and one outstanding read. Never replay a rejected request."""

    def measure(self, label, last, device, expected, signal=False):
        cursor(last)
        self._ensure_session()
        start = monotonic()

        def read():
            try:
                data = self._client.refresh_states(
                    self._config[HUB_SERIAL], last, basic_token=self._token
                )
                return summarize(data, device, expected)
            finally:
                print(f"{label}: {monotonic() - start:.3f}s", flush=True)

        prompted = False
        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(read)
            if signal and not wait([result], timeout=2).done:
                prompted = True
                print(f"{monotonic() - start:.3f}s: Change the test switch ONCE now.", flush=True)
            new, count, match = result.result()
        movement = "advanced" if new > last else "unchanged" if new == last else "reset"
        print(f"cursor={movement}, changes={count}, target_value_match={match}")
        if new < last:
            raise ProbeError("Cursor reset. Stop and resync.")
        return new, prompted, match


def main():
    if not sys.stdin.isatty():
        raise ProbeError("Interactive terminal required.")
    warnings.simplefilter("error", GetPassWarning)
    config = {key: getpass(f"{key} (hidden): ")
              for key in (HUB_SERIAL, CLOUD_USERNAME, CLOUD_PASSWORD, HUB_USERNAME, HUB_PASSWORD)}
    serial = config[HUB_SERIAL]
    if not all(config.values()) or not serial.isascii() or not serial.replace("-", "").isalnum():
        raise ProbeError("Check inputs.")
    device = int(getpass("Test switch numeric device ID (hidden): "))
    expected = getpass("Expected value after change (true/false/1/0, hidden): ").lower()
    if device <= 0 or expected not in ("true", "false", "1", "0"):
        raise ProbeError("Invalid test target.")
    print(f"Expected switch state: {switch_state(expected)}")
    probe = Probe(config, CloudClient(timeout=45))
    input("Keep the switch idle. Press Enter to start. Wait for the change prompt.")
    last, _, _ = probe.measure("Seed", 0, device, expected)
    last, _, _ = probe.measure("Idle", last, device, expected)
    input("Press Enter when ready, then wait for the change prompt.")
    last, prompted, match = probe.measure("Test", last, device, expected, signal=True)
    if not prompted:
        input("Read already finished. Change the switch ONCE, then press Enter.")
    if not prompted or not match:
        if prompted:
            input("No match yet. Press Enter after the change. Do not switch again.")
        probe.measure("Follow-up", last, device, expected)


if __name__ == "__main__":
    try:
        main()
    except ProbeError as exc:
        sys.exit(str(exc))
    except (Exception, KeyboardInterrupt):
        sys.exit("Probe stopped. Details suppressed for privacy.")
