import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app import config
from app.api import browser_sessions as sessions, ws
from app.api.auth import auth_middleware
from app.api import routes
from app.brain.autopilot import Autopilot
from app.main import Services
from conftest import FakeRisk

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
        assert phone.post("/api/brain/config?confirm=true", headers=BROWSER, json={"leverage": 3}).status_code == 403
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


def test_paper_driver_controls_work_only_on_the_active_simulator(app, fresh_db):
    app.include_router(routes.router)
    svc = Services.__new__(Services)
    svc.venue, svc.inst_id = "paper", "ETH-USDT"
    svc.risk = FakeRisk()
    svc.risk.lever_cap = 10
    svc.data = SimpleNamespace(is_supported=lambda inst: inst in ("ETH-USDT", "BTC-USDT"),
                               set_active_inst=AsyncMock())
    svc.brain = Autopilot(svc.data, None, svc.risk)
    svc.brain.bind_svc(svc)
    app.state.svc = svc
    with TestClient(app, base_url=ORIGIN) as driver:
        code = driver.post("/api/browser/pair", headers=BROWSER).json()["code"]
        assert driver.post("/api/browser/approve", headers=API, json={"code": code, "role": "paper_control"}).is_success
        assert driver.get("/api/browser/session").json()["role"] == "paper_control"
        assert driver.get("/api/orders?venue=paper").is_success
        assert driver.post("/api/brain/config", headers=BROWSER, json={"leverage": 3}).status_code == 400
        def change(path, **parameters):
            return driver.post("/api/" + path, headers=BROWSER, json={"confirm": True, **parameters})
        assert change("brain/autopilot/start").is_success and svc.brain.config()["enabled"]
        assert change("instrument", inst_id="BTC-USDT").is_success
        assert svc.inst_id == fresh_db.get_setting("system_inst_id") == "BTC-USDT"
        assert not svc.brain.config()["enabled"]
        assert change("brain/config", mode="sprint", leverage=7, period="15m").is_success
        cfg = fresh_db.get_setting("autopilot_config_paper")
        assert (cfg["mode"], cfg["leverage"], cfg["period"]) == ("sprint", 7, "15m")
        assert change("brain/autopilot/start").is_success and svc.brain.config()["enabled"]
        assert change("brain/autopilot/stop").is_success and not svc.brain.config()["enabled"]
        assert svc.brain.is_running()
        assert change("brain/config", leverage=11).status_code == 400
        assert change("brain/config", mode="other").status_code == 400
        assert change("brain/config", daily_loss_limit_usdt=0).status_code == 403
        assert change("brain/autopilot/start", leverage=200).status_code == 403
        assert driver.post("/api/brain/config?confirm=true", headers={"origin": ORIGIN}, json={"leverage": 6}).status_code == 403
        for path in ("venue", "keys", "order/place", "risk/rules", "paper/reset", "browser/approve"):
            assert change(path).status_code == 403
        assert driver.get("/api/orders?venue=okx").status_code == 403
        svc.venue = "okx"
        for path, fields in (("instrument", {"inst_id": "ETH-USDT"}), ("brain/config", {"leverage": 3}),
                             ("brain/autopilot/start", {}), ("brain/autopilot/stop", {})):
            assert change(path, **fields).status_code == 403
        assert svc.inst_id == "BTC-USDT" and fresh_db.get_setting("autopilot_config_okx") is None
        assert driver.post("/api/brain/config?confirm=true&venue=paper", headers=API, json={"leverage": 3}).status_code == 409
