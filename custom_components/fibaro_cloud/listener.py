"""Cancellable refreshStates requests with a private cookie jar per listener."""

import json
from contextlib import asynccontextmanager
from http.cookies import SimpleCookie
from urllib.parse import urljoin
from urllib.request import Request

import aiohttp
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from yarl import URL

from .cloud import AuthenticationError, ProbeError, check_url, is_login_url
from .states import read_batch


def _parse(payload, last):
    """Keep potentially large JSON decoding and batch validation off the loop."""
    try:
        data = json.loads(payload)
    except (ValueError, UnicodeError):
        raise ProbeError("Invalid state response.", reason="invalid_json") from None
    return read_batch(data, last)


class ListenerTransportError(ProbeError):
    """Retain only a fixed category and the stage of the failed request."""

    def __init__(self, exc, *, reading_body):
        super().__init__("State connection failed or timed out.", reason="transport")
        self.error_type = transport_type(exc)
        self.stage = "body" if reading_body else "connect_or_headers"


def transport_type(exc):
    """Prefer specific aiohttp types over their generic OSError bases."""
    for cls in (
        aiohttp.ConnectionTimeoutError,
        aiohttp.SocketTimeoutError,
        aiohttp.ServerTimeoutError,
        TimeoutError,
        aiohttp.ClientConnectorDNSError,
        aiohttp.ClientConnectorCertificateError,
        aiohttp.ClientConnectorSSLError,
        aiohttp.ClientSSLError,
        aiohttp.ClientConnectorError,
        aiohttp.ServerDisconnectedError,
        aiohttp.ClientPayloadError,
        ConnectionResetError,
        aiohttp.ClientOSError,
        aiohttp.ClientConnectionError,
        aiohttp.ClientError,
        OSError,
    ):
        if isinstance(exc, cls):
            return cls.__name__
    return "other"


async def _read(session, url, headers):
    reading_body = False
    try:
        async with session.get(
            URL(url, encoded=True), headers=headers, allow_redirects=False
        ) as response:
            status = response.status
            if 300 <= status < 400:
                target = urljoin(url, response.headers.get("Location", ""))
                check_url(target)
                if is_login_url(target):
                    raise AuthenticationError("Cloud redirected to login.")
                raise ProbeError("Authenticated API request redirected; stopped.")
            if status in (401, 403):
                raise AuthenticationError("Access rejected.")
            if status >= 400:
                raise ProbeError("State request rejected.", reason="http_error")
            reading_body = True
            payload = bytearray()
            async for chunk in response.content.iter_chunked(65536):
                if len(payload) + len(chunk) > 8_000_000:
                    raise ProbeError("Response exceeds size limit.")
                payload.extend(chunk)
            return payload
    except (aiohttp.ClientError, OSError) as exc:
        raise ListenerTransportError(exc, reading_body=reading_body) from None


@asynccontextmanager
async def state_reader(hass, connection):
    """Copy credentials under the command lock, then release it before any I/O."""
    client, serial, token = await hass.async_add_executor_job(
        connection.listener_credentials
    )
    url, _ = client.proxy_request(serial, client.refresh_path(0), token)
    check_url(url)
    # Filter identity-provider cookies by domain, path, expiry and Secure flag.
    request = Request(url)
    client.cookies.add_cookie_header(request)
    cookies = SimpleCookie(request.get_header("Cookie", ""))
    session = async_create_clientsession(
        hass,
        auto_cleanup=False,
        timeout=aiohttp.ClientTimeout(
            total=None, connect=client.timeout, sock_read=client.timeout
        ),
    )
    try:
        session.cookie_jar.update_cookies(cookies, response_url=URL(url))

        async def read(last):
            url, headers = client.proxy_request(
                serial, client.refresh_path(last), token
            )
            check_url(url)
            payload = await _read(session, url, headers)
            return await hass.async_add_executor_job(_parse, payload, last)

        yield read
    finally:
        # HA owns the shared connector. Only the listener session belongs to us.
        session.detach()
