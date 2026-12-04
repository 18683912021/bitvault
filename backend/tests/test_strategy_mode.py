# 实验开关（strategy_mode）回归：
# official = 生产行为 100% 不变；research_pullback 仅放开 pullback 准入，后链全复用。
import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.brain.autopilot import _setup_gate, _format_dec_report, Autopilot
from app.brain.signal_engine import RESEARCH_PULLBACK_HTF
from conftest import FakeRisk


class FakeData:
    def bars_from_db(self, *a, **k):
        return []
    def last_price(self, *a, **k):
        return 0.0


def test_official_gate_behavior_unchanged():
    """official：与生产完全一致（seed 默认也必须是 official）。"""
    # 默认 cfg 的 strategy_mode
    cfg = {"require_setup": True, "setup_filter": "breakout_retest", "strategy_mode": "official"}
    assert _setup_gate("none", True, "breakout_retest", "official") == "无形态(require_setup)"
    assert _setup_gate("pullback", True, "breakout_retest", "official") == "非指定形态(需breakout_retest)"
    assert _setup_gate("breakout_retest", True, "breakout_retest", "official") is None


def test_research_pullback_only_opens_setup_gate():
    """research：pullback 放行进入后续全链；其余规则等同 official。"""
    cfg = {"require_setup": True, "setup_filter": "breakout_retest", "strategy_mode": "research_pullback"}
    assert _setup_gate("pullback", True, "breakout_retest", "research_pullback") is None, \
        "实验模式必须放行 pullback"
    # none 仍被 require_setup 拦；未指定的其它形态仍然不放行
    assert _setup_gate("none", True, "breakout_retest", "research_pullback") == "无形态(require_setup)"
    assert _setup_gate("range", True, "breakout_retest", "research_pullback") is not None


def test_config_defaults_official():
    """默认配置必须是 official（绝不以实验模式替身生产）。"""
    ap = Autopilot.__new__(Autopilot)          # 跳过构造（只测 config 默认表）
    import io as _io
    import inspect
    src = inspect.getsource(Autopilot.config)
    assert '"strategy_mode": "official"' in src


@pytest.mark.asyncio
async def test_htf_experiment_config_and_start_are_paper_only(fresh_db, monkeypatch):
    from unittest.mock import AsyncMock
    from app.api.routes import autopilot_start, brain_update_config

    brain = Autopilot(FakeData(), None, FakeRisk())
    svc = SimpleNamespace(venue="paper", brain=brain, risk=brain.risk)
    brain.bind_svc(svc)
    monkeypatch.setattr(brain, "start", AsyncMock())
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(svc=svc)))
    config = {"strategy_mode": RESEARCH_PULLBACK_HTF}
    assert (await brain_update_config(req, config))["config"]["enabled"] is False
    assert (await autopilot_start(req))["config"]["strategy_mode"] == RESEARCH_PULLBACK_HTF
    svc.venue = "okx"
    for endpoint in (brain_update_config, autopilot_start):
        with pytest.raises(HTTPException) as error:
            await endpoint(req, config)
        assert error.value.status_code == 400
    assert brain.config()["strategy_mode"] == "official" and not brain.config()["enabled"]
    assert fresh_db.get_setting("autopilot_config_paper")["strategy_mode"] == RESEARCH_PULLBACK_HTF
    brain.start.assert_awaited_once()


def test_autopilot_status_exposes_mode():
    ap = Autopilot.__new__(Autopilot)
    ap.svc = type("S", (), {"venue": "paper", "inst_id": "BTC-USDT"})()
    ap.config = lambda: {"enabled": True, "period": "5m", "mode": "normal", "leverage": 2,
                         "strategy_mode": "research_pullback"}
    ap.is_running = lambda: True
    ap.last_factors = {"regime": "range"}
    ap.last_action = "flat"
    ap.positions = {}
    ap._dust_notes = {}          # 新增状态：无法下单平掉的残仓（见 test_position_dust.py）
    ap.throttle_status = lambda: {}
    ap.risk = None
    st = ap.status()
    assert st["strategy_mode"] == "research_pullback"
    assert st["inst_id"] == "BTC-USDT"


def test_journal_columns_include_mode_and_guards(fresh_db):
    cols = {r[1] for r in fresh_db._conn.execute("PRAGMA table_info(trade_journal)").fetchall()}
    assert "strategy_mode" in cols
    assert "guards_json" in cols


def test_wait_payload_records_block_layer(fresh_db):
    """Exercise decisions; source layout is not a behavioral contract."""
    import asyncio
    import json
    import time
    from conftest import FakeRisk
    from app.paper.paper_engine import PaperEngine
    from test_position_dust import FakeData, ETH, _ap, _fund
    _fund(fresh_db)
    data = FakeData([ETH], last=2600)
    ap = _ap(data, PaperEngine(data, FakeRisk()))
    ap._htf_context = lambda period: ("range", "range")
    ap._htf_d1 = lambda period: "range"
    now = int(time.time()*1000)
    bars = [{"ts":now-(65-i)*300000,"o":2600,"h":2602,"l":2598,"c":2600,"vol":100} for i in range(65)]
    for expected, candles in [("data_insufficient", []), ("stale_data", bars[:-5]), ("setup_or_gate", bars)]:
        ap._recent_candles = lambda period: candles
        asyncio.run(ap._decide_and_act())
        row = fresh_db.query_one("SELECT payload_json FROM signals ORDER BY id DESC LIMIT 1")
        assert json.loads(row["payload_json"])["block_layer"] == expected
        assert not ap._deciding
    assert fresh_db.query_one("SELECT COUNT(*) n FROM orders")["n"] == 0
