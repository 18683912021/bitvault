import pytest

from app.brain import signal_engine as se
from app.backtest import rules_backtest as bt


def test_structure_stop_mirrors_long_and_short(monkeypatch):
    monkeypatch.setattr(se, '_swing_levels', lambda *a, **k: ([102, 104], [98, 96]))
    bars = [{'h': 101, 'l': 99}] * 25
    factors = {'last_px': 100, 'atr_14': 1, 'regime': 'trend_up'}
    long = se.plan_trade(bars, factors, 'long')
    short = se.plan_trade(bars, dict(factors, regime='trend_down'), 'short')
    assert long['sl'] == pytest.approx(97.7)
    assert short['sl'] == pytest.approx(102.3)
    assert long['risk_dist'] == pytest.approx(short['risk_dist'])
    assert long['weighted_reward_dist'] == pytest.approx(2.15 * long['risk_dist'])


def test_cost_guard_uses_partial_exit_weighted_reward():
    factors = {'regime': 'trend_up', 'atr_pct': .5, 'rsi_14': 55, 'bb_pos': .5}
    plan = {'entry': 100, 'sl': 99.6, 'risk_dist': .4, 'reward_dist': 1,
            'weighted_reward_dist': .86, 'rr': 2.5, 'risk_atr_x': 1}
    _, checks = se.check_gate([], factors, 'long', 90, plan, {})
    assert not next(c['ok'] for c in checks if c['check'] == 'cost')
    plan['weighted_reward_dist'] = 1
    _, checks = se.check_gate([], factors, 'long', 90, plan, {})
    assert next(c['ok'] for c in checks if c['check'] == 'cost')


def test_optional_component_guard_cannot_be_compensated_by_total_score(monkeypatch):
    monkeypatch.setattr(se, 'detect_setup', lambda *a: {'setup': 'none'})
    monkeypatch.setattr(se, 'detect_trend_continuation', lambda *a: {'setup': 'trend_continuation'})
    monkeypatch.setattr(se, 'score_side', lambda *a: (70, [{'k': '动量', 'v': 4}, {'k': '结构', 'v': 0}]))
    monkeypatch.setattr(se, 'plan_trade', lambda *a, **k: {})
    monkeypatch.setattr(se, 'check_gate', lambda *a: (True, []))
    assert se.evaluate_entry([], {}, 'short', {})['ok']
    experimental = se.evaluate_entry([], {}, 'short', {}, tc_momentum_min=8)
    assert not experimental['ok']
    assert experimental['checks'][0]['check'] == 'tc_momentum'
    assert not se.evaluate_entry([], {}, 'short', {}, enable_trend_continuation=False)['ok']


@pytest.mark.parametrize('side,exit_px', [('long', 105), ('short', 95)])
def test_backtest_cash_matches_complete_round_pnl_and_allocated_fees(side, exit_px):
    sim = bt._Sim(bt.BTParams(symbol='ETH-USDT'))
    sim.open_pos(200, 100, {'sl': 98 if side == 'long' else 102, 'rr': 2.5},
                 80, {'setup': 'pullback'}, {'atr_pct': 1}, 'up', 'up', 0, 0, side)
    assert sim.pos.qty == 2
    sim.close_part(.5, exit_px, 'TP1', 1)
    sim.close_full(100, 'exit', 2)
    assert sim.cash - sim.p.initial_equity == pytest.approx(sum(r['pnl'] for r in sim.journal))
    assert sum(r['fee_open_share'] for r in sim.journal) == pytest.approx(.2)
    assert sim.fee_total == pytest.approx(sum(r['fee_open_share'] + r['fee_close'] for r in sim.journal))
    assert all(r['symbol'] == 'ETH-USDT' for r in sim.journal)
    assert sim.loss_streak == 0  # last losing segment is not a losing round


def _candidate(candles, factors, side, ctx, **kwargs):
    return dict(ok=side == 'long', score=80, setup={'setup': 'pullback'},
                plan={'sl': 98, 'risk_dist': 2, 'rr': 2.5, 'entry': 100})


def _flat_bars(n, step=300_000):
    return [dict(ts=i * step, o=100, h=100.1, l=99.9, c=100, vol=1) for i in range(n)]


@pytest.mark.parametrize("side,mid,accepted", [
    ("short", "up", False), ("long", "down", False),
    ("short", "down", True), ("long", "up", True),
    ("short", "range", True), ("long", None, True),
])
def test_paper_trend_filter_vetoes_only_an_explicit_opposite_trend(side, mid, accepted):
    long = side == "long"
    bars = _flat_bars(60)
    price = 100.2 if long else 99.8
    bars[-1].update(h=max(100.1, price), l=min(99.9, price), c=price)
    factors = dict(last_px=price, ema_slow=100, atr_14=.5, atr_pct=.5, atr_pctile=.5,
                   regime="trend_up" if long else "trend_down", adx_14=35, rsi_14=50,
                   macd_hist=1 if long else -1, bb_pos=.5, volume_ratio=1.5)
    ctx = dict(htf_4h="up" if long else "down", htf_1h=mid, leverage=10)
    baseline = se.evaluate_entry(bars, factors, side, ctx, strategy_mode="research_pullback")
    candidate = se.evaluate_entry(bars, factors, side, ctx, strategy_mode=se.RESEARCH_PULLBACK_HTF)
    assert baseline["ok"] and baseline["setup"]["setup"] == "pullback"
    assert candidate["score"] == baseline["score"]
    assert candidate["checks"][:-1] == baseline["checks"]
    assert candidate["checks"][-1]["check"] == "mid_htf_conflict"
    assert candidate["ok"] is accepted
    halted = se.evaluate_entry(bars, factors, side, dict(ctx, halted=True),
                               strategy_mode=se.RESEARCH_PULLBACK_HTF)
    assert not halted["ok"]


@pytest.mark.parametrize("residue", [-2e-9, 2e-9])
def test_breakeven_round_breaks_streak_without_diluting_average_loss(residue):
    sim = bt._Sim(bt.BTParams(fee_taker=0, slippage=0))
    for i, px in enumerate((99, 100 + residue, 98)):
        sim.open_pos(100, 100, {"sl": 98, "rr": 2.5}, 80, {"setup": "pullback"},
                     {"atr_pct": 1}, "up", "up", i, i)
        sim.close_full(px, "exit", i + 1)
    metrics = bt._metrics(sim, [{"equity": 10000}, {"equity": sim.cash}], sim.p, "5m")
    assert sim.loss_streak == metrics["max_consec_losses"] == 1
    assert metrics["round_trips"] == 3 and metrics["breakeven_rounds"] == 1
    assert metrics["win_rate"] == 0 and metrics["avg_loss"] == 1.5


@pytest.mark.parametrize("period,step", [("1m", 60_000), ("5m", 300_000)])
def test_backtest_enters_next_bar_and_does_not_read_beyond_window(monkeypatch, period, step):
    def entry(candles, factors, side, ctx, **kwargs):
        assert ctx['leverage'] == 10
        return _candidate(candles, factors, side, ctx, **kwargs)
    monkeypatch.setattr(se, 'evaluate_entry', entry)
    monkeypatch.setattr(bt, 'compute_factors', lambda rows: {'atr_pct': 1, 'ema_slow': 100, 'macd_hist': 0})
    bars = _flat_bars(124, step)
    params = bt.BTParams(leverage=10)
    result = bt.run_rules_backtest(bars, [], [], params, period, end_ms=122 * step)
    assert result['equity'][0]['equity'] == 10000  # decision bar has no fill yet
    assert result['journal'][0]['holdingBars'] == 1
    assert result['journal'][0]['holdingTimeMin'] == step / 60_000
    assert result['journal'][0]['leverage'] == 10
    for bar in bars[122:]:
        bar.update(o=10000, h=10000, l=10000, c=10000)
    again = bt.run_rules_backtest(bars, [], [], params, period, end_ms=122 * step)
    assert again == result


def test_backtest_signal_exit_uses_current_ema_not_opening_ema(monkeypatch):
    monkeypatch.setattr(se, 'evaluate_entry', _candidate)
    def factors(rows):
        return {'atr_pct': 1, 'ema_slow': 200 if rows[-1]['ts'] == 120 * 300_000 else 90,
                'macd_hist': -1}
    monkeypatch.setattr(bt, 'compute_factors', factors)
    result = bt.run_rules_backtest(_flat_bars(125), [], [])
    assert len(result['journal']) == 1
    assert result['journal'][0]['exitReason'] == '回测结束强平'


def test_backtest_restores_live_constants_on_exception(monkeypatch):
    old = se.SCORE_MIN
    def broken(*args, **kwargs):
        raise RuntimeError('data error')
    monkeypatch.setattr(bt, '_run_rules_backtest', broken)
    with pytest.raises(RuntimeError, match='data error'):
        bt.run_rules_backtest([], [], [], bt.BTParams(score_min=old + 10))
    assert se.SCORE_MIN == old
