import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from app.exchange import okx_ws


class LoginSocket:
    def __init__(self, *replies):
        self.replies = iter(replies)
        self.sent = []

    async def send(self, payload):
        self.sent.append(json.loads(payload)["op"])

    async def recv(self):
        return json.dumps(next(self.replies))

    async def close(self):
        pass

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await asyncio.Future()


def make_client(on_status):
    key = SimpleNamespace(api_key="key", secret="secret", passphrase="phrase", _time_offset_ms=0)
    client = okx_ws.OkxWebSocket("wss://example.com", client=key, on_status=on_status)
    client.set_channels([{"channel": "account"}])
    return client


def test_private_ws_waits_for_login_after_exchange_notice(monkeypatch):
    socket = LoginSocket({"event": "notice", "code": "64010"}, {"event": "login", "code": "0"})

    @asynccontextmanager
    async def connect(*_args, **_kwargs):
        yield socket

    monkeypatch.setattr(okx_ws, "ws_connect", connect)

    async def run():
        ready = asyncio.Event()
        events = []

        def on_status(status):
            events.append((status, list(socket.sent)))
            if status == "connected":
                ready.set()

        client = make_client(on_status)
        await client.start()
        try:
            await asyncio.wait_for(ready.wait(), timeout=1)
            assert events == [("connected", ["login", "subscribe"])]
        finally:
            await client.stop()
            await asyncio.gather(*client._tasks, return_exceptions=True)

    asyncio.run(run())


@pytest.mark.parametrize("ack", [{"event": "login", "code": "60009"}, {"event": "error", "code": "0"}])
def test_private_ws_rejected_login_backs_off_without_announcing_connected(monkeypatch, ack):
    attempts = []
    statuses = []
    delays = []
    client = make_client(statuses.append)

    @asynccontextmanager
    async def connect(*_args, **_kwargs):
        socket = LoginSocket(ack)
        attempts.append(socket)
        yield socket

    async def sleep(delay):
        delays.append(delay)
        if len(delays) == 3:
            client._stopping = True

    monkeypatch.setattr(okx_ws, "ws_connect", connect)
    monkeypatch.setattr(okx_ws.asyncio, "sleep", sleep)
    asyncio.run(client._run())

    assert delays == [1, 2, 4]
    assert statuses == ["login_failed", "reconnecting"] * 3
    assert [socket.sent for socket in attempts] == [["login"]] * 3
