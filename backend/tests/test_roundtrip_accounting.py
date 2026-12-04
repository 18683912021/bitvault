"""完整开仓统计、分批费用守恒、合约单位、真实 dust 注销回归。"""
import json

import pytest

from app.trading.roundtrips import compute_round_trips


def fill(db, cl, side, px, sz, fee, ts, *, inst="ETH-USDT", pos="long", ct=None,
         venue="paper", source="deliberately-not-an-open-label", reduce=False, fee_ccy="USDT", td_mode="cash", margin_ccy=""):
    if not db.query_one("SELECT id FROM orders WHERE cl_ord_id=?", (cl,)):
        db.execute(
            "INSERT INTO orders (cl_ord_id,inst_id,side,pos_side,venue,source,state,ct_val,reduce_only,td_mode,margin_ccy)"
            " VALUES (?,?,?,?,?,?,'filled',?,?,?,?)", (cl, inst, side, pos, venue, source, ct, int(reduce), td_mode, margin_ccy))
    db.execute("INSERT INTO trades (cl_ord_id,inst_id,side,px,sz,fee,ts,fee_ccy) VALUES (?,?,?,?,?,?,?,?)",
               (cl, inst, side, px, sz, fee, ts, fee_ccy))


def purge(db, ts, **item):
    db.execute("INSERT INTO audit_logs (ts,action,payload_json) VALUES (?,'paper_purge_dust',?)",
               (ts, json.dumps({"removed": [item]})))


def test_partial_fees_conserved_and_round_waits_for_full_close(fresh_db):
    fill(fresh_db, "open", "buy", 100, 1, .1, 1000)
    fill(fresh_db, "tp1", "sell", 110, .25, .0275, 2000)
    partial = compute_round_trips()
    assert partial["rounds"] == []
    r = partial["open_rounds"][0]
    assert r["remaining_sz"] == .75
    assert r["remaining_fee"] == pytest.approx(.075)
    assert r["fee"] == pytest.approx(.1275)  # 全部开仓费，不能只计已分摊的25%
    assert r["realized_gross"] == pytest.approx(2.5)
    fill(fresh_db, "be", "sell", 100, .75, .075, 3000)
    result = compute_round_trips()
    assert result["total"] == 2 and result["rounds_total"] == 1
    assert result["open_rounds"] == []
    r = result["rounds"][0]
    assert sum(x["fee"] for x in result["closed"]) == pytest.approx(.2025)
    assert r["fee"] == pytest.approx(.2025)
    assert r["pnl"] == pytest.approx(2.2975)
    assert r["open_cl_ord_id"] == "open"


def test_multiple_open_fills_are_one_order_round(fresh_db):
    fill(fresh_db, "open", "buy", 100, .4, .04, 1000)
    fill(fresh_db, "open", "buy", 101, .6, .0606, 1100)
    fill(fresh_db, "exit", "sell", 110, 1, .11, 2000)
    result = compute_round_trips()
    assert result["rounds_total"] == 1
    r = result["rounds"][0]
    assert r["open_px"] == pytest.approx(100.6)
    assert r["fee"] == pytest.approx(.2106)
    assert r["pnl"] == pytest.approx(9.1894)


def test_distinct_open_ids_and_sources_do_not_merge(fresh_db):
    fill(fresh_db, "a", "buy", 100, 1, .1, 1000, source="autopilot:close")
    fill(fresh_db, "b", "buy", 200, 1, .2, 1100, source="autopilot:close")
    fill(fresh_db, "x", "sell", 110, 1.5, .165, 2000, source="manual")
    r = compute_round_trips()
    assert r["rounds"][0]["open_cl_ord_id"] == "a"
    assert r["rounds"][0]["pnl"] == pytest.approx(9.79)
    assert r["open_rounds"][0]["open_cl_ord_id"] == "b"
    assert r["open_rounds"][0]["remaining_sz"] == .5
    assert r["open_rounds"][0]["remaining_open_px"] == 200


def test_swap_uses_persisted_contract_value(fresh_db):
    fill(fresh_db, "a", "sell", 2000, 10, 2, 1000, inst="ETH-USDT-SWAP", pos="short", ct=.1)
    fill(fresh_db, "b", "buy", 1900, 10, 1.9, 2000, inst="ETH-USDT-SWAP", pos="short", ct=.1)
    r = compute_round_trips()["rounds"][0]
    assert r["ct_val"] == .1 and r["accounting_complete"]
    assert r["pnl"] == pytest.approx(96.1)  # 10张*.1 ETH*100 - 3.9


def test_legacy_swap_missing_multiplier_is_not_guessed(fresh_db):
    fill(fresh_db, "a", "buy", 100, 2, .02, 1000, inst="X-USDT-SWAP")
    fill(fresh_db, "b", "sell", 110, 2, .022, 2000, inst="X-USDT-SWAP")
    result = compute_round_trips()
    assert not result["accounting_complete"]
    assert result["rounds"][0]["pnl"] is None
    assert result["closed"][0]["pnl"] is None
    assert result["rounds"][0]["fee"] == pytest.approx(.042)
    assert result["open_qty"] == 0


def test_mismatched_contract_values_do_not_produce_pnl(fresh_db):
    fill(fresh_db, "a", "buy", 100, 2, .02, 1000, inst="X-USDT-SWAP", ct=.1)
    fill(fresh_db, "b", "sell", 110, 2, .022, 2000, inst="X-USDT-SWAP", ct=1)
    assert compute_round_trips()["rounds"][0]["pnl"] is None


def test_okx_net_short_and_fee_sign(fresh_db):
    fill(fresh_db, "a", "sell", 100, 10, -.1, 1000, inst="X-USDT-SWAP", ct=.1, pos="net", venue="okx")
    fill(fresh_db, "b", "buy", 90, 10, -.09, 2000, inst="X-USDT-SWAP", ct=.1, pos="net", venue="okx", reduce=True)
    r = compute_round_trips(venue="okx")["rounds"][0]
    assert r["side"] == "short" and r["pnl"] == pytest.approx(9.81)
    assert r["fee"] == pytest.approx(.19)


def test_okx_net_reversal_allocates_fee_to_both_rounds(fresh_db):
    fill(fresh_db, "a", "buy", 100, 1, -.1, 1000, inst="X-USDT-SWAP", ct=1, pos="net", venue="okx")
    fill(fresh_db, "b", "sell", 110, 2, -.22, 2000, inst="X-USDT-SWAP", ct=1, pos="net", venue="okx")
    r = compute_round_trips(venue="okx")
    assert r["rounds"][0]["fee"] == pytest.approx(.21)
    assert r["open_rounds"][0]["fee"] == pytest.approx(.11)
    assert r["open_rounds"][0]["remaining_sz"] == 1
    assert r["open_rounds"][0]["side"] == "short"


def test_legacy_purge_retires_dust_before_next_open(fresh_db):
    fill(fresh_db, "old", "buy", 100, 1, .1, 1000, td_mode="isolated")
    fill(fresh_db, "x", "sell", 110, .99, .1089, 2000, td_mode="isolated")
    purge(fresh_db, 2100, inst_id="ETH-USDT", kind="lev", side="long", sz=.01, margin_returned=.1)
    fill(fresh_db, "new", "buy", 200, 1, .2, 3000, td_mode="isolated")
    fill(fresh_db, "y", "sell", 210, 1, .21, 4000, td_mode="isolated")
    r = compute_round_trips()
    assert r["rounds_total"] == 2 and r["open_qty"] == 0
    assert r["rounds"][0]["dust_sz"] == pytest.approx(.01)
    assert r["rounds"][0]["fee"] == pytest.approx(.2089)
    assert r["rounds"][0]["pnl"] == pytest.approx(9.6911)
    assert r["rounds"][1]["pnl"] == pytest.approx(9.59)
    assert sum(x["fee"] for x in r["closed"]) == pytest.approx(.6189)


def test_identified_purge_only_retires_that_open_order(fresh_db):
    fill(fresh_db, "a", "buy", 100, .01, .001, 1000, td_mode="isolated")
    fill(fresh_db, "b", "buy", 200, .01, .002, 1100, td_mode="isolated")
    purge(fresh_db, 2000, inst_id="ETH-USDT", kind="lev", side="long", sz=.01,
          open_cl_ord_id="b", gross_pnl=0, ct_val=1)
    r = compute_round_trips()
    assert r["rounds"][0]["open_cl_ord_id"] == "b"
    assert r["rounds"][0]["pnl"] == pytest.approx(-.002)
    assert r["open_rounds"][0]["open_cl_ord_id"] == "a"
    assert r["open_qty"] == pytest.approx(.01)


def test_spot_dust_is_asset_writeoff_not_free_exit(fresh_db):
    fill(fresh_db, "a", "buy", 100, .01, .001, 1000)
    purge(fresh_db, 2000, inst_id="ETH-USDT", kind="spot", sz=.01)
    r = compute_round_trips()["rounds"][0]
    assert r["realized_gross"] == pytest.approx(-1)
    assert r["pnl"] == pytest.approx(-1.001)


def test_unmatched_close_is_reported_with_unallocated_fee(fresh_db):
    fill(fresh_db, "x", "sell", 100, 1, .1, 1000)
    r = compute_round_trips()
    assert not r["accounting_complete"]
    assert r["rounds"] == []
    assert r["unallocated_fee"] == pytest.approx(.1)


def test_migration_adds_nullable_multiplier_without_guessing_legacy_swap(fresh_db):
    fresh_db.execute("ALTER TABLE orders DROP COLUMN ct_val")
    fresh_db.execute("INSERT INTO orders(cl_ord_id,inst_id,side,pos_side,venue,state)"
                     " VALUES ('legacy','ETH-USDT-SWAP','buy','long','paper','filled')")
    fresh_db._migrate()
    fresh_db._migrate()  # 重复启动幂等
    row = fresh_db.query_one("SELECT ct_val FROM orders WHERE cl_ord_id='legacy'")
    assert row["ct_val"] is None


@pytest.mark.parametrize('fee_ccy', [None, 'ETH', 'BTC'])
def test_okx_unknown_or_base_fee_does_not_fake_usdt_pnl(fresh_db, fee_ccy):
    fill(fresh_db, "a", "buy", 100, 1, -.001, 1000, venue="okx", fee_ccy=fee_ccy)
    fill(fresh_db, "b", "sell", 110, 1, -.11, 2000, venue="okx")
    result = compute_round_trips(venue="okx")
    r = result["rounds"][0]
    assert r["fee"] is None and r["pnl"] is None
    assert not r["accounting_complete"]
    assert r["fee_issues"][0]["raw_fee"] == -.001
    assert result["closed"][0]["fee"] is None


@pytest.mark.parametrize("mode", ["isolated", "cross"])
def test_cash_and_margin_same_symbol_do_not_consume_each_other(fresh_db, mode):
    fill(fresh_db, "cash", "buy", 100, 1, .1, 1000)
    fill(fresh_db, "margin", "buy", 200, 1, .2, 1100, td_mode=mode, margin_ccy="USDT")
    fill(fresh_db, "exit", "sell", 210, 1, .21, 1200, td_mode=mode, margin_ccy="USDT")
    r = compute_round_trips()
    assert [row["open_cl_ord_id"] for row in r["rounds"]] == ["margin"]
    assert r["rounds"][0]["td_mode"] == mode
    assert r["rounds"][0]["pnl"] == pytest.approx(9.59)
    assert r["open_rounds"][0]["open_cl_ord_id"] == "cash"
    assert r["open_rounds"][0]["remaining_sz"] == 1


def test_distinct_margin_currency_stays_separate(fresh_db):
    fill(fresh_db, "base", "buy", 100, 1, .1, 1000, td_mode="isolated", margin_ccy="ETH")
    fill(fresh_db, "quote", "buy", 200, 1, .2, 1100, td_mode="isolated", margin_ccy="USDT")
    fill(fresh_db, "exit", "sell", 210, 1, .21, 1200, td_mode="isolated", margin_ccy="USDT")
    r = compute_round_trips()
    assert r["rounds"][0]["open_cl_ord_id"] == "quote"
    assert r["open_rounds"][0]["open_cl_ord_id"] == "base"


def test_legacy_margin_currency_matches_only_one_compatible_product(fresh_db):
    fill(fresh_db, "old", "buy", 100, 1, .1, 1000, td_mode="isolated")
    fill(fresh_db, "exit", "sell", 110, 1, .11, 1200, td_mode="isolated", margin_ccy="USDT")
    r = compute_round_trips()
    assert r["rounds"][0]["pnl"] == pytest.approx(9.79)


def test_legacy_dust_cannot_retire_cash_when_margin_exists(fresh_db):
    fill(fresh_db, "cash", "buy", 100, .01, .001, 1000)
    fill(fresh_db, "margin", "buy", 200, .01, .002, 1100, td_mode="isolated")
    purge(fresh_db, 1200, inst_id="ETH-USDT", kind="lev", side="long", sz=.01)
    r = compute_round_trips()
    assert r["rounds"][0]["open_cl_ord_id"] == "margin"
    assert r["open_rounds"][0]["open_cl_ord_id"] == "cash"
