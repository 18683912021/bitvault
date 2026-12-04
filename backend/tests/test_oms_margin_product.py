"""无网络回归：现金现货/杠杆现货/永续的交易所参数与退出口径。"""
import asyncio
from unittest.mock import AsyncMock

import pytest

from app.account.account_service import AccountService, margin_position_details
from app.exchange.okx_client import OkxClient
from app.risk.risk_engine import RiskBlocked
from app.trading.oms import OMS
from conftest import FakeRisk
from test_notional_leverage import FakeData, FakeAccount
from test_roundtrip_accounting import fill


@pytest.fixture()
def setup(fresh_db):
    data, account, risk = FakeData(), FakeAccount(), FakeRisk()
    data._ins["BTC-USDT"].update(quoteCcy="USDT", lever="10")
    account.account_config.update(mgnIsoMode="automatic", posMode="long_short_mode")
    client = type("Client", (), {})()
    client.set_leverage = AsyncMock(return_value=[{}])
    client.place_order = AsyncMock(return_value=[{"sCode": "0", "ordId": "order1"}])
    client.place_algo_order = AsyncMock(return_value=[{"sCode": "0", "algoId": "new"}])
    client.get_pending_algo_orders = AsyncMock(return_value=[])
    client.cancel_algo_orders = AsyncMock(return_value=[])
    return OMS(client, account, risk, data, "demo"), client, account, risk, data


def intent(**kw):
    return {"inst_id": "BTC-USDT", "side": "buy", "sz_base": .01,
            "ord_type": "market", "leverage": 2, **kw}


@pytest.mark.parametrize("side,ccy", [("buy", "USDT"), ("sell", "BTC")])
def test_margin_isolated_order_uses_ccy_and_no_hedge_posside(setup, side, ccy):
    oms, client, account, risk, _ = setup
    row = asyncio.run(oms.place_intent(intent(side=side)))
    body = client.place_order.call_args.args[0]
    assert body["tdMode"] == "isolated" and body["ccy"] == ccy
    assert "posSide" not in body
    assert row["margin_ccy"] == ccy and row["leverage"] == 2
    client.set_leverage.assert_awaited_once_with("BTC-USDT", "2", "isolated")


@pytest.mark.parametrize("side,borrowed", [("buy", "USDT"), ("sell", "BTC")])
def test_multi_currency_cross_sets_borrowed_currency_leverage(setup, side, borrowed):
    oms, client, account, _, _ = setup
    account.account_config.update(acctLv="3", autoLoan=True)
    asyncio.run(oms.place_intent(intent(side=side, td_mode="cross")))
    client.set_leverage.assert_awaited_once_with("BTC-USDT", "2", "cross", ccy=borrowed)
    body = client.place_order.call_args.args[0]
    assert body["tdMode"] == "cross"
    assert "ccy" not in body and "posSide" not in body


@pytest.mark.parametrize("cfg,mode", [({}, "isolated"), ({"acctLv": "1"}, "cross"),
    ({"acctLv": "4", "autoLoan": True}, "cross"),
    ({"acctLv": "2", "mgnIsoMode": "quick_margin"}, "isolated"),
    ({"acctLv": "3", "autoLoan": False}, "cross")])
def test_unconfirmed_margin_account_or_borrow_settings_fail_closed(setup, cfg, mode):
    oms, client, account, _, _ = setup
    account.account_config = cfg
    with pytest.raises(RiskBlocked):
        asyncio.run(oms.place_intent(intent(td_mode=mode)))
    client.set_leverage.assert_not_called()
    client.place_order.assert_not_called()


def test_unsupported_margin_instrument_does_not_fall_back_to_cash(setup):
    oms, client, _, _, data = setup
    data._ins["BTC-USDT"]["lever"] = None
    with pytest.raises(RiskBlocked):
        asyncio.run(oms.place_intent(intent()))
    client.place_order.assert_not_called()


def test_cash_order_preserves_cash_and_reduce_buy_is_rejected(setup):
    oms, client, _, _, _ = setup
    asyncio.run(oms.place_intent(intent(leverage=1)))
    assert client.place_order.call_args.args[0]["tdMode"] == "cash"
    client.set_leverage.assert_not_called()
    with pytest.raises(RiskBlocked, match="增加持仓"):
        asyncio.run(oms.place_intent(intent(leverage=1, reduce_only=True)))
    assert client.place_order.await_count == 1


def margin_short():
    return {"instId": "BTC-USDT", "instType": "MARGIN", "posSide": "net",
            "pos": 100., "posCcy": "USDT", "liab": 1., "liabCcy": "BTC",
            "interest": .01, "ccy": "USDT", "mgnMode": "cross", "lever": "2"}


def cash_fill(db, cl, side, sz, *, mode="cash", venue="okx", fee=0, fee_ccy="USDT"):
    fill(db, cl, side, 100, sz, fee, 1000, inst="BTC-USDT", venue=venue,
         source="manual", fee_ccy=fee_ccy)
    db.execute("UPDATE orders SET td_mode=? WHERE cl_ord_id=?", (mode, cl))


@pytest.mark.parametrize("held,available,expected", [(8, 8, .6), (.4, .4, .4), (8, .3, .3), (0, 0, 0)])
def test_flatten_cash_limits_sales_to_system_inventory_and_available_balance(setup, fresh_db, held, available, expected):
    oms, client, account, _, _ = setup
    account.refresh = AsyncMock()
    account.summary = {"details": [{"ccy": "BTC", "cashBal": held, "availBal": available},
                                   {"ccy": "ETH", "cashBal": 20, "availBal": 20}]}
    cash_fill(fresh_db, "owned", "buy", 1)
    cash_fill(fresh_db, "sold", "sell", .4)
    cash_fill(fresh_db, "margin", "buy", 9, mode="isolated")
    cash_fill(fresh_db, "paper", "buy", 50, venue="paper")
    result = asyncio.run(oms.close_all_positions())
    assert result == int(expected > 0)
    if expected:
        body = client.place_order.call_args.args[0]
        assert body["instId"] == "BTC-USDT" and body["tdMode"] == "cash"
        assert body["side"] == "sell" and float(body["sz"]) == pytest.approx(expected)
    else:
        client.place_order.assert_not_called()


def test_flatten_does_not_sell_unrelated_wallet_without_system_fills(setup):
    oms, client, account, _, _ = setup
    account.refresh = AsyncMock()
    account.summary = {"details": [{"ccy": "BTC", "cashBal": 8, "availBal": 8}]}
    assert asyncio.run(oms.close_all_positions()) == 0
    client.place_order.assert_not_called()


def test_cash_flatten_accounts_for_base_fee_without_selling_other_inventory(setup, fresh_db):
    oms, client, account, _, _ = setup
    account.refresh = AsyncMock()
    account.summary = {"details": [{"ccy": "BTC", "cashBal": 8, "availBal": 8}]}
    cash_fill(fresh_db, "owned", "buy", 1, fee=-.001, fee_ccy="BTC")
    assert asyncio.run(oms.close_all_positions()) == 1
    assert float(client.place_order.call_args.args[0]["sz"]) == pytest.approx(.999)


@pytest.mark.parametrize("reason", ["pending", "stale", "unknown_fee", "no_available"])
def test_cash_flatten_fails_closed_when_attribution_or_execution_is_unknown(setup, fresh_db, reason):
    oms, client, account, _, _ = setup
    account.refresh = AsyncMock()
    account.summary = {"details": [{"ccy": "BTC", "cashBal": 8, "availBal": 0 if reason == "no_available" else 8}],
                       "stale": reason == "stale"}
    cash_fill(fresh_db, "owned", "buy", 1, fee=-.001 if reason == "unknown_fee" else 0,
              fee_ccy=None if reason == "unknown_fee" else "USDT")
    if reason == "pending":
        fresh_db.execute("INSERT INTO orders (cl_ord_id,inst_id,td_mode,side,venue,state) "
                         "VALUES ('pending','BTC-USDT','cash','sell','okx','unknown')")
    with pytest.raises(RiskBlocked):
        asyncio.run(oms.close_all_positions())
    client.place_order.assert_not_called()


def test_margin_short_close_uses_base_debt_and_original_mode(setup):
    oms, client, account, _, _ = setup
    p = margin_short()
    account.positions = [p]
    assert margin_position_details(p)["sz_base"] == 1.01
    assert asyncio.run(oms.close_position(p))
    body = client.place_order.call_args.args[0]
    assert body["side"] == "buy" and float(body["sz"]) == 1.01
    assert body["tdMode"] == "cross" and body["ccy"] == "USDT"
    assert body["reduceOnly"] is True and "posSide" not in body
    client.set_leverage.assert_not_called()


def test_margin_reduction_remains_margin_even_at_one_times_leverage(setup):
    oms, client, account, _, _ = setup
    account.positions = [margin_short()]
    asyncio.run(oms.place_intent(intent(leverage=1, reduce_only=True)))
    body = client.place_order.call_args.args[0]
    assert body["tdMode"] == "cross" and body["reduceOnly"]


def test_missing_margin_liability_fails_without_cash_fallback(setup):
    oms, client, account, _, _ = setup
    p = dict(margin_short(), liabCcy="USDT")
    assert not asyncio.run(oms.close_position(p))
    client.place_order.assert_not_called()


def test_margin_stop_preserves_mode_and_does_not_cancel_cash_stop(setup):
    oms, client, account, _, _ = setup
    account.positions = [margin_short()]
    client.get_pending_algo_orders.return_value = [
        {"algoId": "cash", "slTriggerPx": "110", "side": "buy", "tdMode": "cash"}]
    result = asyncio.run(oms.sync_position_sl("BTC-USDT", 110, "short", 1.01))
    assert result["ok"]
    body = client.place_algo_order.call_args.args[0]
    assert body["tdMode"] == "cross" and body["ccy"] == "USDT"
    assert body["side"] == "buy" and body["reduceOnly"] and "posSide" not in body
    client.cancel_algo_orders.assert_not_called()


def test_swap_short_with_positive_pos_preserves_hedge_side_and_cross_mode(setup):
    oms, client, account, _, _ = setup
    pos = {"instId": "BTC-USDT-SWAP", "pos": 20, "posSide": "short",
           "mgnMode": "cross", "lever": "2"}
    assert asyncio.run(oms.close_position(pos))
    body = client.place_order.call_args.args[0]
    assert body["side"] == "buy" and body["posSide"] == "short"
    assert body["tdMode"] == "cross" and float(body["sz"]) == 20


def test_halt_during_set_leverage_blocks_subsequent_open(setup):
    oms, client, _, risk, _ = setup
    risk.is_halted = lambda venue: bool(risk.state.get(f"{venue}_halted"))

    async def halt(*args, **kwargs):
        risk.state["okx_halted"] = True

    client.set_leverage.side_effect = halt
    with pytest.raises(RiskBlocked):
        asyncio.run(oms.place_intent(intent()))
    client.place_order.assert_not_called()


def test_leverage_api_uses_post_body_with_scope_fields():
    client = object.__new__(OkxClient)
    client.request = AsyncMock(return_value=[])
    asyncio.run(client.set_leverage("BTC-USDT", "2", "cross", ccy="BTC"))
    client.request.assert_awaited_with("POST", "/api/v5/account/set-leverage",
                                      body={"lever": "2", "mgnMode": "cross", "ccy": "BTC"})
    asyncio.run(client.set_leverage("BTC-USDT-SWAP", "2", "isolated", pos_side="short"))
    assert client.request.call_args.kwargs["body"]["posSide"] == "short"


def test_account_retains_margin_fields_and_preserves_positions_on_failure(fresh_db):
    client = type("Client", (), {})()
    client.get_balance = AsyncMock(return_value=[{"totalEq": "1000", "details": []}])
    client.get_positions = AsyncMock(return_value=[margin_short()])
    account = AccountService(client, "demo")
    asyncio.run(account.refresh())
    assert not account.positions_stale
    assert margin_position_details(account.positions[0])["sz_base"] == 1.01
    client.get_positions.side_effect = RuntimeError("offline")
    asyncio.run(account.refresh())
    assert account.positions_stale and account.positions[0]["posCcy"] == "USDT"
