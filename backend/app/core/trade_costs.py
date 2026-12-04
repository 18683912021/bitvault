"""Pure cost calculations shared by position management and historical replay."""
from __future__ import annotations

import math


def round_trip_pnl(value: float) -> float:
    """USDT ledger precision, applied after aggregating every fill in a round."""
    return round(value, 8)


def net_breakeven_trigger(*, side: str, entry: float, remaining_base: float,
                         realized_gross: float, paid_fees: float,
                         exit_fee_rate: float, slippage: float) -> float | None:
    """Trigger whose estimated remaining fill brings the whole trade to net zero.

    paid_fees includes the entire opening fee and already paid closing fees.
    Realized gross and entry use actual fills, so past slippage is not deducted twice.
    This is an estimate, not a guarantee against gaps or changing execution costs.
    """
    values = (entry, remaining_base, realized_gross, paid_fees, exit_fee_rate, slippage)
    if not all(math.isfinite(v) for v in values):
        return None
    if entry <= 0 or remaining_base <= 0 or not 0 <= exit_fee_rate < 1 or not 0 <= slippage < 1:
        return None
    deficit_per_base = (paid_fees - realized_gross) / remaining_base
    if side == "long":
        result = (entry + deficit_per_base) / ((1 - exit_fee_rate) * (1 - slippage))
    elif side == "short":
        result = (entry - deficit_per_base) / ((1 + exit_fee_rate) * (1 + slippage))
    else:
        return None
    return result if result > 0 and math.isfinite(result) else None
