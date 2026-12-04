"""Check post-deployment paper fills against cash at each flat-account boundary."""
from __future__ import annotations

import logging
import math

from app import db
from app.trading.roundtrips import paper_round_trips_since

log = logging.getLogger("bitvault.paper")
ANCHOR_KEY = "paper_validation_anchor"


def _has_position(account: dict) -> bool:
    return (bool(account.get("lev_positions")) or
            any(abs(float(q)) > 1e-12 for q in account.get("coins", {}).values()))


def forward_pnl() -> dict:
    anchor = db.get_setting(ANCHOR_KEY)
    if not anchor:
        return {"state": "not_started"}
    if db.query_one("SELECT id FROM audit_logs WHERE id>? AND action='paper_reset' LIMIT 1",
                    (anchor["after_audit_id"],)):
        return {"state": "account_reset", "baseline": anchor}

    account = db.get_setting("paper_account")
    ledger = paper_round_trips_since(anchor["after_fill_id"], anchor["after_audit_id"])
    rounds = ledger["rounds"]
    known = ledger["accounting_complete"] and all(r["accounting_complete"] for r in rounds)

    def total(field: str, rows: list[dict]) -> float | None:
        if known and rows:
            return round(math.fsum(r[field] for r in rows), 8)
        return None

    net = total("pnl", rounds)
    cash_change = difference = None
    if not account or not known:
        state = "incomplete"
    elif _has_position(account):
        state = "open" if ledger["open_rounds"] else "incomplete"
    elif ledger["open_rounds"]:
        state = "incomplete"
    else:
        cash_change = round(float(account["usdt"]) - anchor["opening_cash"], 8)
        difference = round(cash_change - (net or 0.0), 8)
        if abs(difference) > 0.000001:
            state = "mismatch"
        else:
            state = "verified" if rounds else "awaiting_fills"
    by_source: dict[str, list[dict]] = {}
    for r in rounds:
        by_source.setdefault(r["source"], []).append(r)
    return {"baseline": anchor, "state": state, "fill_count": ledger["fill_count"],
            "last_fill_id": ledger["last_fill_id"], "closed_rounds": len(rounds),
            "open_rounds": len(ledger["open_rounds"]), "realized_gross": total("realized_gross", rounds),
            "opening_fees": total("opening_fee", rounds), "closing_fees": total("closing_fee", rounds),
            "net_pnl": net, "flat_cash_change": cash_change, "difference": difference,
            "by_open_source": {s: {"rounds": len(rows), "net_pnl": total("pnl", rows)}
                               for s, rows in by_source.items()}}


def observe_flat_account(account: dict) -> None:
    """Audit a completed fill or dust settlement without interrupting order processing."""
    try:
        if _has_position(account):
            return
        result = forward_pnl()
        if result["state"] in ("verified", "mismatch", "incomplete"):
            db.add_audit("system", "paper_forward_pnl", result,
                         "ok" if result["state"] == "verified" else "check")
    except Exception:
        log.exception("模拟盘成交后对账失败")
