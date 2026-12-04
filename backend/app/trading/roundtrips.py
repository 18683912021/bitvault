"""FIFO 成交归因：保留 closed 分段接口，rounds 按开仓订单聚合到清仓。

数量为交易所单位；现货乘数为 1，SWAP 只使用订单留存的 ct_val。
source 仅作展示，不用于判定开平仓或归属。手续费在分摊后同步减少，严格守恒。
"""
from __future__ import annotations

import json
import math
from collections import defaultdict

from app import db
from app.core.trade_costs import round_trip_pnl

_EPS = 1e-12


def _load_fills(venue: str, inst_id: str | None, after_id: int = 0) -> list[dict]:
    sql = (
        "SELECT t.id AS fill_id, t.ts, t.inst_id, t.side, t.px, t.sz, t.fee, t.fee_ccy,"
        " t.cl_ord_id, o.id AS order_id, o.source, o.pos_side, o.reduce_only, o.ct_val,"
        " o.state AS order_state, o.td_mode, o.margin_ccy, o.leverage FROM trades t JOIN orders o ON t.cl_ord_id = o.cl_ord_id"
        " WHERE o.venue=? AND t.id>?"
    )
    args: list = [venue, after_id]
    if inst_id:
        sql += " AND t.inst_id=?"
        args.append(inst_id)
    return db.query(sql + " ORDER BY t.ts ASC, t.id ASC", args)


def _load_dust(venue: str, inst_id: str | None, after_id: int = 0) -> list[dict]:
    if venue != "paper":
        return []
    events = []
    for audit in db.query("SELECT id, ts, payload_json FROM audit_logs"
                          " WHERE action='paper_purge_dust' AND id>? ORDER BY ts,id", (after_id,)):
        try:
            removed = json.loads(audit["payload_json"] or "{}").get("removed", [])
        except (ValueError, TypeError, AttributeError):
            continue
        for item in removed:
            if isinstance(item, dict) and (not inst_id or item.get("inst_id") == inst_id):
                events.append(dict(item, ts=audit["ts"], audit_id=audit["id"]))
    return events


def _contract_value(fill: dict) -> float | None:
    if not str(fill["inst_id"]).endswith("-SWAP"):
        return 1.0
    try:
        ct = float(fill.get("ct_val") or 0)
    except (TypeError, ValueError):
        return None
    return ct if math.isfinite(ct) and ct > 0 else None


def _build_round_trips(fills: list[dict], dust: list[dict], venue: str, limit: int) -> dict:
    queues: dict[tuple[str, str, str, str], list[dict]] = defaultdict(list)
    books: dict[tuple[str, str, str], dict] = {}
    closed: list[dict] = []
    issues: list[dict] = []
    unmatched_fee = 0.0

    def product_key(f: dict, side: str) -> tuple[str, str, str, str]:
        mode = str(f.get("td_mode") or ("cross" if f["inst_id"].endswith("-SWAP") else
                                       "isolated" if float(f.get("leverage") or 1) > 1 else "cash"))
        ccy = str(f.get("margin_ccy") or f.get("ccy") or "").upper() if mode != "cash" else ""
        return f["inst_id"], side, mode, ccy

    def matching_segments(f: dict, side: str, purge: bool = False) -> list[dict]:
        key = product_key(f, side)
        candidates = {k: q for k, q in queues.items() if k[:2] == key[:2] and q}
        open_id = f.get("open_cl_ord_id") or (f.get("cl_ord_id") if purge else None)
        if purge and open_id:
            return [seg for q in candidates.values() for seg in q
                    if seg["book"]["open_cl_ord_id"] == open_id]
        if purge and not f.get("td_mode"):
            candidates = {k: q for k, q in candidates.items()
                          if (k[2] == "cash") == (f.get("kind") == "spot")}
        elif queues.get(key):
            return list(queues[key])
        else:
            # Older orders have no margin_ccy. Match only one compatible product;
            # two collateral currencies must never silently consume each other.
            candidates = {k: q for k, q in candidates.items()
                          if k[2] == key[2] and (not k[3] or not key[3])}
        if len(candidates) == 1:
            return list(next(iter(candidates.values())))
        if candidates:
            issues.append({"kind": "ambiguous_dust_product" if purge else "ambiguous_margin_currency",
                           "inst_id": f["inst_id"], "cl_ord_id": f.get("cl_ord_id"), "ts": f["ts"]})
        return []

    def open_fill(f: dict, side: str, qty: float, fee: float) -> None:
        # 一个开仓订单可有多笔成交；标识不依赖 source 或一个全局仓位数量。
        oid = str(f.get("cl_ord_id") or f"order:{f.get('order_id', f.get('fill_id', f['ts']))}")
        key = (f["inst_id"], side, oid)
        ct = _contract_value(f)
        qkey = product_key(f, side)
        if key not in books:
            books[key] = {"round_id": f"{venue}:{f['inst_id']}:{side}:{oid}",
                          "open_cl_ord_id": oid, "inst_id": f["inst_id"], "side": side,
                          "source": f.get("source") or "manual", "open_ts": f["ts"], "close_ts": None,
                          "td_mode": qkey[2], "margin_ccy": qkey[3],
                          "sz": 0.0, "remaining_sz": 0.0, "opening_fee": 0.0, "closing_fee": 0.0,
                          "realized_gross": 0.0, "closed_sz": 0.0, "dust_sz": 0.0,
                          "ct_val": ct, "accounting_complete": ct is not None,
                          "fee_issues": [], "_opening_fee_known": True, "_closing_fee_known": True,
                          "_open_value": 0.0, "_close_value": 0.0, "_state": f.get("order_state")}
        book = books[key]
        book["sz"] += qty
        book["remaining_sz"] += qty
        book["opening_fee"] += fee
        book["_open_value"] += f["px"] * qty
        if not f.get("fee_known", True):
            book["accounting_complete"] = False
            book["_opening_fee_known"] = False
            book["fee_issues"].append({"cl_ord_id": oid, "raw_fee": f.get("fee"), "fee_ccy": f.get("fee_ccy")})
        if ct is None or ct != book["ct_val"]:
            book["accounting_complete"] = False
            book["ct_val"] = None
        queues[qkey].append({"book": book, "sz": qty, "fee": fee, "_queue_key": qkey,
                                            "fee_known": f.get("fee_known", True),
                                            "px": f["px"], "ct_val": ct, "ts": f["ts"]})

    def close_fill(f: dict, side: str, qty: float, fee: float, *, purge: bool = False) -> float:
        nonlocal unmatched_fee
        queue = matching_segments(f, side, purge)
        remain = qty
        fee_left = fee
        open_id = f.get("open_cl_ord_id") or (f.get("cl_ord_id") if purge else None)
        for seg in list(queue):
            if remain <= _EPS:
                break
            book = seg["book"]
            if purge and open_id and book["open_cl_ord_id"] != open_id:
                continue
            take = min(seg["sz"], remain)
            opening_fee = seg["fee"] if take >= seg["sz"] - _EPS else seg["fee"] * take / seg["sz"]
            closing_fee = fee_left if take >= remain - _EPS else fee_left * take / remain
            ct = seg["ct_val"]
            close_ct = _contract_value(f) if not purge else ct
            known = ct is not None and close_ct is not None and ct == close_ct
            fee_known = seg["fee_known"] and f.get("fee_known", True)
            if purge:
                # 杠杆残仓返还原保证金（价差为零）；现货残币注销不回款（价值损失）。
                if "gross_pnl" in f:
                    gross = float(f["gross_pnl"]) * take / qty
                elif f.get("kind") == "spot":
                    gross = -seg["px"] * take * ct if ct is not None else None
                else:
                    gross = 0.0 if ct is not None else None
                close_px = 0.0 if f.get("kind") == "spot" else seg["px"]
            else:
                close_px = f["px"]
                sign = 1 if side == "long" else -1
                gross = sign * (close_px - seg["px"]) * take * ct if known else None
            if not known or gross is None or not fee_known:
                book["accounting_complete"] = False
            if not f.get("fee_known", True):
                book["_closing_fee_known"] = False
                book["fee_issues"].append({"cl_ord_id": f.get("cl_ord_id"),
                                           "raw_fee": f.get("fee"), "fee_ccy": f.get("fee_ccy")})
            book["remaining_sz"] = max(0.0, book["remaining_sz"] - take)
            book["closing_fee"] += closing_fee
            book["realized_gross"] += gross or 0.0
            book["close_ts"] = f["ts"]
            if purge:
                book["dust_sz"] += take
            else:
                book["closed_sz"] += take
                book["_close_value"] += close_px * take
            cost = seg["px"] * take * ct + opening_fee if ct is not None else None
            net = gross - opening_fee - closing_fee if known and gross is not None and fee_known else None
            closed.append({"round_id": book["round_id"], "open_cl_ord_id": book["open_cl_ord_id"],
                           "close_cl_ord_id": None if purge else f.get("cl_ord_id"),
                           "inst_id": f["inst_id"], "side": side, "sz": round(take, 12),
                           "td_mode": book["td_mode"], "margin_ccy": book["margin_ccy"],
                           "open_ts": seg["ts"], "close_ts": f["ts"], "open_px": seg["px"],
                           "close_px": close_px, "ct_val": ct,
                           "fee": opening_fee + closing_fee if fee_known else None,
                           "fee_ccy": "USDT" if fee_known else None,
                           "pnl": round(net, 6) if net is not None else None,
                           "pnl_pct": round(net / abs(cost), 6) if net is not None and cost else None,
                           "source": book["source"], "hold_s": max(0, (f["ts"] - seg["ts"]) // 1000),
                           "accounting_complete": known and gross is not None and fee_known,
                           "kind": "dust" if purge else "fill"})
            # 必须同步扣除已分摊费用；仅减少数量会让下一次平仓重复扣开仓费。
            seg["sz"] -= take
            seg["fee"] -= opening_fee
            remain -= take
            fee_left -= closing_fee
            if seg["sz"] <= _EPS:
                queues[seg["_queue_key"]].remove(seg)
        if remain > _EPS and not purge:
            unmatched_fee += fee_left
            issues.append({"kind": "unmatched_close", "inst_id": f["inst_id"],
                           "cl_ord_id": f.get("cl_ord_id"), "sz": remain, "ts": f["ts"]})
        return remain

    events = [(int(f["ts"]), 0, i, f) for i, f in enumerate(fills)]
    events += [(int(f["ts"]), 1, i, f) for i, f in enumerate(dust)]
    for _ts, kind, _idx, f in sorted(events, key=lambda x: x[:3]):
        qty = float(f.get("sz") or 0)
        if qty <= _EPS:
            continue
        if kind == 1:
            side = f.get("side") or "long"
            close_fill(f, side, qty, 0.0, purge=True)
            continue
        f = dict(f, px=float(f["px"]))
        # OKX fillFee: negative = debit, positive = rebate. Paper stores positive cost.
        raw_fee = float(f.get("fee") or 0)
        f["fee_known"] = venue == "paper" or raw_fee == 0 or str(f.get("fee_ccy") or "").upper() == "USDT"
        # base 币手续费还会改变可售数量，不能只用当前价格换汇后假装持仓完全对齐。
        fee = raw_fee * (-1 if venue == "okx" else 1) if f["fee_known"] else 0.0
        if not f["fee_known"]:
            issues.append({"kind": "unsupported_fee_currency", "cl_ord_id": f.get("cl_ord_id"),
                           "raw_fee": raw_fee, "fee_ccy": f.get("fee_ccy")})
        pos_side = f.get("pos_side") or "long"
        if pos_side == "net":
            # 单向 SWAP 用成交方向 + 已有反向仓配对；source 标签不能决定开平仓。
            opening_side = "long" if f["side"] == "buy" else "short"
            opposite = "short" if opening_side == "long" else "long"
            close_qty = min(qty, sum(s["sz"] for s in matching_segments(f, opposite)))
            if close_qty > _EPS:
                close_fill(f, opposite, close_qty, fee * close_qty / qty)
            rest = qty - close_qty
            if rest > _EPS:
                if f.get("reduce_only"):
                    unmatched_fee += fee * rest / qty
                    issues.append({"kind": "unmatched_close", "inst_id": f["inst_id"],
                                   "cl_ord_id": f.get("cl_ord_id"), "sz": rest, "ts": f["ts"]})
                else:
                    open_fill(f, opening_side, rest, fee * rest / qty)
        else:
            side = "short" if pos_side == "short" else "long"
            is_open = f["side"] == ("sell" if side == "short" else "buy")
            if is_open and not f.get("reduce_only"):
                open_fill(f, side, qty, fee)
            else:
                close_fill(f, side, qty, fee)

    rounds, open_rounds = [], []
    all_open = [s for q in queues.values() for s in q]
    for book in books.values():
        outstanding = [s for s in all_open if s["book"] is book]
        remaining = sum(s["sz"] for s in outstanding)
        remaining_fee = sum(s["fee"] for s in outstanding)
        row = {k: v for k, v in book.items() if not k.startswith("_")}
        fees_known = book["_opening_fee_known"] and book["_closing_fee_known"]
        row.update({"remaining_sz": round(remaining, 12),
                    "remaining_fee": remaining_fee if book["_opening_fee_known"] else None,
                    "remaining_open_fee": remaining_fee if book["_opening_fee_known"] else None,
                    "remaining_open_px": sum(s["sz"] * s["px"] for s in outstanding) / remaining if remaining else 0.0,
                    "open_px": book["_open_value"] / book["sz"],
                    "close_px": book["_close_value"] / book["closed_sz"] if book["closed_sz"] else None,
                    "fee": book["opening_fee"] + book["closing_fee"] if fees_known else None,
                    "fee_ccy": "USDT" if fees_known else None})
        if not book["_opening_fee_known"]:
            row["opening_fee"] = None
        if not book["_closing_fee_known"]:
            row["closing_fee"] = None
        if book["accounting_complete"]:
            row["realized_gross"] = round(book["realized_gross"], 10)
            row["pnl"] = round_trip_pnl(book["realized_gross"] - row["fee"])
            cost = book["_open_value"] * book["ct_val"] + book["opening_fee"]
            row["pnl_pct"] = row["pnl"] / abs(cost) if cost else 0.0
        else:
            row.update(realized_gross=None, pnl=None, pnl_pct=None)
            if fees_known:
                issues.append({"kind": "missing_or_mismatched_contract_value", "round_id": row["round_id"]})
        terminal = book["_state"] not in ("pending_submit", "live", "partially_filled")
        row["complete"] = remaining <= _EPS and terminal
        row["hold_s"] = max(0, ((book["close_ts"] or book["open_ts"]) - book["open_ts"]) // 1000)
        (rounds if row["complete"] else open_rounds).append(row)
    rounds.sort(key=lambda r: (r["close_ts"], r["open_ts"], r["round_id"]))
    open_rounds.sort(key=lambda r: (r["open_ts"], r["round_id"]))
    open_qty = sum(s["sz"] for s in all_open)
    n = max(0, int(limit))
    return {"closed": closed[-n:] if n else [], "total": len(closed),
            "rounds": rounds[-n:] if n else [], "rounds_total": len(rounds), "open_rounds": open_rounds,
            "open_qty": round(open_qty, 12),
            "open_avg_px": sum(s["sz"] * s["px"] for s in all_open) / open_qty if open_qty else 0.0,
            "accounting_complete": not issues, "issues": issues,
            "unallocated_fee": unmatched_fee}


def compute_round_trips(venue: str = "paper", inst_id: str | None = None, limit: int = 50) -> dict:
    """closed/total 仍是 FIFO 分段；rounds/rounds_total 为完整开仓订单→清仓统计。

    open_rounds.fee 包括完整开仓费及已付平仓费，可与 realized_gross、remaining_sz、
    remaining_open_px、ct_val 计算整笔预计净保本。缺失历史合约规格时 pnl=None，
    accounting_complete=False，调用方必须排除而不能当零盈亏。不修改原始成交记录。
    """
    return _build_round_trips(_load_fills(venue, inst_id), _load_dust(venue, inst_id), venue, limit)


def paper_round_trips_since(fill_id: int, audit_id: int) -> dict:
    """Rebuild every paper round after a flat-account checkpoint."""
    fills = _load_fills("paper", None, fill_id)
    dust = _load_dust("paper", None, audit_id)
    ledger = _build_round_trips(fills, dust, "paper", len(fills))
    return {**ledger, "fill_count": len(fills),
            "last_fill_id": max((f["fill_id"] for f in fills), default=fill_id)}
