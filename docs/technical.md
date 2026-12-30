# Authentication, diagnostics and limitations

## Authentication lifecycle

The client uses the remote-access web endpoints `home.fibaro.com/cmh/api/authorize`, `/cmh/api/session`, `/cmh/api/hc/list`, `id.cloud.fibaro.com/login` and `home.fibaro.com/newProxyLite`. The redirect allowlist also includes `id.yubii.cloud` and `remote.yubii.cloud`. These are undocumented web endpoints with no verified public API contract; cloud changes can break access.

Login seeds the authorization flow, obtains cookies and an XSRF token, and submits the cloud username/password. `/cmh/api/session` supplies `user` and `tempKey` for proxy requests. Local hub credentials are separately sent as Basic authentication over HTTPS to authorize hub API access. Authenticated proxy redirects never forward hub credentials.

Home Assistant stores both credential pairs and the selected hub serial in the config entry. Password fields are masked in forms. Cookies and session keys live only in memory and are cleared before a fresh login. Restarting HA requires a fresh login with saved credentials. The integration does not encrypt HA's configuration or backups.

`refresh_session()` reads the current cookie-backed session; it is not an OAuth refresh-token exchange. The implementation exposes no refresh token, and research did not establish a documented refresh endpoint for this protocol. Automatic renewal therefore uses the existing login flow. MFA, CAPTCHA and interactive verification are not automated.

## Renewal, concurrency and errors

An executor-side lock serializes snapshots, session checks, login and commands for each connection. Snapshots and commands check the session first. An expired session triggers login using stored credentials. If a hub read fails authentication after that check, the snapshot can be read once more, with at most one fresh login per operation. This covers expiry between the session check and the read. HTTP 401/403 from the proxy cannot reliably distinguish cloud expiry from rejected hub credentials; a persistent failure after the bounded login attempt falls back to manual reauth.

Rejected authentication is latched for the connection so queued jobs cannot repeatedly submit credentials. Reload or successful manual reauth creates a new connection. Temporary login failures impose a 60-second cooldown. Network/TLS failures, HTTP 429/5xx and malformed responses remain connection errors rather than invalid credentials. Known login redirects and missing sessions are treated as authentication failures; arbitrary HTML is not assumed to be a login page.

Reads are safe to repeat; commands are never replayed. After command authentication failure, the integration checks whether the session expired or changed. If renewal succeeds, the command still reports failure and asks the user to check device state. If the session remains unchanged and valid, the authentication/permission failure falls back to reauth. A timed-out command may already have executed.

The coordinator maps authentication errors to HA reauth and temporary errors to update failures. The manual reauth form validates both credential pairs with a snapshot before updating the entry and reloading it. Options and selected hub identity are retained.

## Polling and entities

Each hub starts with a full snapshot. One background task copies the authenticated session into a separate client and reads only `/api/refreshStates?last=<integer>` through the same HTTPS proxy. The long read holds no command lock. A new cursor is followed by a snapshot to cover changes during startup or reconnection. The listener merges known properties from property events and consolidated changes, with changes taking precedence. It never uses action events as proof of state.

Reads have a 45-second socket timeout and start at most once per second during normal listening. A full snapshot every 15 minutes reconciles missed changes. Invalid or reset cursors, rejected requests and transport errors leave the normal 60-second polling schedule in charge. Regular listener retries back off from one to 15 minutes. Only regular snapshots and commands handle authentication. Both the first cursor request and subsequent long polls use a cancellable aiohttp session with private cookies and Home Assistant's shared connection pool. Session setup copies credentials under the connection lock. JSON parsing and batch validation run in the executor after the network read completes.

An early Home Assistant shutdown job and config entry unload both stop the listener, cancel pending retries and command confirmations, and disable scheduled refreshes. Reload creates a fresh connection. The listener releases its session without closing the shared connector. Login, snapshots and actions still use the synchronous client. A synchronous request already in progress may run until its socket timeout. A stop flag prevents subsequent requests on that connection, including the next step of a snapshot. An interrupted action may have reached the hub and is never replayed.

The hub diagnostic sensor **Update method** exposes the states `live` and `fallback_polling` for automations. It follows the active schedule, starting on fallback polling until the listener establishes a cursor. Confirmation snapshots and routine resyncs do not change the mode. If a snapshot fails, the sensor becomes unavailable until the coordinator recovers.

Successful commands still trigger an immediate snapshot and another approximately two seconds later. If an overlapping read contains changes, a fresh snapshot resolves ordering. Ordinary requests have a 30-second timeout.

The device-count sensor counts supported main devices, including unselected ones. Its `selected_devices` attribute counts selected main-device IDs and `fibaro_api_objects` counts raw API objects. These totals may differ. Invalid battery readings such as `255` are unknown. Existing registry migrations retain entity IDs where possible and consolidate duplicate battery entities.

## Diagnostics and Git hygiene

The diagnostics export contains status/counts and masked configuration values. `SENSITIVE_KEYS` includes cloud and hub credentials, account identifiers including `account_id`, serial numbers, names, locations, authorization headers, cookies, XSRF tokens, session keys and refresh tokens. Every config entry and option value is masked, including future unknown fields. Raw hub responses, client objects, error objects and request URLs are never exported.

Diagnostics masking does not sanitize arbitrary logs or Git commits. Do not commit `.storage`, configuration, backups, credentials, cookies or live responses. The ignore rules cover common private artifacts but do not protect already tracked files. Review the complete diff and file inventory before publication. Synthetic tests must use dummy data and block live network calls.

Transport errors are sanitized and the client does not log credentials or payloads. Review third-party logs before sharing. No live login, session-expiry or device-control validation is implied by the automated tests; see [CONTRIBUTING.md](../CONTRIBUTING.md) for the test environment and publication checks.

## Verification of automatic renewal (2026-11-27)

- 82 tests passed with Home Assistant 2026.11.0 and Python 3.14.8, with remote network calls blocked. Five deprecation warnings came from dependencies.
- Coverage includes simultaneous successful/rejected logins, expiry during reads, bounded retries, temporary login cooldown, non-replay of commands, HTTP/network error classification, manual reauth and diagnostics masking.
- Python compilation, the isolated HA configuration check and Git whitespace checks passed. On this Windows machine, pytest required a fresh `--basetemp` directory because its default temporary directory was inaccessible.
- A targeted credential/token-pattern and Python literal scan checked 41 working-tree files and 38 historical Git blobs without findings. This is a limited check, not a guarantee that arbitrary future files are safe to publish.
- No production credentials, live hub commands, deployment or GitHub push were used. Without the original failure logs or a live expiry reproduction, the precise cause of the user's reauth prompt remains unconfirmed.

## Listener diagnostics (0.2.2b0)

For a seven-day observation, keep the **Update method** history for each hub and download integration diagnostics before any reload or restart and at the end. Counters start over at each `monitoring_started_at` (UTC). Use differences within one session or the final total per complete session. Adding every Recorder row would count the same transitions many times.

- `listener_fallback_count` counts direct transitions from live to fallback polling. `fallback_reasons` breaks them down by cause. Startup, retries while already polling and recovery through unavailable are excluded. `last_fallback_reason` and `last_fallback_at` survive recovery. `last_live_connected_at` records entry into live mode after a successful snapshot.
- Through 0.2.2b3, `cursor_stalled` meant three consecutive unchanged cursors in under one second **each**. This alone cannot establish whether the hub was idle or the stream was stuck. `grouped_battery`, `metadata_changed` and `inventory_changed` identify changes that require a fresh snapshot. `transport` includes network errors and timeouts. `listener_auth` refers to the optional listener. The three dedicated cause counters are subsets of the direct total.
- `snapshot_failure_count` counts failed full refresh attempts, including repeated failures during an outage. `last_snapshot_failure_reason` is independent of the last direct fallback. `last_retry_delay_seconds` retains the delay selected at the last listener interruption.
- The diagnostics download includes all listener interruptions by reason (including unsuccessful connection attempts), the current retry sleep, full refresh attempts and completed follow-up reads including fast unchanged responses. Those rapidly changing values stay off the sensor. Debug messages use fixed categories and retry delays only.

Compare direct transition counts with Recorder for the same hub and session. Use Recorder for time spent in each mode. Neither the counters nor live status measure end-to-end delivery latency.

## Listener interruption timeline (0.2.2b3)

Download diagnostics for each hub before reloading or restarting. The new fields are in the `listener` section only. The Update method entity and its Recorder attributes are unchanged. No diagnostic requests are sent.

- `recent_interruptions` keeps the last 128 listener interruptions per entry in memory, oldest first. This includes failed connection attempts. Counters cover the entire session even when old events roll off. A reload or restart resets both.
- `last_transport_error_type`, `last_transport_error_at` and `transport_error_types` describe listener transport failures using fixed exception categories. A socket timeout or server disconnect describes what the client observed and cannot identify the responsible network or service. `http_stage` distinguishes connection or response headers from body reads.
- Times are UTC. `last_listener_started_at` starts at credential preparation. Listener age measures the attempt, independent of TCP connection reuse. `last_successful_response_at` marks the most recent validated batch, including empty replies. `last_resync_at` marks the start of a scheduled full refresh in live mode, excluding command and reconnect snapshots.
- Each event preserves the request start, interruption, direct fallback and first subsequent live recovery when observed. Failed attempts during the same outage can share a recovery time. A missing fallback time means no direct transition was observed. Compare the interruption time with the last resync and the reported fallback time.
- Durations use a monotonic clock. `last_failed_request_duration_ms` covers the last failed read through validation. Events detected after a valid response, such as three fast unchanged cursors, have no failed read duration. The retry delay records the selected wait. Cancelled reads during shutdown do not count as failures.

## Listener recovery (0.2.2b4)

An isolated SocketTimeoutError during follow-up reading gets one retry after five seconds if the listener has already advanced or completed a normal read in this session and the immediate fallback snapshot succeeds. A five-minute cooldown per running entry limits rapid retries. Failure to obtain a cursor or complete the reconnect snapshot leaves normal recovery in charge. The regular delays are 60, 120, 240, 480 and up to 900 seconds. The 45-second socket timeout itself is unchanged.

Three consecutive valid empty batches with an unchanged cursor and individual reads under one second now start adaptive pacing. Minimum start-to-start intervals increase to 2, 4, 8, 16 and 30 seconds. Cursor progress or a read lasting at least a second restores normal pacing. If the fast empty sequence persists for a full polling period, the next such reply triggers fallback. This bounds the time spent relying on an unchanging stream. Invalid cursors and repeated batches with content still fail immediately.

At 25 seconds per ordinary long poll, expect about 144 follow-up requests per hour plus the usual scheduled snapshots. With continuously immediate empty replies and negligible snapshot latency, a fresh entry issues 7 seed reads and 56 follow-ups in the first hour, plus 15 full snapshots including startup. These counts exclude HA's independent scheduled fallback polling, commands and session renewal. A snapshot can require multiple HTTP requests. The early retry moves a reconnect forward and can add attempts during outages.

Download diagnostics before restarting. `fast_reconnect_attempts` counts started early retries. Success means a new cursor and successful reconnect snapshot, independent of how long live mode lasts. Failures count unsuccessful attempts, excluding cancellation. `adaptive_idle_count` counts paced waits. `cursor_stalls_avoided` counts sequences reaching the old three-response threshold once each, including those that later trigger fallback. It does not prove the stream was healthy.
