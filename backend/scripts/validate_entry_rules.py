"""Reproducible diagnostic replay on public OKX candles; never submits orders.

Each study fixes its dates and candidates before replaying BTC and ETH.
Results exclude borrow interest/funding and are not proof of future profitability.
The recent validation window includes previously reviewed live trades, so this is
historical validation, not an untouched prospective holdout.
"""
from __future__ import annotations

import argparse
import concurrent.futures
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import sys
import ssl
import certifi
import httpx
import time
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.backtest.rules_backtest import BTParams, PERIOD_MS, WARMUP, mid_htf_period, run_rules_backtest
from app.brain.signal_engine import RESEARCH_PULLBACK_HTF

DAY = 86_400_000
END = int(datetime(2026, 10, 8, tzinfo=timezone.utc).timestamp() * 1000)
START = END - 90 * DAY
SPLIT = START + 63 * DAY
SYMBOLS = ('BTC-USDT', 'ETH-USDT')
CANDIDATES = {
    'repaired_baseline': {},
    'adx25': {'min_trend_adx': 25},
    'tc_momentum8': {'tc_momentum_min': 8},
    'price_breakeven_control': {'net_breakeven': False},
}


@dataclass(frozen=True)
class Study:
    start: int
    split: int
    end: int
    cache_dir: str
    candidates: dict[str, dict]
    period: str = '5m'
    leverage: int = 1

    def data_periods(self) -> tuple[str, str, str]:
        return self.period, mid_htf_period(self.period), '4H'


OCTOBER = Study(START, SPLIT, END, 'entry_validation_20261008', CANDIDATES)
DECEMBER_MINUTE = Study(
    int(datetime(2026, 11, 7, tzinfo=timezone.utc).timestamp() * 1000),
    int(datetime(2026, 11, 22, tzinfo=timezone.utc).timestamp() * 1000),
    int(datetime(2026, 12, 7, 1, tzinfo=timezone.utc).timestamp() * 1000),
    'paper_review_20261207_1m',
    {'workspace_baseline': {}, RESEARCH_PULLBACK_HTF: {'strategy_mode': RESEARCH_PULLBACK_HTF}},
    period='1m', leverage=10,
)
STUDIES = {
    'october': OCTOBER,
    'paper-htf': Study(
        int(datetime(2026, 9, 1, tzinfo=timezone.utc).timestamp() * 1000),
        int(datetime(2026, 11, 1, tzinfo=timezone.utc).timestamp() * 1000),
        int(datetime(2026, 12, 4, 13, 20, tzinfo=timezone.utc).timestamp() * 1000),
        'paper_review_20261204',
        {'workspace_baseline': {}, RESEARCH_PULLBACK_HTF: {'strategy_mode': RESEARCH_PULLBACK_HTF}},
    ),
    'paper-htf-1m': DECEMBER_MINUTE,
    'paper-htf-5m': replace(DECEMBER_MINUTE, period='5m', cache_dir='paper_review_20261207_5m'),
}


def validate_bars(rows, symbol, period, start, end):
    pm = PERIOD_MS[period]
    if len(rows) != (end - start) // pm:
        raise ValueError(f'{symbol} {period}: candle count does not cover this study window')
    for i, row in enumerate(rows):
        if (row['ts'] != start + i * pm
                or not all(math.isfinite(row[k]) for k in ('o', 'h', 'l', 'c', 'vol'))
                or not 0 < row['l'] <= min(row['o'], row['c']) <= max(row['o'], row['c']) <= row['h']
                or row['vol'] < 0):
            raise ValueError(f'{symbol} {period}: invalid or missing candle at {start + i * pm}')


def fetch(symbol, period, cache, study=OCTOBER):
    target = cache / f'{symbol}-{period}.json'
    pm = PERIOD_MS[period]
    warm_start = study.start - (WARMUP * pm if period == '1m' else 15 * DAY)
    end = study.end // pm * pm  # Only bars that closed by the cutoff.
    if target.exists():
        cached = json.loads(target.read_text())
        validate_bars(cached, symbol, period, warm_start, end)
        return cached
    client = httpx.Client(trust_env=False, verify=ssl.create_default_context(cafile=certifi.where()),
                          headers={"User-Agent": "BitVault-Research/1.0"}, timeout=20)
    partial = target.with_suffix(".partial.json")
    saved = json.loads(partial.read_text()) if partial.exists() else []
    rows = {r["ts"]: r for r in saved if warm_start <= r["ts"] < end}
    cursor = min(rows) if rows else end
    while cursor > warm_start:
        query = urlencode(dict(instId=symbol, bar=period, after=cursor, limit=300))
        url = 'https://www.okx.com/api/v5/market/history-candles?' + query
        for attempt in range(4):
            try:
                response = client.get(url)
                response.raise_for_status()
                payload = response.json()
                if payload.get('code') != '0':
                    raise RuntimeError(payload)
                batch = payload['data']
                break
            except Exception:
                if attempt == 3:
                    raise
                time.sleep(attempt + 1)
        if not batch:
            raise RuntimeError(f'{symbol} {period}: history ended early')
        oldest = min(int(r[0]) for r in batch)
        if oldest >= cursor:
            raise RuntimeError('Non-decreasing history cursor')
        for r in batch:
            if str(r[8]) == '1' and warm_start <= int(r[0]) < end:
                rows[int(r[0])] = dict(ts=int(r[0]), o=float(r[1]), h=float(r[2]),
                                      l=float(r[3]), c=float(r[4]), vol=float(r[5]))
        cursor = oldest
        partial.write_text(json.dumps(sorted(rows.values(), key=lambda r: r["ts"]), separators=(",", ":")))
        if len(rows) % 3000 < 300:
            print(f"progress {symbol} {period}: {len(rows)} bars", flush=True)
        time.sleep(.12)
    out = sorted(rows.values(), key=lambda r: r['ts'])
    validate_bars(out, symbol, period, warm_start, end)
    target.write_text(json.dumps(out, separators=(',', ':')))
    partial.unlink(missing_ok=True)
    client.close()
    print(f'downloaded {symbol} {period}: {len(out)} confirmed bars', flush=True)
    return out


def replay(job):
    symbol, name, overrides, cache, study = job
    period, mid_period, _ = study.data_periods()
    rows = {period: json.loads((cache / f'{symbol}-{period}.json').read_text())
            for period in study.data_periods()}
    bar_ms = PERIOD_MS[period]
    p = replace(BTParams(symbol=symbol, strategy_mode='research_pullback', leverage=study.leverage,
                         cooldown_bars=15 * 60_000 // bar_ms,
                         loss_pause_bars=60 * 60_000 // bar_ms), **overrides)
    result = dict(symbol=symbol, candidate=name, params=vars(p), windows={})
    for window, start, end in [('train', study.start, study.split), ('validation', study.split, study.end)]:
        r = run_rules_backtest(rows[period], rows['4H'], rows[mid_period], p, period, start, end)
        result['windows'][window] = r['metrics']
        result['windows'][window]['start_ms'] = start
        result['windows'][window]['end_ms'] = end
        result['windows'][window]['journal'] = r['journal']
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--study', choices=STUDIES, default='october')
    parser.add_argument('--cache', type=Path)
    parser.add_argument('--download-only', action='store_true')
    parser.add_argument('--symbols', nargs='+', choices=SYMBOLS, default=SYMBOLS)
    args = parser.parse_args()
    study = STUDIES[args.study]
    cache = args.cache or Path(__file__).resolve().parents[1] / 'data' / study.cache_dir
    cache.mkdir(parents=True, exist_ok=True)
    print('Fixed candidates and chronological split:', study.candidates, study.start, study.split, study.end, flush=True)
    inputs = [(symbol, period) for symbol in args.symbols for period in study.data_periods()]
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(fetch, symbol, period, cache, study) for symbol, period in inputs]
        for future in concurrent.futures.as_completed(futures):
            future.result()
    if args.download_only:
        return
    jobs = [(symbol, name, override, cache, study) for symbol in args.symbols for name, override in study.candidates.items()]
    with concurrent.futures.ProcessPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(replay, jobs))
    paths = [cache / f'{symbol}-{period}.json' for symbol, period in inputs]
    data_files = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}
    report = dict(source='https://www.okx.com/api/v5/market/history-candles',
                  study=args.study, period=study.period, generated_at_ms=int(time.time() * 1000),
                  start_ms=study.start, split_ms=study.split, end_ms=study.end,
                  untouched_holdout=False, data_sha256=data_files,
                  caveats=['Fees 0.1% per side; slippage 0.02% per side.',
                           'No borrow interest or funding; short is hypothetical, not full product accounting.',
                           'Signals use confirmed bars; entries execute next bar open; stops before TP within a bar.',
                           'Fixed 200 USDT max notional, 10000 USDT equity; production leverage/product caps may differ.',
                           'Persistent full-round loss streak may pause after five losses; no reset to manufacture samples.',
                           'Validation contains previously reviewed recent trades; prospective evidence still required.'],
                  results=results)
    target = cache / ('report.json' if len(args.symbols) == 2 else args.symbols[0] + '-report.json')
    target.write_text(json.dumps(report, ensure_ascii=False, indent=2))
    for r in results:
        print(r['symbol'], r['candidate'], {w: {k: r['windows'][w].get(k) for k in ('round_trips', 'net_pnl', 'profit_factor', 'max_consec_losses', 'max_dd_pct')} for w in r['windows']}, flush=True)
    print('Report:', target, flush=True)


if __name__ == '__main__':
    main()
