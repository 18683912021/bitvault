"""账户切换不能把待确认订单、恢复仓位或已断开的实盘转到模拟账本。"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app import main
from app.api import routes


def service_for_route(monkeypatch, venue="paper"):
    s = SimpleNamespace(venue=venue, inst_id="ETH-USDT", has_real_positions=lambda: False,
                        data=SimpleNamespace(is_supported=lambda _: True))
    s.brain = SimpleNamespace(_opening=False, _deciding=False, _close_locks={},
                              _save_trade_state=Mock(), on_venue_switch=Mock())

    def switch(want, force=False):
        s.venue = want
        return want

    s.set_venue = Mock(side_effect=switch)
    s.set_instrument = Mock(return_value="BTC-USDT")
    monkeypatch.setattr(routes, "svc", lambda _: s)
    return s


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("flag", ["_opening", "_deciding", "_managing"])
def test_switch_cannot_interrupt_execution_even_with_force(fresh_db, monkeypatch, force, flag):
    s = service_for_route(monkeypatch)
    setattr(s.brain, flag, True)
    response = asyncio.run(routes.set_venue(None, {"venue": "okx", "force": force}))
    assert response.status_code == 409 and s.venue == "paper"
    s.set_venue.assert_not_called()


@pytest.mark.parametrize("flag", ["_opening", "_deciding", "_managing"])
def test_instrument_cannot_change_during_execution(fresh_db, monkeypatch, flag):
    s = service_for_route(monkeypatch)
    setattr(s.brain, flag, True)
    response = asyncio.run(routes.set_instrument_route(None, {"inst_id": "BTC-USDT", "force": True}))
    assert response.status_code == 409
    s.set_instrument.assert_not_called()


def test_switch_cannot_interrupt_close_lock(fresh_db, monkeypatch):
    async def run():
        s = service_for_route(monkeypatch)
        lock = asyncio.Lock()
        await lock.acquire()
        s.brain._close_locks["ETH-USDT"] = lock
        response = await routes.set_venue(None, {"venue": "okx", "force": True})
        assert response.status_code == 409
        response = await routes.set_instrument_route(None, {"inst_id": "BTC-USDT", "force": True})
        assert response.status_code == 409
        lock.release()
    asyncio.run(run())


@pytest.mark.parametrize("state", ["pending_submit", "live", "partially_filled", "unknown"])
@pytest.mark.parametrize("source", ["autopilot:open", "autopilot:close"])
def test_switch_refuses_pending_order_after_restart(fresh_db, monkeypatch, state, source):
    s = service_for_route(monkeypatch)
    fresh_db.execute("INSERT INTO orders (cl_ord_id,inst_id,side,sz,state,source,venue,created_at,updated_at)"
                     " VALUES (?,?,?,?,?,?,?,?,?)",
                     ("pending", "ETH-USDT", "buy", .1, state, source, "paper", 1, 1))
    response = asyncio.run(routes.set_venue(None, {"venue": "okx", "force": True}))
    assert response.status_code == 409
    s.set_venue.assert_not_called()
    response = asyncio.run(routes.set_instrument_route(None, {"inst_id": "BTC-USDT", "force": True}))
    assert response.status_code == 409
    s.set_instrument.assert_not_called()


def test_switch_saves_old_runtime_before_restoring_new_one(fresh_db, monkeypatch):
    s = service_for_route(monkeypatch)
    seen = []
    s.brain._save_trade_state.side_effect = lambda: seen.append(("save", s.venue))
    s.brain.on_venue_switch.side_effect = lambda: seen.append(("restore", s.venue))
    response = asyncio.run(routes.set_venue(None, {"venue": "okx"}))
    assert response["ok"] and seen == [("save", "paper"), ("restore", "okx")]


def test_force_position_confirmation_still_allows_idle_switch(fresh_db, monkeypatch):
    s = service_for_route(monkeypatch, venue="okx")
    s.has_real_positions = lambda: True
    assert asyncio.run(routes.set_venue(None, {"venue": "paper"})).status_code == 409
    assert asyncio.run(routes.set_venue(None, {"venue": "paper", "force": True}))["ok"]


def test_startup_restores_correct_venue_before_autopilot_runs(fresh_db, monkeypatch):
    class Socket:
        def __init__(self, *args, **kwargs):
            pass
        def set_channels(self, channels):
            pass
        async def start(self):
            pass

    monkeypatch.setattr(main, "OkxWebSocket", Socket)
    monkeypatch.setattr(main, "PaperEngine", lambda *a: SimpleNamespace(start=AsyncMock()))
    monkeypatch.setattr(main, "StrategyManager", lambda **kw: SimpleNamespace(start=AsyncMock()))
    started = []

    async def record_start(brain):
        started.append((brain.venue, dict(brain.positions)))

    monkeypatch.setattr(main.Autopilot, "start", record_start)
    paper_pos = {"ETH-USDT": {"marker": "paper"}}
    live_pos = {"BTC-USDT": {"marker": "okx"}}
    fresh_db.set_setting("system_venue", "okx")
    fresh_db.set_setting("autopilot_runtime_paper", {"positions": paper_pos})
    fresh_db.set_setting("autopilot_runtime_okx", {"positions": live_pos})

    async def run():
        s = main.Services()
        s.public_client.sync_time = AsyncMock()
        s.data = SimpleNamespace(load_instruments=AsyncMock(), start_instrument_refresh=AsyncMock(),
            start_rest_fallback=AsyncMock(), is_supported=lambda _: True,
            subscribe_public_channels=lambda: [], subscribe_business_channels=lambda: [],
            on_ws_message=AsyncMock())
        s._time_loop = AsyncMock()
        s._forecast_loop = AsyncMock()
        await s.start_base()
        await s.public_client.aclose()
        assert s.venue == "okx"
        assert started == [("okx", live_pos)]
        assert fresh_db.get_setting("autopilot_runtime_paper")["positions"] == paper_pos
    asyncio.run(run())


def test_disconnect_does_not_change_real_account_identity(fresh_db):
    async def run():
        s = main.Services()
        s.venue = "okx"
        fresh_db.set_setting("system_venue", "okx")
        s.brain = SimpleNamespace(positions={"BTC-USDT": {"sz": .1}})
        await s.disconnect_private()
        assert s.venue == "okx" and fresh_db.get_setting("system_venue") == "okx"
        assert s.brain.positions["BTC-USDT"]["sz"] == .1
        await s.public_client.aclose()
    asyncio.run(run())
