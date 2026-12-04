"""风控的执行器、持久状态和并发开仓窗口必须按 venue 隔离。"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.risk.risk_engine import RiskBlocked, RiskEngine
from app.strategy.manager import StrategyManager, InstanceContext


def executor():
    return SimpleNamespace(cancel_all_orders=AsyncMock(return_value=2),
                           close_all_positions=AsyncMock(return_value=1),
                           summary=lambda: {"equity": 10_000, "positions": []})


def order(risk, venue, reduce=False):
    risk.check_pretrade(inst_id="BTC-USDT", side="buy", sz=1, px=100,
                        notional=100, reduce_only=reduce, source="test", venue=venue)


@pytest.mark.parametrize("venue,other", [("paper", "okx"), ("okx", "paper")])
def test_auto_breaker_locks_immediately_and_flattens_only_own_venue(fresh_db, venue, other):
    async def run():
        risk = RiskEngine()
        risk.paper, risk.oms = executor(), executor()
        risk.manager = SimpleNamespace(halt_all=AsyncMock())
        risk.on_equity(10_000, avail=10_000, venue=venue)
        risk.on_equity(7_000, avail=7_000, venue=venue)
        # 任务尚未获得事件循环运行机会，开仓已同步被禁止。
        assert risk.is_halted(venue)
        assert not risk.is_halted(other)
        with pytest.raises(RiskBlocked):
            order(risk, venue)
        order(risk, venue, reduce=True)
        order(risk, other)
        with pytest.raises(RiskBlocked, match="正在执行"):
            await risk.resume(venue=venue)
        await asyncio.sleep(0)
        active = risk.paper if venue == "paper" else risk.oms
        inactive = risk.oms if venue == "paper" else risk.paper
        active.cancel_all_orders.assert_awaited_once()
        active.close_all_positions.assert_awaited_once()
        inactive.cancel_all_orders.assert_not_called()
        inactive.close_all_positions.assert_not_called()
        risk.manager.halt_all.assert_awaited_once_with(risk.halt_reason(venue), venue=venue)
        assert RiskEngine().is_halted(venue), "重启后暂停必须保留"
        assert risk.state[f"{venue}_peak_equity"] == 10_000
    asyncio.run(run())


@pytest.mark.parametrize("venue", ["paper", "okx"])
def test_zero_equity_triggers_from_existing_baseline(fresh_db, venue):
    risk = RiskEngine()
    risk.on_equity(10_000, avail=10_000, venue=venue)
    if venue == "okx":
        risk.on_account({"summary": {"totalEq": "0", "details": []}})
    else:
        risk.on_equity(0, avail=0, venue=venue)
    assert risk.is_halted(venue)
    assert risk.state[f"{venue}_peak_equity"] == 10_000


def test_empty_account_without_baseline_is_not_a_loss(fresh_db):
    risk = RiskEngine()
    risk.on_equity(0, avail=0, venue="okx")
    assert not risk.is_halted("okx")


def test_reduce_hint_and_zero_available_balance_are_venue_local(fresh_db):
    risk = RiskEngine()
    risk.update_rule("auto_reduce_liq", {"margin_ratio_warn": .10,
                                        "margin_ratio_danger": .05}, True)
    risk.on_equity(10_000, avail=800, venue="paper")
    risk.on_equity(10_000, avail=10_000, venue="okx")
    assert risk.reduce_hint("paper")
    assert not risk.reduce_hint("okx")
    assert risk.status("paper")["reduce_hint"]
    risk.on_account({"summary": {"totalEq": "10000", "details": [
        {"ccy": "USDT", "availBal": "0", "cashBal": "10000"}]}})
    assert risk.is_halted("okx")
    assert not risk.is_halted("paper")


def test_legacy_halt_stays_closed_until_each_venue_is_resumed(fresh_db):
    fresh_db.set_setting("risk_state", {"halted": True, "halt_reason": "legacy",
                                        "reduce_hint": True})
    risk = RiskEngine()
    assert risk.is_halted("paper") and risk.is_halted("okx")
    assert risk.reduce_hint("paper") and risk.reduce_hint("okx")
    asyncio.run(risk.resume(venue="paper"))
    assert not risk.is_halted("paper")
    assert risk.is_halted("okx")
    assert risk.halt_reason("okx") == "legacy"
    restarted = RiskEngine()
    assert restarted.is_halted("okx") and not restarted.is_halted("paper")


def test_manual_kill_halts_before_await_and_resume_cannot_race(fresh_db):
    async def run():
        risk = RiskEngine()
        risk.paper, risk.oms = executor(), executor()
        entered, finish = asyncio.Event(), asyncio.Event()

        async def cancel():
            entered.set()
            await finish.wait()
            return 1

        risk.paper.cancel_all_orders = AsyncMock(side_effect=cancel)
        task = asyncio.create_task(risk.kill_switch(venue="paper"))
        await entered.wait()
        assert risk.is_halted("paper") and not risk.is_halted("okx")
        with pytest.raises(RiskBlocked):
            order(risk, "paper")
        with pytest.raises(RiskBlocked):
            await risk.resume(venue="paper")
        assert (await risk.kill_switch(venue="paper"))["breaker_in_progress"]
        finish.set()
        report = await task
        assert report["venue"] == "paper" and not report["errors"]
        risk.paper.close_all_positions.assert_awaited_once()
        risk.oms.close_all_positions.assert_not_called()
        await risk.resume(venue="paper")
        assert not risk.is_halted("paper")
    asyncio.run(run())


def test_missing_paper_executor_never_falls_back_to_oms(fresh_db):
    risk = RiskEngine()
    risk.oms = executor()
    report = asyncio.run(risk.circuit_breaker("test", venue="paper"))
    assert report["errors"] and risk.is_halted("paper")
    risk.oms.close_all_positions.assert_not_called()


def test_manager_halt_filters_runtime_venue(fresh_db):
    risk = RiskEngine()
    manager = StrategyManager(None, risk, None, None)
    paper, live = AsyncMock(), AsyncMock()
    manager.runtimes = {
        101: {"strategy": paper, "ctx": InstanceContext(manager, 101, "paper")},
        102: {"strategy": live, "ctx": InstanceContext(manager, 102, "live")},
    }
    asyncio.run(manager.halt_all("paper loss", venue="paper"))
    paper.on_stop.assert_awaited_once()
    live.on_stop.assert_not_called()
    assert 102 in manager.runtimes and 101 not in manager.runtimes


def test_manual_risk_routes_use_current_service_venue(fresh_db, monkeypatch):
    from app.api import routes
    risk = SimpleNamespace(kill_switch=AsyncMock(return_value={}), resume=AsyncMock())
    monkeypatch.setattr(routes, "svc", lambda request: SimpleNamespace(risk=risk, venue="paper"))
    asyncio.run(routes.kill_switch(None))
    asyncio.run(routes.risk_resume(None))
    risk.kill_switch.assert_awaited_once_with(venue="paper")
    risk.resume.assert_awaited_once_with(venue="paper")
