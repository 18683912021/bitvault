import time
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app import config
from app.api import browser_sessions as sessions, ws
from app.api.auth import auth_middleware

ORIGIN = "https://bitvault.test"
BROWSER = {"origin": ORIGIN, "x-bitvault-browser": "1"}
API = {"authorization": "Bearer test-owner-secret"}


@pytest.fixture
def app(fresh_db, monkeypatch):
    monkeypatch.setattr(config, "API_TOKEN", "test-owner-secret")
    service = FastAPI()
    service.middleware("http")(auth_middleware)
    service.include_router(sessions.router)
    service.include_router(ws.router)
    service.state.svc = SimpleNamespace(data=SimpleNamespace(tickers={}), env="none", venue="paper",
                                        risk=SimpleNamespace(status=lambda _: {}))
    for path in ("/api/orders", "/api/paper/account", "/api/keys"):
        service.add_api_route(path, lambda: {"ok": True}, methods=["GET"])
    service.add_api_route("/api/risk/rules", lambda: {"ok": True}, methods=["POST"])
    return service


def test_pairing_is_device_bound_one_time_and_limited_to_paper(app):
    with TestClient(app, base_url=ORIGIN) as phone, TestClient(app, base_url=ORIGIN) as pc:
        assert phone.get("/api/browser/session").json() == {"role": "guest"}
        assert phone.get("/api/orders?venue=paper").status_code == 401
        assert phone.post("/api/browser/pair").status_code == 403
        pair = phone.post("/api/browser/pair", headers=BROWSER)
        cookie = pair.headers["set-cookie"].lower()
        assert all(flag in cookie for flag in ("httponly", "secure", "samesite=strict", "path=/"))
        assert phone.post("/api/browser/pair", headers=BROWSER).json() == pair.json()
        body = {"code": pair.json()["code"]}
        assert phone.post("/api/browser/approve", headers=BROWSER, json=body).status_code == 401
        assert pc.post("/api/browser/approve", headers=API, json=body).is_success
        assert pc.post("/api/browser/approve", headers=API, json=body).status_code == 400
        assert pc.get("/api/browser/session").json()["role"] == "guest"
        assert phone.get("/api/browser/session").json()["role"] == "paper_read"
        assert phone.get("/api/paper/account").is_success
        assert phone.get("/api/orders?venue=paper").is_success
        for path in ("/api/orders", "/api/orders?venue=okx", "/api/orders?venue=okx&venue=paper", "/api/keys"):
            assert phone.get(path).status_code == 403
        assert phone.post("/api/risk/rules?confirm=true", headers=BROWSER).status_code == 403
        assert phone.post("/api/browser/approve", headers=BROWSER, json=body).status_code == 403
        with pytest.raises(WebSocketDisconnect), phone.websocket_connect("wss://bitvault.test/ws", headers=BROWSER):
            pass
        assert phone.post("/api/browser/logout", headers=BROWSER).is_success
        assert phone.get("/api/orders?venue=paper").status_code == 401


def test_owner_migration_origin_confirm_and_expiry(app, fresh_db):
    with TestClient(app, base_url=ORIGIN) as pc:
        assert pc.post("/api/browser/migrate", headers=BROWSER).status_code == 401
        r = pc.post("/api/browser/migrate", headers={**API, **BROWSER})
        assert r.json()["role"] == "operator"
        assert pc.get("/api/keys").is_success
        assert pc.post("/api/risk/rules?confirm=true", headers={**BROWSER, "origin":"https://other.test"}).status_code == 403
        assert pc.post("/api/risk/rules?confirm=true", headers={"origin":ORIGIN}).status_code == 403
        assert pc.post("/api/risk/rules", headers=BROWSER, json={}).status_code == 400
        assert pc.post("/api/risk/rules", headers=BROWSER, json={"confirm":True}).is_success
        with pytest.raises(WebSocketDisconnect), pc.websocket_connect("wss://bitvault.test/ws", headers={"origin":"https://other.test"}):
            pass
        with pc.websocket_connect("wss://bitvault.test/ws", headers=BROWSER) as stream:
            assert stream.receive_json()["topic"] == "snapshot"
        assert pc.post("/api/browser/migrate", headers=BROWSER).status_code == 401
        fresh_db.execute_count("UPDATE browser_sessions SET expires_at=?", (int(time.time()) - 1,))
        assert pc.get("/api/browser/session").json() == {"role": "guest"}
        assert pc.get("/api/keys").status_code == 401


def test_expired_pair_and_rotated_service_credential(app, fresh_db, monkeypatch):
    with TestClient(app, base_url=ORIGIN) as pc:
        code = pc.post("/api/browser/pair", headers=BROWSER).json()["code"]
        fresh_db.execute_count("UPDATE browser_sessions SET expires_at=0")
        assert not sessions.approve_code(code, "operator")
        assert pc.post("/api/browser/migrate", headers={**API, **BROWSER}).is_success
        monkeypatch.setattr(config, "API_TOKEN", "new-owner-secret")
        assert pc.get("/api/browser/session").json() == {"role": "guest"}
        assert pc.get("/api/keys", headers=API).status_code == 401
