"""Cost-aware exits and persisted venue-local protections use confirmed fills."""
import asyncio
import time
from types import SimpleNamespace

import pytest

from app.brain.autopilot import Autopilot
from app.brain.factor_engine import compute_factors
from app.core.trade_costs import net_breakeven_trigger
from app.paper.paper_engine import PaperEngine
from app.risk.risk_engine import RiskBlocked
from conftest import FakeRisk
from test_position_dust import FakeData, ETH, ETH_SWAP, _ap, _fund, _mk_pos
from test_roundtrip_accounting import fill


@pytest.mark.parametrize('side', ['long', 'short'])
def test_breakeven_covers_paid_and_remaining_execution_costs(side):
    trigger = net_breakeven_trigger(side=side, entry=2600, remaining_base=.75,
        realized_gross=2, paid_fees=3.2, exit_fee_rate=.001, slippage=.0002)
    execution = trigger * (1.0002 if side == 'short' else .9998)
    pnl = (2600-execution if side == 'short' else execution-2600)*.75 + 2 - 3.2 - execution*.75*.001
    assert pnl == pytest.approx(0, abs=1e-10)
    assert trigger > 2600 if side == 'long' else trigger < 2600


def test_loss_streak_uses_whole_round_and_survives_restart(fresh_db):
    now = int(time.time()*1000)
    data = FakeData([ETH])
    _fund(fresh_db)
    paper = PaperEngine(data, FakeRisk())
    for i in range(3):
        ts = now-100000+i*10000
        fill(fresh_db, f'o{i}', 'buy', 100, 1, .1, ts, source='autopilot:open')
        # Each trade has a winning TP fragment but an overall loss.
        fill(fresh_db, f't{i}', 'sell', 101, .25, .02525, ts+1000, reduce=True)
        fill(fresh_db, f'c{i}', 'sell', 99, .75, .07425, ts+2000, reduce=True)
    ap = _ap(data, paper)
    assert ap._loss_streak == 3
    assert ap._sleep_until > now
    ap._paper_peak_equity = 11000
    ap._save_trade_state()
    resumed = _ap(data, paper)
    assert resumed._loss_streak == 3
    assert resumed._sleep_until == ap._sleep_until
    assert resumed._paper_peak_equity == 11000
    assert resumed._open_block_reason(now).startswith('连亏')
    resumed.svc.venue = 'okx'
    resumed._restore_trade_state()
    assert resumed._loss_streak == 0 and resumed._sleep_until == 0


def test_switch_does_not_erase_recorded_position_plan(fresh_db):
    data = FakeData([ETH])
    _fund(fresh_db)
    paper = PaperEngine(data, FakeRisk())
    ap = _ap(data, paper)
    ap.position = _mk_pos()
    ap.position.update(tp1_done=True, sl_px=2630, pending_close={'cl_ord_id':'pending','requested':.1})
    ap._save_trade_state()
    restored = _ap(data, paper)
    assert restored.position['tp1_done']
    assert restored.position['sl_px'] == 2630
    assert restored.position['pending_close']['cl_ord_id'] == 'pending'


def test_live_executor_never_falls_back_to_paper(fresh_db):
    data = FakeData([ETH])
    ap = Autopilot(data, PaperEngine(data, FakeRisk()), FakeRisk())
    ap.svc = SimpleNamespace(venue='okx', has_key=lambda:False, oms=None)
    with pytest.raises(RiskBlocked):
        ap._executor()


def test_swap_short_quantity_and_notional_are_normalized(fresh_db):
    data = FakeData([ETH_SWAP], last=2600)
    ap = _ap(data, PaperEngine(data, FakeRisk()), venue='okx', inst_id='ETH-USDT-SWAP',
        okx_positions=[{'instId':'ETH-USDT-SWAP','pos':-3,'avgPx':2500,'posSide':'net','lever':'10'}])
    pos = ap._account_summary()['positions'][0]
    assert pos['side'] == 'short' and pos['sz'] == 3
    assert pos['notional'] == 780  # 3 contracts x .1 ETH x 2600
    assert pos['leverage'] == 10


def test_unfilled_tp_does_not_advance_state(fresh_db):
    data = FakeData([ETH], last=2640)
    _fund(fresh_db)
    ap = _ap(data, PaperEngine(data, FakeRisk()))
    ap.position = _mk_pos(entry=2600, sz=1, risk=20)
    async def not_filled(*args, **kwargs):
        return {'ok':False, 'filled':0, 'reason':'unfilled'}
    ap._close_position = not_filled
    old_sl = ap.position['sl_px']
    asyncio.run(ap._manage_position('ETH-USDT',2640))
    assert not ap.position['tp1_done']
    assert ap.position['sl_px'] == old_sl


def test_factor_regime_is_price_scale_invariant():
    bars = [{'o':100+i*.1,'h':100.2+i*.1,'l':99.8+i*.1,'c':100.1+i*.1,'vol':100} for i in range(100)]
    bars[-1]['h'] += 1
    bars[-1]['l'] -= 1
    f = compute_factors(bars)
    small = compute_factors([{**b, **{k:b[k]/1e5 for k in ('o','h','l','c')}} for b in bars])
    assert f['regime'] == small['regime'] == 'extreme'
    assert small['ema_fast'] == pytest.approx(f['ema_fast']/1e5)


def test_confirmed_bar_reaches_guarded_decision_wrapper(fresh_db, monkeypatch):
    from app.core import event_bus
    data = FakeData([ETH])
    _fund(fresh_db)
    ap = _ap(data, PaperEngine(data, FakeRisk()))
    ap.enable()
    async def exercise():
        queue = asyncio.Queue()
        monkeypatch.setattr(event_bus, 'subscribe', lambda topics: queue)
        reached = asyncio.Event()
        async def decide():
            assert ap._deciding is True
            reached.set()
        ap._decide_and_act_locked = decide
        task = asyncio.create_task(ap._bar_loop())
        queue.put_nowait(('bar', {'inst_id':'ETH-USDT','period':'5m','confirm':'1'}, 0))
        await asyncio.wait_for(reached.wait(), 1)
        assert not ap._deciding
        task.cancel()
        await task
    asyncio.run(exercise())


def test_disabled_venue_keeps_position_management_running(fresh_db):
    data = FakeData([ETH])
    _fund(fresh_db)
    ap = _ap(data, PaperEngine(data, FakeRisk()))
    ap.disable()
    calls = []
    async def start():
        calls.append('start')
    async def stop():
        calls.append('stop')
    ap.start, ap.stop = start, stop
    async def exercise():
        ap.on_venue_switch()
        await asyncio.sleep(0)
    asyncio.run(exercise())
    assert calls == ['start']
