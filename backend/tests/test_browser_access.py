from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from app import config
from app.api import routes, ws
from app.api.auth import auth_middleware


ORIGIN = "https://bitvault.test"
VISITOR = "192.0.2.20"
BROWSER = {"X-BitVault-Browser": "1"}
API = {"Authorization": "Bearer script-token"}


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr(config, "API_TOKEN", "script-token")
    app = FastAPI()
    app.middleware("http")(auth_middleware)
    app.include_router(ws.router)
    app.state.svc = SimpleNamespace(
        venue="paper", env="live", inst_id="BTC-USDT", has_key=lambda: True,
        risk=SimpleNamespace(status=lambda venue: {"venue": venue}),
        data=SimpleNamespace(tickers={}, status={}),
        account=None, public_client=None, private_ws=None, public_ws=None, business_ws=None,
        strategy_registry=lambda: {},
    )
    app.add_api_route("/api/status", routes.status, methods=["GET"])

    @app.get("/api/keys")
    def keys():
        return []

    @app.post("/api/venue")
    def switch(body: dict):
        app.state.svc.venue = body["venue"]
        return {"venue": body["venue"]}

    return app


@pytest.mark.parametrize("peer", ["192.0.2.10", "2001:db8::1"])
def test_authorized_proxy_uses_both_venues_without_an_app_session(app, peer):
    proxy = ProxyHeadersMiddleware(app, trusted_hosts="127.0.0.1")
    forwarded = {"X-Forwarded-For": peer, "X-Forwarded-Proto": "https"}
    with TestClient(proxy, base_url="http://bitvault.test", client=("127.0.0.1", 1000),
                    headers={**forwarded, **BROWSER, **API}) as browser:
        response = browser.get("/api/status")
        assert response.json()["can_operate"]
        assert response.headers["cache-control"] == "private, no-store"
        assert "set-cookie" not in response.headers
        private = browser.get("/api/keys")
        assert private.is_success
        assert private.headers["cache-control"] == "private, no-store"
        write = {"Origin": ORIGIN}
        assert browser.post("/api/venue", headers=write, json={"venue": "okx"}).status_code == 400
        assert browser.post("/api/venue", headers=write, json={"venue": "okx", "confirm": True}).is_success
        assert browser.get("/api/status").json()["venue"] == "okx"
        with browser.websocket_connect("ws://bitvault.test/ws", headers=write) as stream:
            assert stream.receive_json()["topic"] == "snapshot"


def test_proxy_source_alone_is_not_authorization(app):
    proxy = ProxyHeadersMiddleware(app, trusted_hosts="127.0.0.1")
    forwarded = {"X-Forwarded-For": VISITOR, "X-Forwarded-Proto": "https", "Origin": ORIGIN, **BROWSER}
    with TestClient(proxy, base_url="http://bitvault.test", client=("127.0.0.1", 1000),
                    headers=forwarded) as browser:
        assert browser.get("/api/status").json()["can_operate"] is False
        assert browser.get("/api/keys").status_code == 401
        assert browser.post("/api/venue", json={"venue": "okx", "confirm": True}).status_code == 401


def test_public_browser_cannot_use_private_apis_or_stream(app):
    proxy = ProxyHeadersMiddleware(app, trusted_hosts="127.0.0.1")
    misleading = {"X-Forwarded-For": "127.0.0.1", "Origin": ORIGIN, **BROWSER}
    with TestClient(proxy, base_url=ORIGIN, client=(VISITOR, 1000), headers=misleading) as public:
        assert public.get("/api/status").json()["can_operate"] is False
        assert public.get("/api/keys").status_code == 401
        assert public.post("/api/venue", json={"venue": "okx", "confirm": True}).status_code == 401
        with pytest.raises(WebSocketDisconnect):
            with public.websocket_connect("wss://bitvault.test/ws"):
                pass
        assert public.get("/api/keys", headers=API).is_success
        with public.websocket_connect("wss://bitvault.test/ws?token=script-token") as stream:
            assert stream.receive_json()["topic"] == "snapshot"


def test_local_browser_and_vite_proxy_need_no_token(app, monkeypatch):
    monkeypatch.setattr(config, "API_TOKEN", "")
    with TestClient(app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 1000),
                    headers=BROWSER) as local:
        assert local.get("/api/status").json()["can_operate"]
        assert local.get("/api/keys").is_success
        assert local.get("/api/keys", headers={"X-Forwarded-For": VISITOR}).status_code == 401
        assert local.get("/api/keys", headers={"Host": "other.test"}).status_code == 401
        vite_origin = {"Origin": "http://localhost:5173"}
        assert local.post("/api/venue", headers=vite_origin, json={"venue": "paper", "confirm": True}).is_success
        with local.websocket_connect("ws://127.0.0.1:8000/ws", headers=vite_origin) as stream:
            assert stream.receive_json()["topic"] == "snapshot"
