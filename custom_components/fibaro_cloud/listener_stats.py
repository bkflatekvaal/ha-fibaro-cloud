"""Per-entry diagnostics. Export only fixed categories, timings and counts."""

from collections import Counter, deque
from datetime import UTC, datetime
from time import monotonic

from homeassistant.exceptions import ConfigEntryAuthFailed

from .cloud import AuthenticationError, ProbeError
from .listener import ListenerTransportError, transport_type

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
        self.adaptive_idle_count = 0
        self.cursor_stalls_avoided = 0
        self.fast_reconnect_attempts = 0
        self.fast_reconnect_successes = 0
        self.fast_reconnect_failures = 0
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

        self.history = deque(maxlen=128)
        self.transport_types = Counter()
        self.last_transport_type = None
        self.last_transport_at = None
        self.last_failed_duration = None
        self.last_success = None
        self.last_resync = None
        self.listener_started = None
        self._listener_clock = None
        self._request_clock = None
        self._request_at = None
        self._phase = "setup"

    def connecting(self):
        """Start one listener attempt, including credential preparation."""
        self.listener_started = _now()
        self._listener_clock = monotonic()
        self._request_clock = self._request_at = None
        self._phase = "setup"

    def resync_started(self):
        self.last_resync = _now()

    async def observe_read(self, reader, last):
        """Time the existing read through batch validation, without retaining data."""
        self._phase = "follow_up" if last else "seed"
        self._request_at = _now()
        self._request_clock = monotonic()
        result = await reader(last)
        self.last_success = _now()
        self._request_clock = None
        self._phase = "after_response"
        return result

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
        now = monotonic()
        failed_at = _now()
        duration = None
        if self._request_clock is not None:
            duration = round((now - self._request_clock) * 1000)
            self.last_failed_duration = duration
        error_type = None
        if reason == "transport":
            error_type = (
                exc.error_type
                if isinstance(exc, ListenerTransportError)
                else transport_type(exc)
            )
            self.transport_types[error_type] += 1
            self.last_transport_type = error_type
            self.last_transport_at = failed_at
        self.history.append(
            {
                "reason": reason,
                "transport_error_type": error_type,
                "phase": self._phase,
                "http_stage": exc.stage
                if isinstance(exc, ListenerTransportError)
                else None,
                "listener_started_at": self.listener_started,
                "listener_age_ms": round((now - self._listener_clock) * 1000)
                if self._listener_clock is not None
                else None,
                "request_started_at": self._request_at,
                "failed_request_duration_ms": duration,
                "last_successful_response_at": self.last_success,
                "last_resync_at": self.last_resync,
                "interrupted_at": failed_at,
                "retry_delay_seconds": delay,
                "fallback_at": None,
                "recovered_at": None,
            }
        )
        self.interruptions[reason] += 1
        self.last_delay = delay
        if self._previous == "live":
            self._pending = reason
        return reason

    def revise_retry(self, delay):
        """The immediate fallback snapshot ruled out an early retry."""
        self.last_delay = delay
        self.history[-1]["retry_delay_seconds"] = delay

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
            for event in reversed(self.history):
                if event["recovered_at"] is not None:
                    break
                event["recovered_at"] = self.last_live
        elif state == "fallback_polling" and self._previous == "live":
            self.last_reason = self._pending or "unclassified"
            self.last_at = _now()
            if self._pending:
                self.history[-1]["fallback_at"] = self.last_at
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
            "last_transport_error_type": self.last_transport_type,
            "transport_error_types": dict(self.transport_types),
            "last_transport_error_at": self.last_transport_at,
            "last_failed_request_duration_ms": self.last_failed_duration,
            "last_successful_response_at": self.last_success,
            "last_listener_started_at": self.listener_started,
            "last_resync_at": self.last_resync,
            "recent_interruptions": [event.copy() for event in self.history],
            "adaptive_idle_count": self.adaptive_idle_count,
            "cursor_stalls_avoided": self.cursor_stalls_avoided,
            "fast_reconnect_attempts": self.fast_reconnect_attempts,
            "fast_reconnect_successes": self.fast_reconnect_successes,
            "fast_reconnect_failures": self.fast_reconnect_failures,
            "follow_up_responses": self.responses,
            "fast_unchanged_responses": self.fast_empty,
            "coordinator_snapshots": self.snapshots,
            "current_retry_delay_seconds": self.retry_delay,
        }
