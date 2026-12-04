import asyncio

import pytest

from app.api.routes import roundtrips
from app.brain.health import compute_health
from test_roundtrip_accounting import fill


def test_api_and_health_count_full_round_not_each_take_profit(fresh_db):
    fill(fresh_db, "open", "buy", 100, 1, .1, 1000)
    fill(fresh_db, "tp1", "sell", 110, .25, .0275, 2000)
    fill(fresh_db, "sl", "sell", 99, .75, .07425, 3000)
    response = asyncio.run(roundtrips(None))
    assert response["total"] == 1
    assert len(response["closed"]) == 1
    assert response["segments_total"] == 2
    assert len(response["segments"]) == 2
    assert response["closed"][0]["pnl"] == pytest.approx(1.54825)
    health = compute_health()
    assert health["n"] == 1 and health["win_rate"] == 1


def test_health_excludes_unknown_fee_currency(fresh_db):
    fill(fresh_db, "open", "buy", 100, 1, -.001, 1000, venue="okx", fee_ccy="ETH")
    fill(fresh_db, "close", "sell", 110, 1, -.11, 2000, venue="okx")
    health = compute_health(venue="okx")
    assert health["health"] == "UNKNOWN" and health["n"] == 0
    assert health["incomplete_rounds"] == 1
