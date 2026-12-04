"""Paper account money conservation and venue-local emergency operations."""
import asyncio

import pytest

from app import config
from app.market.data_service import DataService
from app.core.trading_product import resolve_trading_product
from app.paper.paper_engine import PaperEngine
from app.paper.forward_validation import ANCHOR_KEY, forward_pnl
from app.risk.risk_engine import RiskBlocked
from conftest import FakeRisk


class Market(DataService):
    def __init__(self, ct_val=.0001):
        self.instruments = {
            "BTC-USDT": {"instId": "BTC-USDT", "instType": "SPOT", "ctVal": 0.,
                         "tickSz": .01, "lotSz": .000001, "minSz": .000001},
            "BTC-USDT-SWAP": {"instId": "BTC-USDT-SWAP", "instType": "SWAP", "ctVal": ct_val,
                              "tickSz": .1, "lotSz": 1., "minSz": 1.},
        }
        self.last = 100000.

    def last_price(self, inst_id, max_age_s=30):
        return self.last


def make_engine(db, ct_val=.0001):
    market = Market(ct_val)
    engine = PaperEngine(market, FakeRisk())
    engine._save({"usdt": 10000., "initial": 10000., "coins": {}, "lev_positions": []})
    return engine, market


def place(engine, side, size, reduce=False, leverage=2, inst_id="BTC-USDT-SWAP", **kwargs):
    return asyncio.run(engine.place_intent({
        "inst_id": inst_id, "side": side, "sz_base": size, "reduce_only": reduce,
        "leverage": leverage, "ord_type": "market", "source": "test", **kwargs,
    }))


def test_forward_pnl_starts_flat_and_waits_for_a_whole_new_round(fresh_db):
    engine, market = make_engine(fresh_db)
    place(engine, "sell", .001)
    place(engine, "buy", .001, True)
    assert forward_pnl()["state"] == "not_started"
    fill_id = fresh_db.query_one("SELECT MAX(id) AS id FROM trades")["id"]
    audit_id = fresh_db.query_one("SELECT MAX(id) AS id FROM audit_logs")["id"]
    start_cash = engine.account()["usdt"]
    fresh_db.set_setting(ANCHOR_KEY, {"after_fill_id": fill_id, "after_audit_id": audit_id,
                                      "opening_cash": start_cash})
    waiting = forward_pnl()
    assert (waiting["state"], waiting["fill_count"], waiting["net_pnl"]) == ("awaiting_fills", 0, None)

    op = place(engine, "sell", .001)
    market.last -= 1000
    first = place(engine, "buy", .0004, True)
    partial = forward_pnl()
    assert partial["state"] == "open" and partial["closed_rounds"] == 0
    assert partial["net_pnl"] is None and partial["flat_cash_change"] is None
    last = place(engine, "buy", .0006, True)
    report = forward_pnl()
    gross = (op["avg_px"] - first["avg_px"]) * .0004 + (op["avg_px"] - last["avg_px"]) * .0006
    fees = op["fee"] + first["fee"] + last["fee"]
    assert (report["state"], report["fill_count"], report["closed_rounds"]) == ("verified", 3, 1)
    assert report["opening_fees"] == pytest.approx(op["fee"])
    assert report["closing_fees"] == pytest.approx(first["fee"] + last["fee"])
    assert report["net_pnl"] == pytest.approx(gross - fees)
    assert report["flat_cash_change"] == pytest.approx(report["net_pnl"], abs=1e-8)
    assert report["by_open_source"]["test"]["rounds"] == 1
    assert fresh_db.query_one("SELECT COUNT(*) n FROM audit_logs WHERE action='paper_forward_pnl'")["n"] == 1
    acct = engine.account()
    engine._save(dict(acct, usdt=acct["usdt"] + 1))
    assert forward_pnl()["state"] == "mismatch"
    engine.reset(10000.)
    assert forward_pnl()["state"] == "account_reset"


@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("leverage", [1, 2])
@pytest.mark.parametrize("ct_val", [.0001, .001])
def test_swap_equity_and_settlement_use_contract_value(fresh_db, side, leverage, ct_val):
    engine, market = make_engine(fresh_db, ct_val)
    base_size = 10 * ct_val
    op = place(engine, side, base_size, leverage=leverage)
    assert op["sz"] == 10
    assert op["ct_val"] == ct_val
    assert op["td_mode"] == "isolated"
    assert engine.account()["coins"] == {}
    sign = 1 if side == "buy" else -1
    summary = engine.summary()
    assert summary["positions"][0]["td_mode"] == op["td_mode"]
    expected_upl = sign * (market.last - op["avg_px"]) * base_size
    assert summary["positions"][0]["notional"] == pytest.approx(100000 * base_size)
    assert summary["positions"][0]["upl"] == pytest.approx(expected_upl)
    assert summary["equity"] == pytest.approx(round(10000 - op["fee"] + expected_upl, 2))

    cl = place(engine, "sell" if side == "buy" else "buy", base_size, True, leverage)
    expected_net = sign * (cl["avg_px"] - op["avg_px"]) * base_size - op["fee"] - cl["fee"]
    assert engine.account()["usdt"] == pytest.approx(10000 + expected_net, abs=1e-8)
    assert engine.account()["lev_positions"] == []
    if ct_val == .0001:
        assert expected_net == pytest.approx(-.24)


def test_swap_partial_closes_conserve_margin_and_money(fresh_db):
    engine, market = make_engine(fresh_db)
    op = place(engine, "buy", .001)
    initial_margin = engine.account()["lev_positions"][0]["margin"]
    market.last = 100100.
    first = place(engine, "sell", .0005, True)
    remaining = engine.account()["lev_positions"][0]
    assert remaining["sz"] == 5
    assert remaining["margin"] == pytest.approx(initial_margin / 2)
    market.last = 99950.
    second = place(engine, "sell", .0005, True)
    gross = sum((cl["avg_px"] - op["avg_px"]) * .0005 for cl in [first, second])
    fees = op["fee"] + first["fee"] + second["fee"]
    assert engine.account()["usdt"] == pytest.approx(10000 + gross - fees, abs=1e-8)
    assert engine.account()["lev_positions"] == []


def test_existing_swap_position_recovers_missing_contract_value(fresh_db):
    engine, market = make_engine(fresh_db)
    place(engine, "buy", .001)
    acct = engine.account()
    acct["lev_positions"][0].pop("ct_val")
    engine._save(acct)
    assert engine.summary()["positions"][0]["notional"] == 100.
    market.instruments["BTC-USDT-SWAP"]["ctVal"] = 0.
    with pytest.raises(RiskBlocked, match="ctVal"):
        engine.summary()


@pytest.mark.parametrize("side", ["long", "short"])
def test_legacy_spot_margin_close_infers_existing_position(fresh_db, side):
    engine, market = make_engine(fresh_db)
    engine._save({"usdt": 9990., "initial": 10000., "coins": {}, "lev_positions": [{
        "inst_id": "BTC-USDT", "coin": "BTC", "side": side, "sz": .001,
        "entry_px": 100000., "margin": 10., "leverage": 10, "liq_px": 90000.,
    }]})
    close = place(engine, "sell" if side == "long" else "buy", .001,
                  reduce=True, leverage=1, inst_id="BTC-USDT")
    sign = 1 if side == "long" else -1
    expected = sign * (close["avg_px"] - 100000.) * .001 - close["fee"]
    assert close["leverage"] == 10
    assert close["ct_val"] == 1.
    assert engine.account()["usdt"] == pytest.approx(10000 + expected)
    assert engine.account()["lev_positions"] == []
    assert engine.account()["coins"] == {}


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_liquidation_records_direction_and_contract_units(fresh_db, side):
    engine, _ = make_engine(fresh_db)
    place(engine, side, .001)
    pos = engine.account()["lev_positions"][0]
    engine._check_liquidation("BTC-USDT-SWAP", pos["liq_px"], pos["liq_px"])
    order = fresh_db.query_one("SELECT * FROM orders WHERE ord_type='liquidation'")
    assert order["pos_side"] == ("long" if side == "buy" else "short")
    assert order["reduce_only"] == 1
    assert order["ct_val"] == .0001
    assert order["filled_sz"] == 10
    assert order["avg_px"] == pos["liq_px"]
    assert engine.account()["lev_positions"] == []


def test_cancel_and_close_all_touch_only_paper(fresh_db):
    engine, _ = make_engine(fresh_db)
    fresh_db.execute("INSERT INTO orders (cl_ord_id, inst_id, venue, state) VALUES (?,?,?,?)",
                     ("live-unrelated", "BTC-USDT", "okx", "live"))
    place(engine, "buy", .001, inst_id="BTC-USDT", leverage=1)
    place(engine, "buy", .001, inst_id="BTC-USDT", leverage=3)
    place(engine, "buy", .001, leverage=1)
    place(engine, "sell", .001, leverage=2)
    place(engine, "buy", .001, inst_id="BTC-USDT", leverage=1, ord_type="limit", px=90000.)
    assert asyncio.run(engine.cancel_all_orders()) == 1
    assert asyncio.run(engine.close_all_positions()) == 4
    assert engine.account()["lev_positions"] == []
    assert all(abs(qty) < 1e-12 for qty in engine.account()["coins"].values())
    assert asyncio.run(engine.close_all_positions()) == 0
    assert fresh_db.query_one("SELECT state FROM orders WHERE cl_ord_id='live-unrelated'")["state"] == "live"
    assert fresh_db.query_one("SELECT COUNT(*) AS n FROM orders WHERE source='risk_flatten' AND venue!='paper'")["n"] == 0


@pytest.mark.parametrize("inst_type,leverage,td_mode,kind,expected_mode", [
    ("SPOT", 1, None, "cash", "cash"),
    ("SPOT", 2, None, "margin", "isolated"),
    ("SPOT", 10, None, "margin", "isolated"),
    ("SPOT", 1, "cross", "margin", "cross"),
    ("SWAP", 1, None, "swap", "isolated"),
    ("SWAP", 2, "cross", "swap", "cross"),
])
def test_product_resolution(inst_type, leverage, td_mode, kind, expected_mode):
    product = resolve_trading_product({"instType": inst_type, "lever": "10"}, leverage, td_mode)
    assert product == {"kind": kind, "td_mode": expected_mode, "leverage": leverage}


@pytest.mark.parametrize("available", [None, "", "0", "1", "bad"])
def test_unknown_or_unsupported_margin_cannot_open_but_can_reduce(fresh_db, available):
    engine, market = make_engine(fresh_db)
    market.instruments["BTC-USDT"]["lever"] = available
    with pytest.raises(RiskBlocked, match="禁止借币开仓"):
        place(engine, "sell", .001, inst_id="BTC-USDT")
    assert fresh_db.query_one("SELECT COUNT(*) AS n FROM orders")["n"] == 0
    assert resolve_trading_product(market.instruments["BTC-USDT"], 10, reduce_only=True)["kind"] == "margin"


def test_explicit_cash_cannot_silently_become_margin():
    with pytest.raises(ValueError, match="cash"):
        resolve_trading_product({"instType": "SPOT", "lever": "10"}, 2, "cash")
    with pytest.raises(ValueError, match="上限"):
        resolve_trading_product({"instType": "SPOT", "lever": "3"}, 10)


def test_production_fallback_is_explicitly_unknown_for_margin():
    for spec in DataService._fallback_instruments().values():
        assert "lever" in spec and spec["lever"] is None
        if spec["instType"] == "SPOT":
            with pytest.raises(ValueError, match="禁止借币开仓"):
                resolve_trading_product(spec, 2)


def test_explicit_one_x_margin_can_open_and_close(fresh_db):
    engine, market = make_engine(fresh_db)
    market.instruments["BTC-USDT"]["lever"] = "10"
    op = place(engine, "sell", .001, inst_id="BTC-USDT", leverage=1, td_mode="cross")
    assert op["td_mode"] == "cross" and op["pos_side"] == "short"
    assert engine.account()["coins"] == {}
    cl = place(engine, "buy", .001, True, leverage=1, inst_id="BTC-USDT")
    assert cl["td_mode"] == "cross"
    assert engine.account()["lev_positions"] == []


def test_loaded_instrument_keeps_exchange_margin_capability(fresh_db, monkeypatch):
    monkeypatch.setattr(config.InstrumentRegistry, "supported", set(config.InstrumentRegistry.supported))
    class Client:
        async def get_instruments(self, kind):
            return [{"instId": "BTC-USDT", "instType": "SPOT", "quoteCcy": "USDT",
                     "baseCcy": "BTC", "lotSz": ".00001", "minSz": ".0001",
                     "tickSz": ".01", "state": "live", "lever": "10"}] if kind == "SPOT" else []

        async def get_tickers(self, kind):
            return []

    data = DataService(Client())
    asyncio.run(data.load_instruments())
    assert data.instrument("BTC-USDT")["lever"] == "10"


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_margin_cost_disclosure_uses_correct_borrow_currency(fresh_db, side):
    engine, market = make_engine(fresh_db)
    op = place(engine, side, .001, inst_id="BTC-USDT", leverage=10)
    balance_before = engine.account()["usdt"]
    summary = engine.summary()
    model = summary["cost_model"]
    assert model["fee_taker"] == pytest.approx(op["fee"] / (op["sz"] * op["avg_px"]))
    assert model["slippage"] == .0002
    assert model["borrow"]["annual_rate"] is None
    assert model["funding"]["rate"] is None
    assert model["accounting_complete"] is False
    borrow = summary["positions"][0]["borrow"]
    assert borrow["annual_rate"] is None and borrow["interest"] is None
    if side == "sell":
        assert borrow["ccy"] == "BTC"
        assert borrow["principal"] == pytest.approx(.001)
    else:
        assert borrow["ccy"] == "USDT"
        assert borrow["principal"] == pytest.approx(.001 * op["avg_px"] * .9)
    assert engine.account()["usdt"] == balance_before, "披露未知成本不可伪造历史扣息"


def test_reduce_only_cannot_bypass_missing_position_and_open_cash(fresh_db):
    engine, market = make_engine(fresh_db)
    market.instruments["BTC-USDT"]["lever"] = None
    with pytest.raises(RiskBlocked, match="不能作为减仓单"):
        place(engine, "buy", .001, True, leverage=1, inst_id="BTC-USDT")
    with pytest.raises(RiskBlocked, match="持仓不足"):
        place(engine, "buy", .001, True, leverage=10, inst_id="BTC-USDT")
    assert fresh_db.query_one("SELECT COUNT(*) AS n FROM orders")["n"] == 0
    assert engine.account()["usdt"] == 10000.


def test_explicit_cash_close_does_not_reduce_same_symbol_margin(fresh_db):
    engine, _ = make_engine(fresh_db)
    place(engine, "buy", .001, leverage=1, inst_id="BTC-USDT")
    place(engine, "buy", .002, leverage=10, inst_id="BTC-USDT")
    place(engine, "sell", .001, True, leverage=1, inst_id="BTC-USDT", td_mode="cash")
    assert engine.account()["coins"]["BTC"] == 0.
    assert engine.account()["lev_positions"][0]["sz"] == .002


@pytest.mark.parametrize("inst_id,leverage", [("BTC-USDT", 1), ("BTC-USDT", 10), ("BTC-USDT-SWAP", 1)])
def test_overlapping_reduce_limits_recheck_remaining_position_at_fill(fresh_db, inst_id, leverage):
    engine, market = make_engine(fresh_db)
    place(engine, "buy", .002, leverage=leverage, inst_id=inst_id)
    orders = [place(engine, "sell", .0015, True, leverage, inst_id,
                    ord_type="limit", px=100000.) for _ in range(2)]
    engine._fill(orders[0], 100000., "limit")
    after_first = engine.account()
    engine._fill(orders[1], 100000., "limit")
    assert engine.account() == after_first, "重叠平仓不能凭空卖币或超额返还保证金"
    second = fresh_db.query_one("SELECT * FROM orders WHERE id=?", (orders[1]["id"],))
    assert second["state"] == "canceled" and "不足" in second["error_msg"]
    assert fresh_db.query_one("SELECT COUNT(*) n FROM trades")["n"] == 2
    remaining = after_first["coins"]["BTC"] if leverage == 1 and inst_id == "BTC-USDT" else after_first["lev_positions"][0]["sz"]
    assert remaining == pytest.approx(5 if inst_id.endswith("SWAP") else .0005)


@pytest.mark.parametrize("inst_id,leverage,sz", [("BTC-USDT", 1, .06), ("BTC-USDT", 10, .6), ("BTC-USDT-SWAP", 1, .06)])
def test_pending_open_limits_cannot_spend_same_funds_twice(fresh_db, inst_id, leverage, sz):
    engine, _ = make_engine(fresh_db)
    orders = [place(engine, "buy", sz, leverage=leverage, inst_id=inst_id,
                    ord_type="limit", px=100000.) for _ in range(2)]
    engine._match_bar({"inst_id": inst_id, "l": 99999., "h": 100001.})
    states = [fresh_db.query_one("SELECT state FROM orders WHERE id=?", (o["id"],))["state"] for o in orders]
    assert states == ["filled", "canceled"]
    assert engine.account()["usdt"] >= 0
    assert fresh_db.query_one("SELECT COUNT(*) n FROM trades")["n"] == 1


def test_paper_does_not_truncate_fractional_leverage(fresh_db):
    engine, _ = make_engine(fresh_db)
    with pytest.raises(RiskBlocked, match="整数"):
        place(engine, "buy", .001, leverage=1.9, inst_id="BTC-USDT")
    assert fresh_db.query_one("SELECT COUNT(*) n FROM orders")["n"] == 0


def test_paper_summary_preserves_product_identity_and_legacy_mode(fresh_db):
    engine, _ = make_engine(fresh_db)
    place(engine, "buy", .001, leverage=1, inst_id="BTC-USDT")
    place(engine, "sell", .001, leverage=10, inst_id="BTC-USDT", td_mode="cross")
    acct = engine.account()
    acct["lev_positions"][0]["margin_ccy"] = "BTC"
    engine._save(acct)
    cash, margin = engine.summary()["positions"]
    assert cash["td_mode"] == "cash" and cash["side"] == "long"
    assert margin["td_mode"] == "cross" and margin["side"] == "short" and margin["ccy"] == "BTC"
    acct["lev_positions"][0].pop("td_mode")
    engine._save(acct)
    assert engine.summary()["positions"][1]["td_mode"] == "isolated"
