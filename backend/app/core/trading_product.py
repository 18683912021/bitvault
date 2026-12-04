"""Pure product resolution shared by paper and exchange execution."""
from __future__ import annotations

import math


def resolve_trading_product(instrument: dict, leverage: int = 1,
                            td_mode: str | None = None, *, reduce_only: bool = False) -> dict:
    """Resolve cash spot, margin spot or perpetuals without changing order size.

    DataService always includes ``lever``: an empty/unknown value cannot authorize
    a new margin position. Minimal offline fixtures predating that field may omit
    it, but production fallback instruments explicitly set it to None.
    """
    try:
        lev = int(leverage)
        if not math.isfinite(float(leverage)) or float(leverage) != lev or lev < 1:
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        raise ValueError("杠杆必须是大于等于 1 的整数") from None
    mode = "cross" if td_mode == "cross_margin" else td_mode
    if mode not in (None, "cash", "cross", "isolated"):
        raise ValueError(f"不支持的交易模式 {td_mode}")
    inst_type = instrument.get("instType")
    if inst_type == "SWAP":
        if mode == "cash":
            raise ValueError("永续合约不能使用 cash 现货模式")
        return {"kind": "swap", "td_mode": mode or "isolated", "leverage": lev}
    if inst_type != "SPOT":
        raise ValueError(f"不支持的产品类型 {inst_type}")
    if mode == "cash" and lev > 1:
        raise ValueError("cash 现货模式只支持 1x；借币交易需使用杠杆现货模式")
    if lev == 1 and mode not in ("isolated", "cross"):
        return {"kind": "cash", "td_mode": "cash", "leverage": 1}
    if not reduce_only and "lever" in instrument:
        try:
            available = float(instrument.get("lever") or 0)
        except (TypeError, ValueError):
            available = 0.
        if not math.isfinite(available) or available <= 1:
            raise ValueError(f"{instrument.get('instId', '')} 不支持杠杆现货或杠杆规格尚未确认，禁止借币开仓")
        if lev > available:
            raise ValueError(f"杠杆 {lev}x 超过该现货标的上限 {available:g}x")
    return {"kind": "margin", "td_mode": mode or "isolated", "leverage": lev}
