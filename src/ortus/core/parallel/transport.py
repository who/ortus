"""One Claude transport per attempt. Only the coordinator opens provider connections."""

from __future__ import annotations

import asyncio
import os
import secrets
import sys
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path

import h11

_HOST = b"api.anthropic.com"
_LOOPBACK = "127.0.0.1"
_MAX_BODY = 32 * 1024 * 1024
_TIMEOUT = 60
_PATHS = {
    path + suffix
    for path in (b"/v1/messages", b"/v1/messages/count_tokens")
    for suffix in (b"", b"?beta=true")
}
_Streams = tuple[asyncio.StreamReader, asyncio.StreamWriter]
_Connect = Callable[[], Awaitable[_Streams]]
_Handler = Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]


class TransportError(RuntimeError):
    """Safe to report without disclosing credentials or request data."""


def _api_key() -> bytes:
    key = os.environ.get("ANTHROPIC_API_KEY", "")
    if not key or not key.isascii() or not key.isprintable() or " " in key:
        raise TransportError("parallel Claude requires a valid ANTHROPIC_API_KEY")
    return key.encode()


async def _provider() -> _Streams:
    # Direct verified TLS. Never consult worker URLs, proxy settings or redirects.
    return await asyncio.open_connection(_HOST.decode(), 443, ssl=True)


@asynccontextmanager
async def _listener(handler: _Handler, path: Path | None = None) -> AsyncIterator[int | None]:
    """Own every connection for exactly the lifetime of this listener."""
    tasks: set[asyncio.Task] = set()

    async def serve(reader, writer):
        try:
            await handler(reader, writer)
        except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError, h11.ProtocolError):
            # No default server traceback containing request data.
            pass
        finally:
            writer.close()

    def accept(reader, writer):
        if len(tasks) >= 16:
            writer.close()
            return
        task = asyncio.create_task(serve(reader, writer))
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    if path is None:
        server = await asyncio.start_server(accept, _LOOPBACK, 0)
        port = server.sockets[0].getsockname()[1]
    else:
        server = await asyncio.start_unix_server(accept, path)
        port = None
    try:
        yield port
    finally:
        server.close()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await server.wait_closed()


async def _until_either(left, right) -> None:
    """A disconnect must cancel even a silent upstream or pending connect."""
    tasks = [asyncio.create_task(left), asyncio.create_task(right)]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _copy(reader, writer):
    while data := await reader.read(65536):
        writer.write(data)
        await writer.drain()


@asynccontextmanager
async def _bridge(path: Path) -> AsyncIterator[int]:
    """Connect namespace-local loopback exclusively to the attempt socket."""
    async def relay(reader, writer):
        upstream, sock = await asyncio.open_unix_connection(path)
        try:
            await _until_either(_copy(reader, sock), _copy(upstream, writer))
        finally:
            sock.close()

    async with _listener(relay) as port:
        assert port is not None
        yield port


@dataclass(frozen=True)
class RelaySettings:
    """The only transport state passed to the isolation wrapper."""

    token: str = field(repr=False)
    socket_path: Path | None = None
    port: int | None = None
    coordinator_netns: int | None = None

    @asynccontextmanager
    async def worker_environment(self) -> AsyncIterator[dict[str, str]]:
        """Run inside the worker sandbox, alongside the Claude subprocess."""
        if self.socket_path is None:
            if not self.port or sys.platform != "darwin":
                raise TransportError("missing private model port")
            yield self._environment(self.port)
            return

        if not self.coordinator_netns or _netns() == self.coordinator_netns:
            raise TransportError("Claude bridge requires a private network namespace")
        async with _bridge(self.socket_path) as port:
            yield self._environment(port)

    def _environment(self, port: int) -> dict[str, str]:
        return {
            "ANTHROPIC_BASE_URL": f"http://{_LOOPBACK}:{port}",
            "ANTHROPIC_AUTH_TOKEN": self.token,
        }


def _netns() -> int:
    return os.stat("/proc/self/ns/net").st_ino


async def _event(conn: h11.Connection, reader: asyncio.StreamReader):
    while (event := conn.next_event()) is h11.NEED_DATA:
        conn.receive_data(await asyncio.wait_for(reader.read(65536), _TIMEOUT))
    return event


async def _request(conn, reader, token: str) -> tuple[h11.Request, bytearray] | None:
    event = await _event(conn, reader)
    if not isinstance(event, h11.Request) or event.method != b"POST" or event.target not in _PATHS:
        return None
    headers = dict(event.headers)
    if len(headers) != len(event.headers) or headers.keys() & {
        b"upgrade", b"transfer-encoding", b"expect", b"content-encoding", b"trailer",
    }:
        return None
    if headers.get(b"connection", b"close").lower() not in (b"close", b"keep-alive"):
        return None
    if not secrets.compare_digest(headers.get(b"authorization", b""), b"Bearer " + token.encode()):
        return None
    if headers.get(b"content-type", b"").lower().split(b";")[0] != b"application/json":
        return None
    if not 0 < int(headers.get(b"content-length", b"0")) <= _MAX_BODY:
        return None

    body = bytearray()
    while isinstance(part := await _event(conn, reader), h11.Data):
        body.extend(part.data)
    if not isinstance(part, h11.EndOfMessage) or conn.trailing_data[0]:
        return None
    return event, body


def _reject(writer, status: int) -> None:
    writer.write(
        f"HTTP/1.1 {status} Relay error\r\nConnection: close\r\nContent-Length: 0\r\n\r\n".encode()
    )


async def _forward(client, writer, request, body, key: bytes, connect: _Connect):
    headers = [
        (b"host", _HOST), (b"x-api-key", key), (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode()), (b"connection", b"close"),
    ]
    headers.extend((k, v) for k, v in request.headers if k in (b"anthropic-version", b"anthropic-beta"))
    upstream = h11.Connection(h11.CLIENT)
    reader, sock = await asyncio.wait_for(connect(), _TIMEOUT)
    try:
        sock.write(upstream.send(h11.Request(method="POST", target=request.target, headers=headers)))
        sock.write(upstream.send(h11.Data(data=body)))
        sock.write(upstream.send(h11.EndOfMessage()))
        await asyncio.wait_for(sock.drain(), _TIMEOUT)
        response = await _event(upstream, reader)
        if not isinstance(response, h11.Response):
            _reject(writer, 502)
            return
        status = response.status_code
        if not 200 <= status < 300:
            # Never echo provider errors, Location or authentication diagnostics.
            _reject(writer, status if status >= 400 else 502)
            return
        safe = [(k, v) for k, v in response.headers if k in (b"content-type", b"content-encoding")]
        safe.append((b"connection", b"close"))
        writer.write(client.send(h11.Response(status_code=status, headers=safe)))
        while isinstance(part := await _event(upstream, reader), h11.Data):
            writer.write(client.send(part))
            await asyncio.wait_for(writer.drain(), _TIMEOUT)
        if isinstance(part, h11.EndOfMessage):
            writer.write(client.send(h11.EndOfMessage()))
    finally:
        sock.close()


async def _serve(reader, writer, token: str, key: bytes, connect: _Connect):
    client = h11.Connection(h11.SERVER)
    try:
        request = await asyncio.wait_for(_request(client, reader, token), _TIMEOUT)
    except (h11.ProtocolError, asyncio.TimeoutError):
        request = None
    if request is None:
        _reject(writer, 403)
        return

    async def respond():
        try:
            await _forward(client, writer, *request, key, connect)
        except (OSError, asyncio.TimeoutError, h11.ProtocolError):
            if client.our_state is h11.SEND_RESPONSE:
                _reject(writer, 502)

    await _until_either(respond(), reader.read(1))


@asynccontextmanager
async def _session(key: bytes, connect: _Connect) -> AsyncIterator[RelaySettings]:
    token = secrets.token_urlsafe(32)

    async def serve(reader, writer):
        await _serve(reader, writer, token, key, connect)

    if sys.platform == "darwin":
        async with _listener(serve) as port:
            yield RelaySettings(token, port=port)
    elif sys.platform == "linux":
        # Keep below sun_path limits even in deeply nested workspaces.
        with tempfile.TemporaryDirectory(dir="/tmp", prefix="ortus-") as root:
            path = Path(root) / "model.sock"
            async with _listener(serve, path):
                path.chmod(0o600)
                yield RelaySettings(token, socket_path=path, coordinator_netns=_netns())
    else:
        raise TransportError("unsupported parallel Claude transport")


class ModelRelay:
    """Keep the coordinator session open for the lifetime of one Claude attempt."""

    async def __aenter__(self) -> RelaySettings:
        self._session = _session(_api_key(), _provider)
        return await self._session.__aenter__()

    async def __aexit__(self, *exc):
        return await self._session.__aexit__(*exc)


async def _probe_request(port: int, token: str) -> None:
    reader, writer = await asyncio.open_connection(_LOOPBACK, port)
    try:
        client = h11.Connection(h11.CLIENT)
        headers = [
            ("host", "localhost"), ("content-type", "application/json"),
            ("content-length", "2"), ("authorization", f"Bearer {token}"),
        ]
        request = h11.Request(method="POST", target="/v1/messages/count_tokens", headers=headers)
        writer.write(client.send(request))
        writer.write(client.send(h11.Data(data=b"{}")))
        writer.write(client.send(h11.EndOfMessage()))
        response = await _event(client, reader)
        if not isinstance(response, h11.Response) or response.status_code != 200:
            raise TransportError("parallel Claude transport probe failed")
        data = bytearray()
        while isinstance(part := await _event(client, reader), h11.Data):
            data.extend(part.data)
        if not isinstance(part, h11.EndOfMessage) or data != b"{}":
            raise TransportError("parallel Claude transport probe failed")
    finally:
        writer.close()


@asynccontextmanager
async def probe_relay() -> AsyncIterator[RelaySettings]:
    """Use the real relay with a local provider and a synthetic key."""
    async def fake(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        await reader.readexactly(2)
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")

    async with _listener(fake) as port:
        async def connect():
            return await asyncio.open_connection(_LOOPBACK, port)

        async with _session(b"probe", connect) as settings:
            yield settings


async def _probe() -> None:
    """Test local round-trip capability without sending any operator secret."""
    async with probe_relay() as settings:
        # Only the synthetic session may exercise a bridge on host loopback.
        path = settings.socket_path
        async with _bridge(path) if path else nullcontext(settings.port) as local_port:
            await _probe_request(local_port, settings.token)


def probe_transport() -> None:
    _api_key()
    try:
        asyncio.run(asyncio.wait_for(_probe(), 5))
    except (OSError, asyncio.TimeoutError, ValueError, RuntimeError, h11.ProtocolError):
        raise TransportError("parallel Claude transport probe failed") from None
