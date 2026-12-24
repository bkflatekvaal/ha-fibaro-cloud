"""Per-entry diagnostics. Only fixed categories and aggregate values leave memory."""

from collections import Counter
from datetime import UTC, datetime

from homeassistant.exceptions import ConfigEntryAuthFailed

from .cloud import AuthenticationError, ProbeError

_REASONS = frozenset(
    {
        "cursor_stalled",
        "cursor_missing",
        "cursor_invalid",
        "cursor_reset",
        "repeated_batch",
        "grouped_battery",
        "inventory_changed",
        "metadata_changed",
        "malformed_batch",
        "rejected_response",
        "transport",
        "invalid_json",
        "http_error",
        "protocol",
    }
)


def _now():
    return datetime.now(UTC).isoformat()


class ListenerStats:
    """Observe successful and failed refreshes without scheduling work."""

    def __init__(self):
        self.started = _now()
        self.responses = 0
        self.fast_empty = 0
        self.retry_delay = 0
        self.snapshots = 0
        self.snapshot_failures = 0
        self.interruptions = Counter()
        self.direct = Counter()
        self._previous = None
        self._pending = None
        self.last_reason = None
        self.last_at = None
        self.last_live = None
        self.last_delay = None
        self.last_snapshot_reason = None
        self._snapshot_reason = None

    def snapshot_error(self, exc):
        """Keep the error category before HA wraps it in UpdateFailed."""
        self._snapshot_reason = (
            exc.reason if exc.reason in _REASONS else "snapshot_failed"
        )

    def interrupted(self, exc, delay):
        """Classify locally. Never record the exception, message or cursor."""
        reason = "unexpected"
        if isinstance(exc, AuthenticationError):
            reason = "listener_auth"
        elif isinstance(exc, OSError):
            reason = "transport"
        elif isinstance(exc, ProbeError) and exc.reason in _REASONS:
            reason = exc.reason
        self.interruptions[reason] += 1
        self.last_delay = delay
        if self._previous == "live":
            self._pending = reason
        return reason

    def refresh_finished(self, state, error):
        """Count only live -> fallback_polling transitions visible to HA."""
        self.snapshots += 1
        if state == "unavailable":
            self.snapshot_failures += 1
            self.last_snapshot_reason = (
                "snapshot_auth"
                if isinstance(error, ConfigEntryAuthFailed)
                else self._snapshot_reason or "snapshot_failed"
            )
        elif state == "live" and self._previous != state:
            self.last_live = _now()
        elif state == "fallback_polling" and self._previous == "live":
            self.last_reason = self._pending or "unclassified"
            self.last_at = _now()
            self.direct[self.last_reason] += 1
        self._pending = None
        self._snapshot_reason = None
        self._previous = state

    def attributes(self):
        """Return a fresh copy so historic attributes never mutate."""
        return {
            "monitoring_started_at": self.started,
            "last_live_connected_at": self.last_live,
            "last_fallback_at": self.last_at,
            "last_fallback_reason": self.last_reason,
            "listener_fallback_count": self.direct.total(),
            "fallback_reasons": dict(self.direct),
            "cursor_stall_count": self.direct["cursor_stalled"],
            "grouped_battery_count": self.direct["grouped_battery"],
            "transport_error_count": self.direct["transport"],
            "snapshot_failure_count": self.snapshot_failures,
            "last_snapshot_failure_reason": self.last_snapshot_reason,
            "last_retry_delay_seconds": self.last_delay,
        }

    def export(self):
        return self.attributes() | {
            "listener_interruptions": dict(self.interruptions),
            "follow_up_responses": self.responses,
            "fast_unchanged_responses": self.fast_empty,
            "coordinator_snapshots": self.snapshots,
            "current_retry_delay_seconds": self.retry_delay,
        }
