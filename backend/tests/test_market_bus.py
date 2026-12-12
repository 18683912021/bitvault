# business 心跳来源区分：REST 兜底不得刷新"业务心跳"（防自我救活冻结）。
import asyncio
import time

from app.market.data_service import DataService


class FakeClient:
    pass


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def test_rest_does_not_refresh_business_heartbeat():
    ds = DataService(FakeClient())
    ds._last_candle_at = 0.0
    rows = [[1000, "100", "101", "99", "100.5", "1", "1", "1", "0"]]  # confirm=0 避免落库
    _run(ds.on_ws_message({"arg": {"channel": "candle5m", "instId": "BTC-USDT"}, "data": rows}, via_rest=True))
    assert ds._last_candle_at == 0.0, "REST 兜底不得刷新业务心跳（否则 WS 断流被自我救活）"


def test_ws_refreshes_business_heartbeat():
    ds = DataService(FakeClient())
    ds._last_candle_at = 0.0
    rows = [[1000, "100", "101", "99", "100.5", "1", "1", "1", "0"]]  # confirm=0 避免落库
    _run(ds.on_ws_message({"arg": {"channel": "candle5m", "instId": "BTC-USDT"}, "data": rows}))
    assert ds._last_candle_at > 0, "真实 WS 推送应刷新业务心跳"


def test_rest_candle_backfill_writes_only_new_or_changed_bars(fresh_db):
    ds = DataService(FakeClient())
    rows = [[1000, "100", "101", "99", "100.5", "1", "1", "1", "1"]]
    assert ds._store_candle_rows("BTC-USDT", "5m", rows, "rest_recent") == 1
    changes = fresh_db._conn.total_changes
    assert ds._store_candle_rows("BTC-USDT", "5m", rows, "rest_recent") == 1
    assert fresh_db._conn.total_changes == changes

    rows[0][4] = "100.75"
    rows.append([2000, "100", "101", "99", "100", "2", "2", "2", "1"])
    assert ds._store_candle_rows("BTC-USDT", "5m", rows, "rest_recent") == 2
    assert fresh_db._conn.total_changes == changes + 2
    assert fresh_db.query("SELECT open_time, c FROM bars ORDER BY open_time") == [
        {"open_time": 1000, "c": 100.75},
        {"open_time": 2000, "c": 100.0},
    ]


def test_identical_settings_skip_database_updates(fresh_db):
    fresh_db.set_setting("sample", {"state": 1})
    changes = fresh_db._conn.total_changes
    fresh_db.set_setting("sample", {"state": 1})
    assert fresh_db._conn.total_changes == changes
    fresh_db.set_setting("sample", {"state": 2})
    assert fresh_db.get_setting("sample") == {"state": 2}
    assert fresh_db._conn.total_changes == changes + 1
