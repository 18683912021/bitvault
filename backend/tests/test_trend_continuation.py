# 趋势延续入口（trend_continuation）回归测试。
#
# 背景：多轮只读审计确认——严格 breakout_retest（近40根极值突破 +0.3ATR + 最近2根窄带回踩）
# 与近期真实强势上涨形态重合率仅 2/9，导致 9 段 ≥2R 上涨段 0 捕获。
# 本入口只**增加候选**：原 breakout_retest 逐字保留；新候选仍走同一套
# score → plan_trade → check_gate（11 项）→ 仓位/风控 → OMS 链路。
# chase 仅增加"明确趋势延续场景下的量比/超买豁免"，EMA21 距离分支与其余防护不变。
import copy

from app.brain import signal_engine as se
from app.brain.autopilot import _setup_gate
from app.brain.factor_engine import compute_factors

BASE = 2600.0


def mk_candles(breakout=True, invalidate=False, vol_spike=False, n=80):
    """构造 5m K 线：宽基底窄幅震荡 → 向上突破近40根高点。

    基底振幅 ±0.25%（h/l 各 0.4%）→ ATR≈0.8% 价格；末段 3 根收盘 1.006/1.0095/1.011×基价，
    即"突破 level(≈1.0065) + 0.3×ATR"且"距突破位 ≈0.56×ATR"（符合趋势延续几何）。
    """
    cs = []
    for i in range(n - 3):
        px = BASE * (1 + (0.0025 if i % 2 else -0.0025))
        cs.append({"ts": 1_700_000_000_000 + i * 300_000, "o": px, "h": px * 1.004,
                   "l": px * 0.996, "c": px, "vol": 100.0})
    if breakout:
        for up in (0.006, 0.0095, 0.011):
            px = BASE * (1 + up)
            cs.append({"ts": 1_700_000_000_000 + len(cs) * 300_000, "o": px * 0.999,
                       "h": px * 1.0006, "l": px * 0.9985, "c": px, "vol": 100.0})
    else:                                   # 无突破：延续基底震荡
        for k in range(3):
            px = BASE * (1 + (0.002 if k % 2 else -0.002))
            cs.append({"ts": 1_700_000_000_000 + len(cs) * 300_000, "o": px, "h": px * 1.004,
                       "l": px * 0.996, "c": px, "vol": 100.0})
    if invalidate:                          # 有效跌破：收盘 < level − 0.2×ATR
        px = BASE * 0.997
        cs.append({"ts": 1_700_000_000_000 + len(cs) * 300_000, "o": px * 1.002, "h": px * 1.003,
                   "l": px * 0.997, "c": px, "vol": 100.0})
    if vol_spike:
        cs[-1] = dict(cs[-1], vol=1000.0)
    return cs


def fac_of(candles, **over):
    """真实因子 + 测试可控覆盖（regime 分类器不在本测试范围内）。"""
    return dict(compute_factors(candles), regime="trend_up", **over)


def plan_of(candles, side="long", entry=None, risk_pct=0.006, risk_atr_x=1.5, next_res=None):
    fac = compute_factors(candles)
    entry = entry if entry is not None else candles[-1]["c"]
    risk = entry * risk_pct
    return {"entry": entry, "sl": entry - risk, "tp": entry + 2.5 * risk,
            "risk_dist": risk, "reward_dist": 2.5 * risk, "rr": 2.5,
            "rr_target": 2.5, "risk_atr_x": risk_atr_x, "sl_basis": "atr",
            "regime": fac.get("regime"), "next_resistance": next_res}, fac


# ============ ① 原路径必须逐字不变 ============
def test_original_setup_gate_unchanged():
    """原 breakout_retest / official / research_pullback 行为完全保持。"""
    assert _setup_gate("breakout_retest", True, "breakout_retest", "official") is None
    assert _setup_gate("none", True, "breakout_retest", "official") == "无形态(require_setup)"
    assert _setup_gate("pullback", True, "breakout_retest", "official") == "非指定形态(需breakout_retest)"
    assert _setup_gate("pullback", True, "breakout_retest", "research_pullback") is None
    # 开启趋势延续入口后，pullback 在 official 下仍不放行
    assert _setup_gate("pullback", True, "breakout_retest", "official", True) == "非指定形态(需breakout_retest)"
    # 趋势延续形态：开关关闭时被拒，开启时放行
    assert _setup_gate("trend_continuation", True, "breakout_retest", "official") == "趋势延续入口未启用"
    assert _setup_gate("trend_continuation", True, "breakout_retest", "official", True) is None


def test_chase_default_behavior_unchanged():
    """未进入趋势延续场景时，chase 三个分支行为与原来一致。"""
    assert se.chase_blocked({"volume_ratio": 5.0}, "long") == "量比 5.0 异常放大，禁止追多"
    assert se.chase_blocked({"bb_pos": 0.99, "rsi_14": 60}, "long") == "超买过热（bb=0.99 RSI=60），禁止追多"
    assert "禁止追多" in se.chase_blocked({"ema21_dist_pct": 3.0, "atr_pct": 0.2}, "long")
    assert se.chase_blocked({}, "long") == ""
    # SHORT 镜像
    assert se.chase_blocked({"volume_ratio": 5.0}, "short") == "量比 5.0 异常放大，禁止追空"
    assert se.chase_blocked({"bb_pos": 0.01, "rsi_14": 20}, "short") == "超卖过热（bb=0.01 RSI=20），禁止追空"


# ============ ② 新入口 Case A–K ============
def test_case_a_trend_continuation_allowed():
    """Case A：4H/1H 同向 + 有效突破 + 浅回踩 + EMA9>EMA21 + close>EMA21 + sl_range 正常 + RR 正常 → 放行进入后续 gate。"""
    cs = mk_candles()
    fac = fac_of(cs)
    res = se.detect_trend_continuation(cs, fac, "long", "up", "up")
    assert res["setup"] == "trend_continuation", res
    plan, _ = plan_of(cs, risk_pct=0.006, risk_atr_x=1.5)
    ok, checks = se.check_gate(cs, fac, "long", 80, plan,
                              {"htf_4h": "up", "htf_1h": "up", "halted": False,
                               "drawdown_pct": 0.0, "loss_streak": 0, "leverage": 10})
    assert ok, [(c["check"], c["why"]) for c in checks if not c["ok"]]


def test_case_b_no_breakout_rejected():
    """Case B：没有有效突破 → 不允许。"""
    cs = mk_candles(breakout=False)
    fac = fac_of(cs)
    assert se.detect_trend_continuation(cs, fac, "long", "up", "up")["setup"] == "none"


def test_case_c_invalidated_rejected():
    """Case C：有效跌破结构 → 不允许。"""
    cs = mk_candles(invalidate=True)
    fac = fac_of(cs)
    assert se.detect_trend_continuation(cs, fac, "long", "up", "up")["setup"] == "none"


def test_case_d_htf_mismatch_rejected():
    """Case D：4H/1H 方向不一致 → 不允许（SHORT 镜像同样）。"""
    cs = mk_candles()
    fac = fac_of(cs)
    assert se.detect_trend_continuation(cs, fac, "long", "up", "down")["setup"] == "none"
    assert se.detect_trend_continuation(cs, fac, "long", "down", "up")["setup"] == "none"
    assert se.detect_trend_continuation(cs, fac, "long", "range", "up")["setup"] == "none"


def test_case_e_sl_range_blocks_exemption_and_entry():
    """Case E：sl_range 超限 → 不能进入趋势延续豁免，且 gate 仍然拦。"""
    cs = mk_candles()
    fac = fac_of(cs)
    plan, _ = plan_of(cs, risk_pct=0.006, risk_atr_x=3.6)      # > MAX_SL_ATR_X
    assert se.trend_continuation_context(cs, fac, "long", "up", "up", plan=plan) is None
    fac2 = fac_of(cs, volume_ratio=5.0)
    assert se.chase_blocked(fac2, "long", tc_exempt=False) != "", "sl_range 不正常时不得豁免 chase"
    ok, checks = se.check_gate(cs, fac2, "long", 80, plan,
                              {"htf_4h": "up", "htf_1h": "up", "halted": False,
                               "drawdown_pct": 0.0, "loss_streak": 0, "leverage": 10})
    assert not ok
    assert any(c["check"] == "sl_range" and not c["ok"] for c in checks)


def test_case_f_structure_room_not_bypassed():
    """Case F：structure_room 阻塞 → 新入口不得绕过。"""
    cs = mk_candles()
    fac = fac_of(cs)
    entry = cs[-1]["c"]
    plan, _ = plan_of(cs, entry=entry, next_res=entry + entry * 0.0005)   # 阻力近在咫尺
    ok, checks = se.check_gate(cs, fac, "long", 80, plan,
                              {"htf_4h": "up", "htf_1h": "up", "halted": False,
                               "drawdown_pct": 0.0, "loss_streak": 0, "leverage": 10})
    assert not ok and any(c["check"] == "structure_room" and not c["ok"] for c in checks)


def test_case_g_score_and_gate_not_bypassed():
    """Case G：score / gate 不通过 → 新入口不得绕过。"""
    cs = mk_candles()
    fac = fac_of(cs)
    plan, _ = plan_of(cs)
    ok, checks = se.check_gate(cs, fac, "long", 30, plan,          # score < SCORE_MIN
                              {"htf_4h": "up", "htf_1h": "up", "halted": False,
                               "drawdown_pct": 0.0, "loss_streak": 0, "leverage": 10})
    assert not ok and any(c["check"] == "score" and not c["ok"] for c in checks)


def test_case_h_volume_spike_exempted_in_trend_continuation():
    """Case H：仅 volume_ratio>3.5，但趋势延续条件全部满足 → 可进入后续正常 gate。"""
    cs = mk_candles(vol_spike=True)
    fac = fac_of(cs)
    assert fac["volume_ratio"] > se.CHASE_VOL_RATIO, fac["volume_ratio"]
    assert se.trend_continuation_context(cs, fac, "long", "up", "up") is not None
    assert se.chase_blocked(fac, "long", tc_exempt=True) == ""
    plan, _ = plan_of(cs)
    ok, checks = se.check_gate(cs, fac, "long", 80, plan,
                              {"htf_4h": "up", "htf_1h": "up", "halted": False,
                               "drawdown_pct": 0.0, "loss_streak": 0, "leverage": 10})
    ch = {c["check"]: c for c in checks}
    assert ch["chase"]["ok"], ch["chase"]
    assert ok, [(c["check"], c["why"]) for c in checks if not c["ok"]]


def test_case_i_volume_spike_blocked_outside_trend_continuation():
    """Case I：volume_ratio>3.5 但不是趋势延续场景 → 原 chase 继续阻止。"""
    cs = mk_candles(vol_spike=True)
    fac = fac_of(cs)
    assert se.trend_continuation_context(cs, fac, "long", "up", "down") is None
    assert se.chase_blocked(fac, "long", tc_exempt=False) != ""
    plan, _ = plan_of(cs)
    ok, checks = se.check_gate(cs, fac, "long", 80, plan,
                              {"htf_4h": "up", "htf_1h": "down", "halted": False,
                               "drawdown_pct": 0.0, "loss_streak": 0, "leverage": 10})
    assert not ok and any(c["check"] == "chase" and not c["ok"] for c in checks)


def test_case_j_overbought_blocked_outside_trend_continuation():
    """Case J：BB>0.92 但不是趋势延续场景 → 原 chase 继续阻止。"""
    cs = mk_candles()
    fac = fac_of(cs, bb_pos=0.99, rsi_14=60, volume_ratio=1.0)
    assert se.trend_continuation_context(cs, fac, "long", "up", "down") is None
    assert "超买过热" in se.chase_blocked(fac, "long", tc_exempt=False)


def test_case_k_overbought_exempted_but_other_gates_still_apply():
    """Case K：BB>0.92 且趋势延续条件满足 → 不因 BB 单独阻止，但其他安全门仍必须通过。"""
    cs = mk_candles()
    fac = fac_of(cs, bb_pos=0.99, rsi_14=60, volume_ratio=1.0)
    assert se.trend_continuation_context(cs, fac, "long", "up", "up") is not None
    assert se.chase_blocked(fac, "long", tc_exempt=True) == ""
    entry = cs[-1]["c"]
    plan, _ = plan_of(cs, entry=entry, next_res=entry + entry * 0.0005)      # structure_room 会拦
    ok, checks = se.check_gate(cs, fac, "long", 80, plan,
                              {"htf_4h": "up", "htf_1h": "up", "halted": False,
                               "drawdown_pct": 0.0, "loss_streak": 0, "leverage": 10})
    ch = {c["check"]: c for c in checks}
    assert ch["chase"]["ok"], "趋势延续场景下 chase 应放行"
    assert not ch["structure_room"]["ok"] and not ok, "其余安全门必须继续生效"


def test_short_mirror_trend_continuation():
    """SHORT 镜像：下行突破 + 4H/1H=down + close<EMA21 且 EMA9<EMA21 → 允许。"""
    cs = mk_candles()
    for c in cs:                               # 镜像为下跌序列
        c["o"], c["h"], c["l"], c["c"] = 2 * BASE - c["o"], 2 * BASE - c["l"], 2 * BASE - c["h"], 2 * BASE - c["c"]
    fac = fac_of(cs)
    res = se.detect_trend_continuation(cs, fac, "short", "down", "down")
    assert res["setup"] == "trend_continuation", res
    assert se.trend_continuation_context(cs, fac, "short", "down", "up") is None
