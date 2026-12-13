"""Hermetic model relay checks with real local streams on both worker transports."""

from __future__ import annotations

import asyncio
import stat
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from ortus.core.parallel import preflight, transport
from ortus.core.parallel.transport import ModelRelay, TransportError

pytestmark = pytest.mark.integration
_KEY = "private-provider-key"
_FIRST = b"data: first\n\n"
_LAST = b"data: last\n\n"


@pytest.fixture(params=["linux", "darwin"])
def platform(monkeypatch, request):
    monkeypatch.setenv("ANTHROPIC_API_KEY", _KEY)
    monkeypatch.setattr(transport, "sys", SimpleNamespace(platform=request.param))
    # Simulate the namespace boundary, using real Unix and loopback sockets.
    monkeypatch.setattr(transport, "_netns", lambda: 1)
    return request.param


class Provider:
    def __init__(self, reply=None):
        self.requests = []
        self.reply = reply
        self.disconnect = asyncio.Event()
        self.finish = asyncio.Event()

    async def handle(self, reader, writer):
        headers = await reader.readuntil(b"\r\n\r\n")
        body = await reader.readexactly(2)
        self.requests.append((headers, body))
        if self.reply:
            writer.write(self.reply)
            return
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
            b"Set-Cookie: secret\r\nConnection: close\r\n\r\n" + _FIRST
        )
        done = asyncio.create_task(self.finish.wait())
        closed = asyncio.create_task(reader.read())
        try:
            await asyncio.wait([done, closed], return_when=asyncio.FIRST_COMPLETED)
            if closed.done():
                self.disconnect.set()
            else:
                writer.write(_LAST)
        finally:
            done.cancel()
            closed.cancel()
            await asyncio.gather(done, closed, return_exceptions=True)


@asynccontextmanager
async def provider(monkeypatch, reply=None):
    fake = Provider(reply)
    async with transport._listener(fake.handle) as port:
        async def connect():
            return await asyncio.open_connection("127.0.0.1", port)

        monkeypatch.setattr(transport, "_provider", connect)
        yield fake


@asynccontextmanager
async def attempt(monkeypatch):
    monkeypatch.setattr(transport, "_netns", lambda: 1)
    async with ModelRelay() as settings:
        path = settings.socket_path
        if path:
            assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
            with pytest.raises(TransportError, match="namespace"):
                async with settings.worker_environment():
                    pytest.fail("bridge opened in coordinator namespace")
            monkeypatch.setattr(transport, "_netns", lambda: 2)
        assert settings.token not in repr(settings)
        async with settings.worker_environment() as env:
            yield env
    if path:
        assert not path.exists()


async def send(env, *, method="POST", path="/v1/messages", extra="", token=None, length=2):
    port = int(env["ANTHROPIC_BASE_URL"].rsplit(":", 1)[1])
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    if token is None:
        token = env["ANTHROPIC_AUTH_TOKEN"]
    writer.write((
        f"{method} {path} HTTP/1.1\r\nHost: localhost\r\n"
        f"Authorization: Bearer {token}\r\nContent-Type: application/json\r\n"
        f"Content-Length: {length}\r\nAnthropic-Version: 2023-06-01\r\n"
        f"Anthropic-Beta: demo\r\n{extra}\r\n{{}}"
    ).encode())
    return reader, writer


async def receive(reader):
    # Decode the worker's chunked response incrementally.
    size = int(await reader.readline(), 16)
    data = await reader.readexactly(size)
    assert await reader.readexactly(2) == b"\r\n"
    return data


@pytest.mark.parametrize("end", ["complete", "disconnect", "shutdown"])
def test_stream(platform, monkeypatch, end):
    async def run():
        async with provider(monkeypatch) as fake:
            async with attempt(monkeypatch) as env:
                reader, writer = await send(env, extra="X-Api-Key: forged\r\nCookie: secret\r\n")
                head = await reader.readuntil(b"\r\n\r\n")
                assert head.startswith(b"HTTP/1.1 200 ")
                assert b"text/event-stream" in head and b"secret" not in head
                assert await receive(reader) == _FIRST
                (headers, body), = fake.requests
                assert body == b"{}"
                assert headers.startswith(b"POST /v1/messages HTTP/1.1\r\n")
                assert b"host: api.anthropic.com" in headers
                assert b"x-api-key: " + _KEY.encode() in headers
                assert b"anthropic-version: 2023-06-01" in headers
                assert b"anthropic-beta: demo" in headers
                assert env["ANTHROPIC_AUTH_TOKEN"].encode() not in headers
                assert b"forged" not in headers and b"secret" not in headers
                if end == "complete":
                    fake.finish.set()
                    assert await receive(reader) == _LAST
                    assert await receive(reader) == b""
                elif end == "disconnect":
                    writer.close()
                    await asyncio.wait_for(fake.disconnect.wait(), 3)
            if end == "shutdown":
                await asyncio.wait_for(fake.disconnect.wait(), 3)
            writer.close()
            with pytest.raises(OSError):
                await send(env)

    asyncio.run(asyncio.wait_for(run(), 10))


def test_denied(platform, monkeypatch):
    with monkeypatch.context() as patch:
        connection = AsyncMock()
        patch.setattr(asyncio, "open_connection", connection)
        patch.setenv("ANTHROPIC_BASE_URL", "https://other.invalid")
        asyncio.run(transport._provider())
        connection.assert_awaited_once_with("api.anthropic.com", 443, ssl=True)

    async def run():
        redirect = b"HTTP/1.1 307 Temporary Redirect\r\nLocation: https://other.invalid/\r\n\r\n"
        async with provider(monkeypatch, redirect) as fake:
            async with attempt(monkeypatch) as one, attempt(monkeypatch) as two:
                assert one["ANTHROPIC_BASE_URL"] != two["ANTHROPIC_BASE_URL"]
                for bad in [
                    {"token": two["ANTHROPIC_AUTH_TOKEN"]},
                    {"token": ""},
                    {"method": "GET"},
                    {"method": "CONNECT"},
                    {"path": "/v1/models"},
                    {"path": "/v1/messages?url=https://other.invalid"},
                    {"path": "https://api.anthropic.com/v1/messages"},
                    {"path": "//other.invalid/v1/messages"},
                    {"path": "/v1/messages/../files"},
                    {"extra": "Upgrade: websocket\r\n"},
                    {"extra": "Connection: upgrade\r\n"},
                    {"extra": "Transfer-Encoding: chunked\r\n"},
                    {"extra": "Authorization: Bearer duplicate\r\n"},
                    {"length": transport._MAX_BODY + 1},
                ]:
                    reader, writer = await send(one, **bad)
                    assert (await reader.read()).startswith(b"HTTP/1.1 403 "), bad
                    writer.close()
                assert not fake.requests
                reader, writer = await send(one, path="/v1/messages/count_tokens")
                reply = await reader.read()
                writer.close()
                assert reply.startswith(b"HTTP/1.1 502 ") and b"other.invalid" not in reply
                assert len(fake.requests) == 1
                assert fake.requests[0][0].startswith(b"POST /v1/messages/count_tokens ")

    asyncio.run(asyncio.wait_for(run(), 10))


def test_redaction(platform, monkeypatch, capsys, caplog):
    def check_start():
        git = Mock()
        git.current_branch.return_value = "main"
        git.dirty_paths.return_value = []
        monkeypatch.setattr(preflight.shutil, "which", lambda program: program)
        preflight.check_start(
            git, Mock(binary="bd"), "main", Mock(), preflight.CodeGraphMode.OFF,
            isolation_probe=lambda repo: True,
        )

    async def run():
        error = b"HTTP/1.1 401 Unauthorized\r\nX-Error: " + _KEY.encode() + b"\r\n\r\n" + _KEY.encode()
        async with provider(monkeypatch, error), attempt(monkeypatch) as env:
            assert set(env) == {"ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN"}
            assert _KEY not in repr(env)
            reader, writer = await send(env)
            reply = await reader.read()
            writer.close()
            assert reply.startswith(b"HTTP/1.1 401 ")
            assert _KEY.encode() not in reply
            assert env["ANTHROPIC_AUTH_TOKEN"].encode() not in reply

    asyncio.run(asyncio.wait_for(run(), 10))
    check_start()
    monkeypatch.setenv("ANTHROPIC_API_KEY", _KEY + "\r\ninvalid")
    with pytest.raises(TransportError, match="ANTHROPIC_API_KEY") as error:
        transport.probe_transport()
    assert _KEY not in str(error.value)
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    with pytest.raises(preflight.StartupError, match="ANTHROPIC_API_KEY"):
        check_start()
    monkeypatch.setenv("ANTHROPIC_API_KEY", _KEY)

    async def fail(*args, **kwargs):
        raise OSError(_KEY)

    monkeypatch.setattr(asyncio, "start_server", fail)
    with pytest.raises(preflight.StartupError, match="probe failed") as error:
        check_start()
    assert _KEY not in str(error.value) + repr(capsys.readouterr()) + caplog.text
