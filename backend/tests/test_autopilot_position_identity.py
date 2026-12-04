"""Position identity must survive hedge-side ordering and margin-mode collisions."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from app.paper.paper_engine import PaperEngine
from app.risk.risk_engine import RiskBlocked
from conftest import FakeRisk
from test_position_dust import FakeData, ETH, _ap, _mk_pos


def position(side="long", mode="cross", sz=1, ccy="USDT"):
    return {"inst_id": "ETH-USDT", "side": side, "td_mode": mode,
            "ccy": ccy, "sz": sz, "entry_px": 2600, "leverage": 2}


def autopilot(positions, tracked=None):
    data = FakeData([ETH])
    ap = _ap(data, PaperEngine(data, FakeRisk()))
    ap._account_summary = lambda: {"positions": positions}
    if tracked:
        ap.positions["ETH-USDT"] = {**_mk_pos(), **tracked}
    return ap


@pytest.mark.parametrize("positions,tracked,expected", [
    ([position("long", sz=1), position("short", sz=2)], position("short"), 2),
    ([position(mode="isolated", sz=3), position(mode="cross", sz=4)], position(mode="cross"), 4),
    ([position(ccy="ETH", sz=5), position(ccy="USDT", sz=6)], position(ccy="USDT"), 6),
])
def test_size_and_reconciliation_match_full_tracked_identity(fresh_db, positions, tracked, expected):
    ap = autopilot(positions, tracked)
    ap.position["sl_px"] = 2500
    ap.position["tp1_done"] = True
    assert ap._venue_pos_sz("ETH-USDT") == expected
    asyncio.run(ap._sync_from_exchange("ETH-USDT"))
    assert ap.position["sz"] == expected
    assert ap.position["side"] == tracked["side"]
    assert ap.position["td_mode"] == tracked["td_mode"]
    assert ap.position["ccy"] == tracked["ccy"]
    assert ap.position["sl_px"] == 2500 and ap.position["tp1_done"]


@pytest.mark.parametrize("positions", [
    [position("short")],
    [position(mode="isolated")],
    [position(), position()],
])
def test_conflicting_identity_never_sends_a_close_or_overwrites_plan(fresh_db, positions):
    ap = autopilot(positions, position("long"))
    executor = AsyncMock()
    ap._executor = lambda: executor
    before = dict(ap.position)
    with pytest.raises(RiskBlocked):
        asyncio.run(ap._close_position("ETH-USDT", reason="stop"))
    executor.place_intent.assert_not_called()
    asyncio.run(ap._sync_from_exchange("ETH-USDT"))
    assert ap.position == before
    notices = fresh_db.query("SELECT * FROM notifications WHERE title LIKE '%position_conflict%'")
    assert len(notices) == 1  # Reconciliation and close share the throttled warning.


@pytest.mark.parametrize("positions", [
    [position("long"), position("short")],
    [position(mode="cross"), position(mode="isolated")],
    [position(), position()],
])
def test_unknown_same_instrument_multi_position_is_not_arbitrarily_adopted(fresh_db, positions):
    ap = autopilot(positions)
    ap._discover_position({"positions": positions})
    assert not ap.positions
    assert fresh_db.query("SELECT * FROM notifications WHERE title LIKE '%position_conflict%'")


def test_confirmed_absent_position_can_clear_tracking(fresh_db):
    ap = autopilot([], position())
    assert ap._venue_pos_sz("ETH-USDT") == 0
    asyncio.run(ap._sync_from_exchange("ETH-USDT"))
    assert not ap.positions


def test_single_new_position_preserves_product_when_adopted(fresh_db):
    ap = autopilot([position("short", mode="isolated", ccy="ETH")])
    ap._discover_position(ap._account_summary())
    assert ap.position["side"] == "short"
    assert ap.position["td_mode"] == "isolated"
    assert ap.position["ccy"] == "ETH"
