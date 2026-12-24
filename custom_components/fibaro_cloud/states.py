"""Validate refreshStates batches and merge only known entity properties."""
from .capabilities import STATE_PROPERTIES
from .cloud import ProbeError
from .readings import number


def _device_id(item):
    value = item.get("deviceId", item.get("id"))
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 19:
        value = int(value)
    if type(value) is not int or value <= 0:
        raise ProbeError("Invalid change identifier.", reason="malformed_batch")
    return value


def read_batch(reader, last):
    """Parse in the executor. A cursor is only committed with a complete batch."""
    data = reader(last)
    if not isinstance(data, dict) or data.get("error") or data.get("success") is False:
        raise ProbeError("Rejected state response.", reason="rejected_response")
    new = data.get("last")
    if type(new) is not int or not last <= new < 2**63 or not new:
        if "last" not in data:
            reason = "cursor_missing"
        elif type(new) is int and 0 <= new < last:
            reason = "cursor_reset"
        else:
            reason = "cursor_invalid"
        raise ProbeError("Missing or reset cursor.", reason=reason)
    changes, events = data.get("changes", []), data.get("events", [])
    for records in (changes, events):
        if not isinstance(records, list) or not all(isinstance(r, dict) for r in records):
            raise ProbeError("Malformed state batch.", reason="malformed_batch")
    if new == last and (changes or events):
        raise ProbeError("Repeated state batch.", reason="repeated_batch")
    updates = {}
    for event in events:
        kind = event.get("type")
        if kind in ("DeviceCreatedEvent", "DeviceModifiedEvent", "DeviceRemovedEvent"):
            raise ProbeError("Device inventory changed.", reason="inventory_changed")
        if kind != "DevicePropertyUpdatedEvent":
            continue
        item = event.get("data")
        if not isinstance(item, dict):
            raise ProbeError("Missing event data.", reason="malformed_batch")
        key = item.get("property", item.get("propertyName"))
        if not isinstance(key, str) or not ("newValue" in item or "value" in item):
            raise ProbeError("Malformed property event.", reason="malformed_batch")
        updates.setdefault(_device_id(item), {})[key] = item.get("newValue", item.get("value"))
    # Consolidated changes take precedence over intermediate events.
    for item in changes:
        props = item.get("properties", item)
        if not isinstance(props, dict):
            raise ProbeError("Malformed device properties.", reason="malformed_batch")
        updates.setdefault(_device_id(item), {}).update(props)
    return new, updates


def merge_states(snapshot, updates):
    """Copy on write. Preserve registry identities, selection and action metadata."""
    devices = snapshot["devices"]
    changed = {}
    for ident, props in updates.items():
        old = devices.get(ident)
        if old is None:
            continue  # Non-entity objects also appear in the hub stream.
        readings = old["readings"].copy()
        state = old["properties"].copy()
        available = old["available"]
        for key, value in props.items():
            if key == "batteryLevel" and ident != old["main_id"]:
                # Battery selection across endpoints requires the full device list.
                raise ProbeError("Grouped battery needs resync.", reason="grouped_battery")
            if key in ("unit", "isLight", "devices", "supportedThermostatModes"):
                if state.get(key) != value:
                    raise ProbeError("Device metadata changed.", reason="metadata_changed")
            elif key in STATE_PROPERTIES:
                if isinstance(value, (list, dict)):
                    raise ProbeError("Unexpected device state.", reason="malformed_batch")
                state[key] = value
            if key == "dead":
                available = value not in (True, "true", "1", 1)
            if key in readings:
                numeric = number(value)
                if key == "batteryLevel" and numeric is not None and not 0 <= numeric <= 100:
                    numeric = None
                readings[key] = readings[key] | {"value": numeric}
        device = old | {"properties": state, "available": available, "readings": readings}
        if device != old:
            changed[ident] = device
    return snapshot | {"devices": devices | changed} if changed else snapshot
