"""本地模拟盘：OKX 行情 + 本地撮合，使用明确披露的固定交易成本假设。

- 现货+合约模型：USDT 现金 + 币持仓 + 杠杆持仓（多/空）。
- 费率：SPOT maker 0.08% / taker 0.10%（OKX VIP0 常规）。
- 精度：tickSz / lotSz / minSz 与 OKX instruments 一致（复用 data.round_px / normalize_sz）。
- 保护价（红线 R2）：市价单转 IOC 限价 ±0.2%，本地按最新价成交，超保护价不成交。
- 事前风控（红线 R4）：与实盘共用 risk.check_pretrade。
- 订单/成交复用 orders / trades 表（venue='paper'），前端订单页可直接展示。
- 杠杆持仓含多空双向：buy 开多 / sell 开空 / sell+reduce 平多 / buy+reduce 平空。
- 借币利息与永续资金费尚未计入；固定手续费并非账户实际费率，不能据此声称完整净收益。
"""
from __future__ import annotations

import asyncio
import logging
import random
import time

from app import config, db
from app.core import event_bus
from app.core.trading_product import resolve_trading_product
from app.paper.forward_validation import observe_flat_account
from app.risk.risk_engine import RiskBlocked

log = logging.getLogger("bitvault.paper")

OPEN_STATES = ("pending_submit", "live", "partially_filled")

# OKX VIP0 常规费率（现货）
FEE_MAKER = 0.0008
FEE_TAKER = 0.0010
SLIPPAGE = 0.0002

PAPER_KEY = "paper_account"


def _new_cl_ord_id() -> str:
    return f"PP{int(time.time() * 1000):x}{random.randint(0, 0xFFFF):04x}"


class PaperEngine:
    """模拟撮合引擎：实现与 OMS 相同的下单接口，由 manager 按 mode 路由。"""

    def __init__(self, data, risk):
        self.data = data
        self.risk = risk
        self._bar_q = event_bus.subscribe(["bar", "tick"])
        self._task: asyncio.Task | None = None
        risk.paper = self   # 供风控查询模拟权益（可选）

    # ---------- 模拟账户 ----------
    def account(self) -> dict:
        acct = db.get_setting(PAPER_KEY) or {}
        if "usdt" not in acct:
            acct = {"usdt": 10000.0, "coins": {}, "initial": 10000.0}
        if "lev_positions" not in acct:
            acct["lev_positions"] = []
        return acct

    def _save(self, acct: dict) -> None:
        db.set_setting(PAPER_KEY, acct)

    def _ct_val(self, inst_id: str, record: dict | None = None) -> float:
        """持仓/订单数量的币量乘数；旧合约记录只从有效规格恢复，不能假设一张=一币。"""
        ins = self.data.instrument(inst_id) or {}
        if ins.get("instType") != "SWAP" and not inst_id.endswith("-SWAP"):
            return 1.0
        ct_val = float((record or {}).get("ct_val") or ins.get("ctVal") or 0)
        if ct_val <= 0:
            raise RiskBlocked(f"{inst_id} 合约规格缺失 ctVal，无法安全结算")
        return ct_val

    def cost_model(self) -> dict:
        """公开实际使用的成本假设；未建模的费用使用 null，绝不伪装成零费率。"""
        return {
            "fee_maker": FEE_MAKER, "fee_taker": FEE_TAKER, "slippage": SLIPPAGE,
            "fee_basis": "fixed_model_not_exchange_account_rate",
            "borrow": {"mode": "not_modelled", "annual_rate": None, "included_in_pnl": False},
            "funding": {"mode": "not_modelled", "rate": None, "included_in_pnl": False},
            "accounting_complete": False,
            "limitations": [
                "手续费为固定假设，未同步账户费率；现货、杠杆现货和永续目前使用同一费率",
                "杠杆现货借币利息未计入，借币年利率未知；多头借计价币，空头借基础币",
                "永续资金费未计入；市价采用固定滑点，未模拟盘口深度与部分成交",
                "逐仓与全仓当前共用简化保证金及强平模型，未模拟借币额度与账户抵押物规则",
            ],
        }

    def reset(self, initial: float = 10000.0) -> dict:
        acct = {"usdt": initial, "coins": {}, "initial": initial, "lev_positions": []}
        self._save(acct)
        # 清空模拟盘全部记录：订单/成交（交易闭环随之清零）、autopilot 决策与通知
        db.execute("DELETE FROM trades WHERE cl_ord_id IN (SELECT cl_ord_id FROM orders WHERE venue='paper')")
        db.execute("DELETE FROM orders WHERE venue='paper'")
        db.execute("DELETE FROM signals WHERE instance_id=0")
        db.execute("DELETE FROM notifications WHERE title LIKE '自动驾驶%'")
        db.add_audit("user", "paper_reset", {"initial": initial, "purge_records": True})
        return self.summary()

    def purge_dust(self, inst_id: str | None = None) -> list[dict]:
        """清理"低于最小下单量、无法通过任何下单成交"的残仓（模拟盘专用）。

        P0-7：绝不调用 place_intent —— 低于 minSz 的残值用真实下单是永远平不掉的
        （会被 normalize_sz 以"数量低于最小下单量"拒绝），只能由模拟盘自身改账清理。

        判定为 dust 的情形：
          - 现货：余额小于该标的 minSz（含规格化后为 0）
          - 合约：折算张数不足 1 张（int(sz/ctVal) < 1）
        合约残仓同时把冻结保证金退回模拟账户（残值≈0），并写 audit_logs 供追溯。
        返回被清理明细（空列表=无 dust）。
        """
        acct = self.account()
        removed: list[dict] = []
        coins = acct.get("coins") or {}
        for coin in list(coins.keys()):
            iid = f"{coin}-USDT"
            if inst_id and iid != inst_id:
                continue
            sz = float(coins.get(coin) or 0)
            _step, min_sz, _unit = self.data.spec_step(iid)
            if sz <= 0 or (min_sz > 0 and sz < min_sz - 1e-12):
                coins.pop(coin, None)
                removed.append({"inst_id": iid, "kind": "spot", "sz": sz,
                                "side": "long", "ct_val": 1.0, "sz_unit": "base",
                                "reason": f"低于最小下单量 {min_sz:g}，无法卖出"})
        lev = acct.get("lev_positions") or []
        keep: list[dict] = []
        for lp in lev:
            iid = lp.get("inst_id", "")
            if inst_id and iid != inst_id:
                keep.append(lp)
                continue
            sz = float(lp.get("sz") or 0)
            ins = self.data.instrument(iid) or {}
            if sz <= 0:
                untradable, why = True, "持仓量为 0 的空壳"
            elif ins.get("instType") == "SWAP":
                # 折算张数 < 1 张 → 无法平仓（复用统一规格化口径，含浮点容差）
                ct = float(ins.get("ctVal") or 0)
                _out, err = self.data.normalize_sz(iid, sz * ct) if ct > 0 else (0.0, "规格缺失")
                untradable, why = bool(err), "折算不足 1 张，无法平仓"
            else:
                _step, min_sz, _unit = self.data.spec_step(iid)
                untradable = min_sz > 0 and sz < min_sz - 1e-12
                why = f"低于最小下单量 {min_sz:g}，无法平仓"
            if untradable:
                margin = float(lp.get("margin") or 0)
                acct["usdt"] = float(acct.get("usdt") or 0) + margin   # 退回冻结保证金
                removed.append({"inst_id": iid, "kind": "lev", "side": lp.get("side"), "sz": sz,
                                "open_cl_ord_id": lp.get("cl_ord_id"),
                                "entry_px": lp.get("entry_px"),
                                "ct_val": self._ct_val(iid, lp),
                                "sz_unit": "contracts" if ins.get("instType") == "SWAP" else "base",
                                "gross_pnl": 0.0,
                                "margin_returned": round(margin, 8), "reason": why})
            else:
                keep.append(lp)
        if removed:
            acct["coins"] = coins
            acct["lev_positions"] = keep
            self._save(acct)
            db.add_audit("system", "paper_purge_dust", {"removed": removed}, "ok")
            observe_flat_account(acct)
            log.warning("模拟盘清理 dust 残仓：%s", removed)
        return removed

    def summary(self) -> dict:
        acct = self.account()
        pos_rows = []
        equity = float(acct["usdt"])
        # 现货持仓
        for coin, sz in acct["coins"].items():
            if sz <= 0:
                continue
            inst_id = f"{coin}-USDT"
            last = self.data.last_price(inst_id)
            equity += sz * last
            pos_rows.append({"inst_id": inst_id, "sz": round(sz, 8), "last": last,
                             "notional": round(sz * last, 2), "leverage": 1,
                             "td_mode": "cash", "side": "long", "ccy": None,
                             "product_kind": "cash", "borrow": None})
        # 杠杆持仓
        for lp in acct.get("lev_positions", []):
            inst_id = lp["inst_id"]
            last = self.data.last_price(inst_id)
            sz = float(lp["sz"])
            entry = float(lp["entry_px"])
            lev = int(lp["leverage"])
            margin = float(lp["margin"])
            base_sz = sz * self._ct_val(inst_id, lp)
            lp_side = lp.get("side", "long")
            ins = self.data.instrument(inst_id) or {}
            product_kind = "swap" if ins.get("instType") == "SWAP" or inst_id.endswith("-SWAP") else "margin"
            borrow = None
            if product_kind == "margin":
                borrow = {
                    "ccy": (ins.get("baseCcy") or inst_id.split("-")[0]) if lp_side == "short"
                    else (ins.get("quoteCcy") or "USDT"),
                    "principal": base_sz if lp_side == "short" else max(0., entry * base_sz - margin),
                    "principal_basis": "modelled_remaining_position_debt",
                    "annual_rate": None, "interest": None, "included_in_pnl": False,
                }
            upl = (last - entry) * base_sz if lp_side == "long" else (entry - last) * base_sz
            equity += margin + upl
            pos_rows.append({
                "inst_id": inst_id, "sz": round(sz, 8), "last": last,
                "notional": round(base_sz * last, 2),
                "leverage": lev, "entry_px": entry, "side": lp_side,
                "td_mode": lp.get("td_mode") or "isolated",
                "ccy": lp.get("ccy") or lp.get("margin_ccy"),
                "margin": round(margin, 2),
                "liq_px": round(float(lp["liq_px"]), 2),
                "upl": round(upl, 4),
                "product_kind": product_kind, "borrow": borrow,
            })
        return {
            "equity": round(equity, 2), "usdt": round(float(acct["usdt"]), 2),
            "initial": float(acct["initial"]), "positions": pos_rows,
            "pnl": round(equity - float(acct["initial"]), 2),
            "pnl_basis": "after_trade_fees_before_borrow_interest_and_funding",
            "cost_model": self.cost_model(),
        }

    # ---------- 事件驱动撮合 ----------
    async def start(self) -> None:
        # 引擎重启后挂单簿为空：清理上次进程遗留的 paper 孤儿单（永远无法成交）
        n = db.execute(
            f"UPDATE orders SET state='canceled', updated_at=? WHERE venue='paper'"
            f" AND state IN ({','.join('?' * len(OPEN_STATES))})",
            (int(time.time() * 1000), *OPEN_STATES),
        )
        if n:
            log.info("清理上次进程遗留的 paper 挂单 %d 张", n)
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()

    async def _loop(self) -> None:
        while True:
            try:
                topic, data, _ = await self._bar_q.get()
                if topic == "bar":
                    self._match_bar(data)
                elif topic == "tick":
                    self._match_tick(data)
            except asyncio.CancelledError:
                return
            except Exception as e:
                log.warning("撮合循环异常: %s", e)

    def _open_orders(self, inst_id: str) -> list[dict]:
        return db.query(
            f"SELECT * FROM orders WHERE venue='paper' AND inst_id=? AND state IN ({','.join('?' * len(OPEN_STATES))})"
            " ORDER BY id ASC",
            (inst_id, *OPEN_STATES),
        )

    def _match_bar(self, bar: dict) -> None:
        """K 线撮合：high/low 穿越限价即成交（与 OKX 限价撮合语义一致）。"""
        self._check_liquidation(bar["inst_id"], bar.get("l", 0), bar.get("h", 0))
        for row in self._open_orders(bar["inst_id"]):
            px = float(row["px"] or 0)
            if px <= 0:
                continue
            hit = (row["side"] == "buy" and bar["l"] <= px) or (row["side"] == "sell" and bar["h"] >= px)
            if hit:
                self._fill(row, px, "limit")

    def _match_tick(self, tick: dict) -> None:
        """tick 兜底撮合：最新价穿越限价（bar 粒度不够实时时的补充）。"""
        last = float(tick.get("last") or 0)
        if last <= 0:
            return
        self._check_liquidation(tick["instId"], last, last)
        for row in self._open_orders(tick["instId"]):
            px = float(row["px"] or 0)
            if px <= 0:
                continue
            hit = (row["side"] == "buy" and last <= px) or (row["side"] == "sell" and last >= px)
            if hit:
                self._fill(row, px, "limit")

    # ---------- 爆仓检查 ----------
    def _check_liquidation(self, inst_id: str, low_px: float, high_px: float) -> None:
        """杠杆持仓爆仓检查：多头价格跌破强平价 / 空头价格涨破强平价。"""
        if low_px <= 0:
            return
        acct = self.account()
        lev_positions = acct.get("lev_positions", [])
        changed = False
        for lp in lev_positions[:]:
            if lp["inst_id"] != inst_id:
                continue
            liq_px = float(lp["liq_px"])
            side = lp.get("side", "long")
            # 多头：价格跌到强平价；空头：价格涨到强平价
            hit = (low_px <= liq_px) if side == "long" else (high_px >= liq_px)
            if not hit:
                continue
            sz = float(lp["sz"])
            entry = float(lp["entry_px"])
            margin = float(lp["margin"])
            lev = int(lp["leverage"])
            close_px = liq_px
            close_side = "sell" if side == "long" else "buy"
            now = int(time.time() * 1000)
            clid = _new_cl_ord_id()   # F5 修复：爆仓 order 与 trade 使用同一 cl_ord_id，避免 roundtrips 丢行
            db.execute(
                "INSERT INTO orders (cl_ord_id, inst_id, td_mode, side, pos_side, ord_type, px, sz,"
                " filled_sz, avg_px, state, source, venue, leverage, reduce_only, ct_val, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (clid, inst_id, "isolated", close_side, side, "liquidation",
                 close_px, sz, sz, close_px, "filled", "autopilot:liquidation", "paper", lev, 1,
                 self._ct_val(inst_id, lp), now, now),
            )
            db.execute(
                "INSERT INTO trades (ord_id, cl_ord_id, inst_id, side, px, sz, fee, instance_id, ts)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                ("", clid, inst_id, close_side, close_px, sz, 0, None, now),
            )
            db.add_audit("system", "paper_liquidation",
                         {"inst_id": inst_id, "sz": sz, "entry": entry,
                          "liq_px": liq_px, "margin": margin, "leverage": lev, "side": side}, "ok")
            lev_positions.remove(lp)
            changed = True
            log.warning("模拟盘爆仓 %s %s sz=%.8f entry=%.2f liq=%.2f margin=%.2f lev=%d",
                        inst_id, side, sz, entry, liq_px, margin, lev)
            event_bus.publish("paper_liquidation", {
                "inst_id": inst_id, "sz": sz, "entry_px": entry,
                "liq_px": liq_px, "margin": margin, "leverage": lev, "side": side,
            })
        if changed:
            acct["lev_positions"] = lev_positions
            self._save(acct)
            observe_flat_account(acct)

    # ---------- 下单（唯一管道，接口对齐 OMS.place_intent） ----------
    async def place_intent(self, intent: dict) -> dict:
        from app.core.trade_intent import validate_intent
        validate_intent(intent)   # 统一 TradeIntent 契约（P2-4）
        inst_id = intent["inst_id"]
        side = intent["side"]
        ord_type = intent.get("ord_type", "market")
        reduce_only = bool(intent.get("reduce_only", False))
        source = intent.get("source", "manual")
        instance_id = intent.get("instance_id")
        leverage = intent.get("leverage", 1) or 1

        ins = self.data.instrument(inst_id)
        if not ins:
            raise RiskBlocked(f"未知标的 {inst_id}")
        acct = self.account()
        close_pos = self._find_lev_position(
            acct, inst_id, "short" if side == "buy" else "long") if reduce_only and intent.get("td_mode") != "cash" else None
        if close_pos:
            leverage = int(close_pos.get("leverage") or 1)
        try:
            product = resolve_trading_product(
                ins, leverage, (close_pos.get("td_mode") or "isolated") if close_pos else intent.get("td_mode"),
                reduce_only=reduce_only)
        except ValueError as e:
            raise RiskBlocked(str(e)) from None
        leverage = product["leverage"]
        margin_mode = product["kind"] != "cash"
        if reduce_only and not margin_mode and side == "buy":
            raise RiskBlocked("现金现货买入会增加持仓，不能作为减仓单提交")
        ct_val = self._ct_val(inst_id, close_pos)

        last_px = self.data.last_price(inst_id)
        if last_px <= 0:
            raise RiskBlocked("无最新行情，暂不能撮合")

        # 红线 R2：市价单 → IOC + ±0.2% 保护价（与实盘 OMS 一致）
        if ord_type == "market":
            direction = 1 + config.PROTECTIVE_PX_PCT if side == "buy" else 1 - config.PROTECTIVE_PX_PCT
            px = self.data.round_px(inst_id, last_px * direction)
            send_ord_type = "ioc"
            maker = False
        else:
            px = self.data.round_px(inst_id, float(intent["px"]))
            if px <= 0:
                raise RiskBlocked("限价单价格非法")
            send_ord_type = "post_only" if ord_type == "post_only" else "limit"
            maker = True

        sz_base, err = self.data.normalize_sz(inst_id, float(intent["sz_base"]))
        if err:
            raise RiskBlocked(err)
        if sz_base <= 0:
            raise RiskBlocked("下单数量为 0")

        try:
            notional = self.data.calculate_notional(inst_id, sz_base, px)   # P0-6 统一口径（SWAP×ctVal）
        except ValueError as e:
            raise RiskBlocked(str(e))
        # 红线 R4：事前风控（白名单/单笔限额/熔断），与实盘同一套规则；
        # 频率限制仅对 okx 通道生效（本地撮合无交易所配额）
        self.risk.check_pretrade(
            inst_id=inst_id, side=side, sz=sz_base, px=px, notional=notional,
            reduce_only=reduce_only, source=source, instance_id=instance_id,
            venue="paper", leverage=leverage,
        )

        # 余额检查（本地账户）
        acct = self.account()
        coin = inst_id.replace("-USDT", "")
        fee_rate = FEE_MAKER if maker else FEE_TAKER
        if margin_mode:
            # 杠杆模式：开仓扣保证金，平仓返还保证金+盈亏
            margin = notional / leverage
            fee = notional * fee_rate
            acct = self.account()
            pos_long = self._find_lev_position(acct, inst_id, "long")
            pos_short = self._find_lev_position(acct, inst_id, "short")
            if side == "buy" and not reduce_only:
                # 开多
                cost = margin + fee
                if cost > float(acct["usdt"]) + 1e-9:
                    raise RiskBlocked(f"模拟账户 USDT 不足（保证金）：需 {cost:.2f}，可用 {acct['usdt']:.2f}")
            elif side == "sell" and not reduce_only:
                # 开空
                cost = margin + fee
                if cost > float(acct["usdt"]) + 1e-9:
                    raise RiskBlocked(f"模拟账户 USDT 不足（保证金）：需 {cost:.2f}，可用 {acct['usdt']:.2f}")
            elif side == "sell" and reduce_only:
                # 平多：需要匹配的多头持仓
                if not pos_long or float(pos_long["sz"]) < sz_base - 1e-12:
                    raise RiskBlocked(f"模拟账户多头持仓不足：需 {sz_base}，可用 {pos_long['sz'] if pos_long else 0}")
            elif side == "buy" and reduce_only:
                # 平空：需要匹配的空头持仓
                if not pos_short or float(pos_short["sz"]) < sz_base - 1e-12:
                    raise RiskBlocked(f"模拟账户空头持仓不足：需 {sz_base}，可用 {pos_short['sz'] if pos_short else 0}")
        else:
            # 现货模式（原逻辑不变）
            if side == "buy":
                cost = notional * (1 + fee_rate)
                if cost > float(acct["usdt"]) + 1e-9:
                    raise RiskBlocked(f"模拟账户 USDT 不足：需 {cost:.2f}，可用 {acct['usdt']:.2f}")
            else:
                have = float(acct["coins"].get(coin, 0.0))
                if sz_base > have + 1e-9:
                    raise RiskBlocked(f"模拟账户 {coin} 持仓不足：需 {sz_base}，可用 {have}")

        td_mode = product["td_mode"]
        # pos_side：合约模式区分多空方向，供 roundtrips 正确配对
        if margin_mode:
            if not reduce_only:
                pos_side = "long" if side == "buy" else "short"
            else:
                pos_side = "short" if side == "buy" else "long"
        else:
            pos_side = "long"
        now = int(time.time() * 1000)
        order_id = db.execute(
            "INSERT INTO orders (cl_ord_id, instance_id, inst_id, td_mode, side, pos_side, ord_type,"
            " px, sz, state, source, venue, leverage, reduce_only, ct_val, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (_new_cl_ord_id(), instance_id, inst_id, td_mode, side, pos_side, send_ord_type,
             px, sz_base, "live", source, "paper", leverage, 1 if reduce_only else 0, ct_val, now, now),
        )
        db.add_audit(source, "paper_place", {"instId": inst_id, "side": side,
                                             "ordType": send_ord_type, "px": px, "sz": sz_base,
                                             "leverage": leverage}, "ok")
        row = db.query_one("SELECT * FROM orders WHERE id=?", (order_id,))

        if send_ord_type == "ioc":
            # 市价：按最新价 ± 滑点成交（保守模拟吃单冲击）；超出保护价则压到保护价
            fill_px = last_px * (1 + SLIPPAGE) if side == "buy" else last_px * (1 - SLIPPAGE)
            if side == "buy" and fill_px > px:
                fill_px = px
            if side == "sell" and fill_px < px:
                fill_px = px
            self._fill(row, fill_px, "market")
        else:
            # 限价：进入本地挂单簿，等 bar/tick 撮合
            event_bus.publish("order", dict(row))
            if instance_id:
                event_bus.publish("instance_order", dict(row))
        return db.query_one("SELECT * FROM orders WHERE id=?", (order_id,))

    def _find_lev_position(self, acct: dict, inst_id: str, side: str = "long") -> dict | None:
        """查找匹配 inst_id 和 side 的杠杆持仓（FIFO）。"""
        for lp in acct.get("lev_positions", []):
            if lp["inst_id"] == inst_id and lp.get("side", "long") == side:
                return lp
        return None

    # ---------- 成交结算 ----------
    def _fill(self, row: dict, px: float, kind: str) -> None:
        inst_id = row["inst_id"]
        coin = inst_id.replace("-USDT", "")
        sz = float(row["sz"])
        maker = row["ord_type"] in ("limit", "post_only")
        fee_rate = FEE_MAKER if maker else FEE_TAKER
        try:
            ctval = self._ct_val(inst_id, row)
            notional = round(sz * px * ctval, 8)
        except (ValueError, RiskBlocked) as e:
            log.error("纸面成交取消（规格缺失）：%s", e)
            return
        fee = notional * fee_rate
        leverage = int(row.get("leverage", 1) or 1)

        acct = self.account()
        usdt = float(acct["usdt"])
        coins = acct["coins"]

        is_swap = (self.data.instrument(inst_id) or {}).get("instType") == "SWAP"
        margin_mode = is_swap or row.get("td_mode") in ("isolated", "cross")
        # 限价单提交后资金/持仓可能已被另一笔单消耗；成交时再次检查，
        # 防止重复减仓生成负现货余额或超额返还保证金。模拟暂不部分撮合。
        reason = ""
        if margin_mode:
            if row.get("reduce_only"):
                lp = self._find_lev_position(acct, inst_id, "long" if row["side"] == "sell" else "short")
                if not lp or sz > float(lp["sz"]) + 1e-12:
                    reason = "成交时可减持仓不足"
            elif notional / leverage + fee > usdt + 1e-9:
                reason = "成交时可用保证金不足"
        elif row["side"] == "sell":
            if sz > float(coins.get(coin, 0)) + 1e-12:
                reason = "成交时现金现货持仓不足"
        elif row.get("reduce_only"):
            reason = "现金现货买入不能作为减仓单"
        elif notional + fee > usdt + 1e-9:
            reason = "成交时可用现金不足"
        if reason:
            db.execute("UPDATE orders SET state='canceled', error_msg=?, updated_at=? WHERE id=?",
                       (reason, int(time.time() * 1000), row["id"]))
            updated = db.query_one("SELECT * FROM orders WHERE id=?", (row["id"],))
            event_bus.publish("order", updated)
            if updated["instance_id"]:
                event_bus.publish("instance_order", updated)
            return
        if margin_mode:
            # ---- 杠杆模式（多空双向）----
            lev_positions = acct.get("lev_positions", [])
            reduce_only = bool(row.get("reduce_only", False))
            if row["side"] == "buy" and not reduce_only:
                # 开多：扣保证金+手续费
                margin = notional / leverage
                usdt -= margin + fee
                liq_px = px * (1 - 1.0 / leverage + 0.005)
                lev_positions.append({
                    "inst_id": inst_id, "coin": coin, "sz": sz, "side": "long",
                    "entry_px": px, "leverage": leverage,
                    "ct_val": ctval,
                    "td_mode": row.get("td_mode") or "isolated",
                    "margin": round(margin, 8), "liq_px": round(liq_px, 2),
                    "open_ts": int(time.time() * 1000),
                    "cl_ord_id": row["cl_ord_id"],
                })
            elif row["side"] == "sell" and not reduce_only:
                # 开空：扣保证金+手续费
                margin = notional / leverage
                usdt -= margin + fee
                liq_px = px * (1 + 1.0 / leverage - 0.005)
                lev_positions.append({
                    "inst_id": inst_id, "coin": coin, "sz": sz, "side": "short",
                    "entry_px": px, "leverage": leverage,
                    "ct_val": ctval,
                    "td_mode": row.get("td_mode") or "isolated",
                    "margin": round(margin, 8), "liq_px": round(liq_px, 2),
                    "open_ts": int(time.time() * 1000),
                    "cl_ord_id": row["cl_ord_id"],
                })
            elif row["side"] == "sell" and reduce_only:
                # 平多：返还保证金+盈亏-手续费
                lp = self._find_lev_position(acct, inst_id, "long")
                if not lp:
                    log.error("平多但找不到多头持仓 inst_id=%s", inst_id)
                    return
                entry = float(lp["entry_px"])
                lp_margin = float(lp["margin"])
                lp_sz = float(lp["sz"])
                pnl = (px - entry) * sz * ctval
                margin_portion = lp_margin * (sz / lp_sz) if lp_sz > 0 else 0
                usdt += margin_portion + pnl - fee
                new_sz = lp_sz - sz
                if new_sz <= 1e-12:
                    lev_positions.remove(lp)
                else:
                    lp["sz"] = new_sz
                    lp["margin"] = round(lp_margin - margin_portion, 8)
            elif row["side"] == "buy" and reduce_only:
                # 平空：返还保证金+盈亏-手续费（空头盈利=entry-px）
                lp = self._find_lev_position(acct, inst_id, "short")
                if not lp:
                    log.error("平空但找不到空头持仓 inst_id=%s", inst_id)
                    return
                entry = float(lp["entry_px"])
                lp_margin = float(lp["margin"])
                lp_sz = float(lp["sz"])
                pnl = (entry - px) * sz * ctval  # 空头：跌了赚
                margin_portion = lp_margin * (sz / lp_sz) if lp_sz > 0 else 0
                usdt += margin_portion + pnl - fee
                new_sz = lp_sz - sz
                if new_sz <= 1e-12:
                    lev_positions.remove(lp)
                else:
                    lp["sz"] = new_sz
                    lp["margin"] = round(lp_margin - margin_portion, 8)
            acct.update({"usdt": usdt, "lev_positions": lev_positions})
        else:
            # ---- 现货模式（原逻辑不变）----
            if row["side"] == "buy":
                usdt -= notional + fee
                coins[coin] = float(coins.get(coin, 0.0)) + sz
            else:
                usdt += notional - fee
                coins[coin] = float(coins.get(coin, 0.0)) - sz
                if abs(coins[coin]) < 1e-9:
                    coins[coin] = 0.0
            acct.update({"usdt": usdt, "coins": coins})
        self._save(acct)

        now = int(time.time() * 1000)
        db.execute(
            "UPDATE orders SET state='filled', filled_sz=?, avg_px=?, fee=?, updated_at=? WHERE id=?",
            (sz, px, fee, now, row["id"]),
        )
        db.execute(
            "INSERT INTO trades (ord_id, cl_ord_id, inst_id, side, px, sz, fee, instance_id, ts)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (f"PP-{row['id']}", row["cl_ord_id"], inst_id, row["side"], px, sz, fee,
             row["instance_id"], now),
        )
        observe_flat_account(acct)
        updated = db.query_one("SELECT * FROM orders WHERE id=?", (row["id"],))
        event_bus.publish("order", updated)
        if updated["instance_id"]:
            event_bus.publish("instance_order", updated)

    # ---------- 撤单（接口对齐 OMS） ----------
    async def cancel_order(self, cl_ord_id: str) -> dict:
        row = db.query_one("SELECT * FROM orders WHERE cl_ord_id=? AND venue='paper'", (cl_ord_id,))
        if not row:
            raise RiskBlocked("订单不存在")
        if row["state"] not in OPEN_STATES:
            return {"ok": True, "state": row["state"]}
        db.execute("UPDATE orders SET state='canceled', updated_at=? WHERE id=?",
                   (int(time.time() * 1000), row["id"]))
        updated = db.query_one("SELECT * FROM orders WHERE id=?", (row["id"],))
        event_bus.publish("order", updated)
        db.add_audit("user" if row["source"] == "manual" else row["source"], "paper_cancel",
                     {"clOrdId": cl_ord_id}, "ok")
        return {"ok": True, "state": "canceled"}

    async def cancel_instance_orders(self, instance_id: int) -> int:
        rows = db.query(
            f"SELECT * FROM orders WHERE venue='paper' AND instance_id=? AND state IN ({','.join('?' * len(OPEN_STATES))})",
            (instance_id, *OPEN_STATES),
        )
        n = 0
        for r in rows:
            try:
                await self.cancel_order(r["cl_ord_id"])
                n += 1
            except Exception as e:
                log.warning("撤模拟单失败 %s: %s", r["cl_ord_id"], e)
        return n

    async def cancel_all_orders(self) -> int:
        """仅撤模拟盘挂单，供该 venue 的风控熔断调用。"""
        rows = db.query(
            f"SELECT cl_ord_id FROM orders WHERE venue='paper'"
            f" AND state IN ({','.join('?' * len(OPEN_STATES))})", OPEN_STATES)
        canceled = 0
        errors = []
        for row in rows:
            try:
                await self.cancel_order(row["cl_ord_id"])
                canceled += 1
            except Exception as e:
                errors.append(f"{row['cl_ord_id']}: {e}")
        if errors:
            raise RiskBlocked("模拟盘撤单未完成：" + "; ".join(errors))
        return canceled

    async def close_all_positions(self) -> int:
        """仅平模拟账户：合约数量转币量，并允许旧版现货杠杆仓减仓。"""
        closed = 0
        errors = []
        failed_insts = set()
        try:
            self.purge_dust()
        except Exception as e:
            errors.append(f"残仓清理: {e}")
        for lp in list(self.account().get("lev_positions") or []):
            inst_id = lp["inst_id"]
            try:
                row = await self.place_intent({
                    "inst_id": inst_id,
                    "side": "buy" if lp.get("side", "long") == "short" else "sell",
                    "ord_type": "market", "sz_base": float(lp["sz"]) * self._ct_val(inst_id, lp),
                    "reduce_only": True, "leverage": int(lp.get("leverage") or 1),
                    "source": "risk_flatten",
                })
                if row.get("state") != "filled":
                    raise RiskBlocked("平仓单未完全成交")
                closed += 1
            except Exception as e:
                failed_insts.add(inst_id)
                errors.append(f"{inst_id} {lp.get('side', 'long')}: {e}")
        for coin, sz in self.account().get("coins", {}).items():
            if float(sz) <= 0:
                continue
            inst_id = f"{coin}-USDT"
            # 同标的旧杠杆仓失败时，避免 cash 平仓意图误减该旧仓。
            if inst_id in failed_insts:
                continue
            try:
                row = await self.place_intent({
                    "inst_id": inst_id, "side": "sell", "ord_type": "market",
                    "sz_base": float(sz), "reduce_only": True, "leverage": 1,
                    "source": "risk_flatten",
                })
                if row.get("state") != "filled":
                    raise RiskBlocked("平仓单未完全成交")
                closed += 1
            except Exception as e:
                errors.append(f"{inst_id} cash: {e}")
        if errors:
            raise RiskBlocked("模拟盘平仓未完成：" + "; ".join(errors))
        return closed
