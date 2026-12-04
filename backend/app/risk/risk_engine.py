"""风控引擎：事前拦截 / 事中熔断（含交易所侧状态持久化，重启不可绕过）/ 事后审计。

红线 R4：所有订单（策略+手动）必须经过 check_pretrade。
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import time
import uuid

from app.core import event_bus
from app import db, config

log = logging.getLogger("bitvault.risk")


class RiskBlocked(Exception):
    pass


class RiskEngine:
    def __init__(self):
        self.rules: dict[str, dict] = {}
        self.state: dict = db.get_setting("risk_state", {}) or {}
        # 修复（venue 分账基线）：清掉整改期两路权益混用产生的脏基线（peak=10000/derived 100%），
        # 保留 halted 状态（用户人工确认后再恢复）；基线将在第一次真实权益事件时重建。
        if "peak_equity" in self.state or "day_start_equity" in self.state:
            log.warning("检测到旧版基线（paper/okx 混用），已重置：%s", self.state)
            self.state.pop("peak_equity", None)
            self.state.pop("day_start_equity", None)
            db.set_setting("risk_state", self.state)
        self._migrate_legacy_state()
        self._order_ts: list[float] = []
        self.oms = None        # 注入
        self.manager = None    # 注入
        self.account = None    # 注入：实盘账户（OKX）
        self.paper = None      # 注入：PaperEngine（模拟盘账户摘要，venue=paper 的占比校验用）
        self.env = "none"      # 未连接 Key 前为 none；连接 demo/live Key 后由 Services 更新
        self._breaker_locks = {v: asyncio.Lock() for v in ("paper", "okx")}
        self._breaker_pending: set[str] = set()
        # 生效的杠杆上限：以风控中心 risk_rules.leverage_cap 为准（可在页面编辑），
        # 代码常量 config.LEVERAGE_CAP 只作兜底。更新规则后 load_rules() 热生效。
        self.lever_cap: int = config.LEVERAGE_CAP
        self.load_rules()

    def load_rules(self) -> None:
        self.rules = {r["type"]: {"params": json.loads(r["params_json"]), "enabled": bool(r["enabled"])}
                      for r in db.query("SELECT * FROM risk_rules")}
        try:
            cap = int(self.rules.get("leverage_cap", {}).get("params", {}).get("lever", config.LEVERAGE_CAP) or config.LEVERAGE_CAP)
            self.lever_cap = max(1, min(config.LEVERAGE_CAP, cap))
        except Exception:
            self.lever_cap = config.LEVERAGE_CAP

    def update_rule(self, rule_type: str, params: dict, enabled: bool = True) -> None:
        db.execute(
            "UPDATE risk_rules SET params_json=?, enabled=? WHERE type=?",
            (json.dumps(params), int(enabled), rule_type),
        )
        self.load_rules()
        db.add_audit("user", "risk_rule_update", {"type": rule_type, "params": params}, "ok")
        event_bus.publish("risk", {"event": "rule_updated", "type": rule_type})

    def _rule(self, rule_type: str):
        return self.rules.get(rule_type)

    @staticmethod
    def _venue(venue: str) -> str:
        if venue not in ("paper", "okx"):
            raise ValueError(f"未知交易 venue: {venue}")
        return venue

    def _migrate_legacy_state(self) -> None:
        """旧全局暂停来源不明，保守迁移到两边；恢复一边不能放开另一边。"""
        if not any(k in self.state for k in ("halted", "halt_reason", "reduce_hint")):
            return
        for venue in ("paper", "okx"):
            if self.state.get("halted"):
                self.state[f"{venue}_halted"] = True
                self.state[f"{venue}_halt_reason"] = self.state.get("halt_reason") or "旧版全局风控熔断"
            if self.state.get("reduce_hint"):
                self.state[f"{venue}_reduce_hint"] = True
        for key in ("halted", "halt_reason", "reduce_hint"):
            self.state.pop(key, None)
        db.set_setting("risk_state", self.state)

    def is_halted(self, venue: str = "okx") -> bool:
        v = self._venue(venue)
        return bool(self.state.get("halted") or self.state.get(f"{v}_halted"))

    def halt_reason(self, venue: str = "okx") -> str:
        v = self._venue(venue)
        if self.state.get("halted"):
            return self.state.get("halt_reason") or "旧版全局风控熔断"
        return self.state.get(f"{v}_halt_reason", "")

    def reduce_hint(self, venue: str = "okx") -> bool:
        v = self._venue(venue)
        return bool(self.state.get("reduce_hint") or self.state.get(f"{v}_reduce_hint"))

    def _venue_account(self, venue: str) -> tuple[float, list[dict]]:
        """按 venue 取（权益, 持仓）：paper→模拟盘账户，其余→实盘账户。

        两路账户绝不混用：模拟盘订单若拿实盘权益做占比校验，空实盘账户（0.003U）
        会把任何模拟盘订单判成"占比超限"而全部拦死；反之亦然。
        """
        if venue == "paper":
            if not self.paper:
                return 0.0, []
            s = self.paper.summary()
            return float(s.get("equity") or 0), list(s.get("positions") or [])
        if not self.account:
            return 0.0, []
        return float(self.account.equity() or 0), list(self.account.positions or [])

    # ================= 事前拦截 =================
    def check_pretrade(
        self, inst_id: str, side: str, sz: float, px: float | None,
        notional: float, reduce_only: bool, source: str, instance_id: int | None = None,
        venue: str = "okx", leverage: int = 1,
    ) -> None:
        """抛出 RiskBlocked 表示拦截。venue=paper 时跳过下单频率限制（本地撮合无交易所配额）。"""
        venue = self._venue(venue)
        if not config.InstrumentRegistry.contains(inst_id):
            db.add_risk_event("whitelist", "error", "blocked", {"inst_id": inst_id})
            raise RiskBlocked(f"标的 {inst_id} 不在支持集内")

        # 仅阻止该 venue 的新仓；减仓在熔断期间仍允许。
        if self.is_halted(venue) and not reduce_only:
            raise RiskBlocked(f"风控熔断中，禁止开仓（{venue}）：{self.halt_reason(venue)}")

        # 杠杆上限强制执行（以风控中心可配风险规则为准）
        if leverage > self.lever_cap and not reduce_only:
            db.add_risk_event("leverage_cap", "error", "blocked",
                              {"leverage": leverage, "cap": self.lever_cap})
            raise RiskBlocked(f"杠杆 {leverage}x 超过上限 {self.lever_cap}x")

        r = self._rule("order_rate_limit")
        if r and r["enabled"] and venue == "okx" and not reduce_only:
            # P1-8：减仓不受下单频率限制（紧急/连续平仓不应被限频拦住）
            now = time.monotonic()
            self._order_ts = [t for t in self._order_ts if now - t < 1.0]
            if len(self._order_ts) >= r["params"]["per_sec"]:
                db.add_risk_event("order_rate_limit", "warning", "blocked", {"per_sec": r["params"]["per_sec"]})
                raise RiskBlocked("下单频率超限")
            self._order_ts.append(now)

        r = self._rule("max_order_notional")
        if r and r["enabled"] and not reduce_only and notional > float(r["params"]["max_usdt"]):
            # P1-8：减仓不按"开仓单笔限额"拦（仓位本已存在，平仓不应因额度被拒）
            db.add_risk_event("max_order_notional", "warning", "blocked",
                              {"notional": round(notional, 2), "limit": r["params"]["max_usdt"]})
            raise RiskBlocked(f"单笔金额 {notional:.2f} USDT 超过上限 {r['params']['max_usdt']}")

        r = self._rule("max_position_pct")
        if r and r["enabled"] and not reduce_only:
            # 按订单所属 venue 取账户：模拟盘单只看模拟盘权益，实盘单只看实盘权益
            equity, positions = self._venue_account(venue)
            if equity > 0:
                pos_notional = 0.0
                for p in positions:
                    # SWAP 持仓 notionalUsd 为美元名义价值；paper 行直接带 notional；现货按 数量×市价
                    pos_notional += float(p.get("notionalUsd") or p.get("notional") or 0) or abs(
                        float(p.get("pos") or p.get("sz") or 0) * (
                            float(p.get("markPx") or p.get("avgPx") or p.get("last")
                                  or p.get("entry_px") or 0)))
                if (pos_notional + notional) / equity * 100 > float(r["params"]["pct"]):
                    db.add_risk_event("max_position_pct", "warning", "blocked",
                                      {"venue": venue, "pos_notional": round(pos_notional, 2),
                                       "equity": round(equity, 2)})
                    raise RiskBlocked(f"仓位占比超过上限（{venue}）")

    # ================= 事中监控 =================
    def _begin_breaker(self, reason: str, venue: str, force: bool = False) -> bool:
        """在任何 await/任务调度前持久化暂停，消除触发到平仓之间的新仓窗口。"""
        if venue in self._breaker_pending or (self.is_halted(venue) and not force):
            return False
        self.state[f"{venue}_halted"] = True
        self.state[f"{venue}_halt_reason"] = reason
        db.set_setting("risk_state", self.state)
        self._breaker_pending.add(venue)
        return True

    def _trigger_breaker(self, reason: str, venue: str) -> None:
        """立即暂停触发 venue，再异步撤单平仓；无事件循环时也不能继续开仓。"""
        venue = self._venue(venue)
        if not self._begin_breaker(reason, venue):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._breaker_pending.discard(venue)
            log.error("风控熔断(无事件循环，保守直标，%s): %s", venue, reason)
        else:
            loop.create_task(self._finish_breaker(reason, venue))

    def on_equity(self, equity: float, avail: float | None = None, venue: str = "paper") -> None:
        """P0-4 接通：账户权益事件（OKX 轮询/WS 与 Paper 决策共用）触发自动风控：
        日内亏损熔断 / 最大回撤熔断（risk_rules 热生效）；auto_reduce_liq 保守降档。

        关键：基线（峰值/日内起点）严格按 venue 分离（paper / okx），两路权益绝不混用，
        否则空账户(0.003)会被纸面初始资金(10000)判定为"回撤 100%"。
        权益骤降不能证明发生出金，不重置基线；已有正基线跌至零也必须参与熔断判断。"""
        venue = self._venue(venue)
        if not math.isfinite(equity):
            return
        pk = f"{venue}_peak_equity"
        dk = f"{venue}_day_start_equity"
        day_key = time.strftime("%Y-%m-%d", time.gmtime(int(time.time() * 1000) / 1000))
        if self.state.get(f"{venue}_day_key") != day_key:
            self.state[f"{venue}_day_key"] = day_key
            self.state[dk] = equity
        peak = self.state.get(pk)
        if not peak or equity > peak:
            self.state[pk] = equity
            peak = equity
        if avail is not None and equity > 0:
            ratio = avail / equity
            rl = self._rule("auto_reduce_liq")
            if rl and rl["enabled"]:
                warn = float(rl["params"].get("margin_ratio_warn", 0.10))
                danger = float(rl["params"].get("margin_ratio_danger", 0.05))
                self.state[f"{venue}_reduce_hint"] = ratio <= warn
                if ratio <= danger and not self.is_halted(venue):
                    self._trigger_breaker(
                        f"可用资金占比 {ratio:.1%} 低于危险阈值 {danger:.1%}（auto_reduce_liq）", venue)
            else:
                self.state[f"{venue}_reduce_hint"] = False
        else:
            self.state[f"{venue}_reduce_hint"] = False
        # 峰值只按 venue 键维护（全局旧键已废弃，防止跨 venue 100% 误熔断）

        r = self._rule("max_daily_loss_pct")
        if r and r["enabled"] and not self.is_halted(venue):
            start = self.state.get(dk) or equity
            if start > 0 and (start - equity) / start * 100 >= float(r["params"]["pct"]):
                self._trigger_breaker(
                    f"日内亏损 {(start - equity) / start * 100:.2f}% 达到熔断阈值 {r['params']['pct']}%（{venue}）", venue)
        r = self._rule("max_drawdown_pct")
        if r and r["enabled"] and not self.is_halted(venue) and peak and peak > 0:
            if (peak - equity) / peak * 100 >= float(r["params"]["pct"]):
                self._trigger_breaker(
                    f"账户回撤 {(peak - equity) / peak * 100:.2f}% 达到熔断阈值 {r['params']['pct']}%（{venue}）", venue)
        db.set_setting("risk_state", self.state)

    def on_account(self, payload: dict) -> None:
        """兼容入口（OKX AccountService.refresh 回调）：计算权益与可用资金后走 on_equity。"""
        summary = (payload or {}).get("summary") or {}
        if summary.get("totalEq") in (None, ""):
            return
        equity = float(summary.get("totalEq") or 0)
        avail = None
        for d in summary.get("details") or []:
            if (d.get("ccy") or "").upper() == "USDT":
                # 显式零可用余额不能被 cashBal 或 equity 覆盖。
                value = d.get("availBal")
                if value in (None, ""):
                    value = d.get("cashBal")
                if value not in (None, ""):
                    avail = (avail or 0.0) + float(value)
        self.on_equity(equity, avail=avail, venue="okx")

    def status(self, venue: str | None = None) -> dict:
        """风控状态。venue 决定口径：paper 看模拟盘账户、其余看实盘账户。

        修复：原实现固定读 okx_* 基线 + 旧键 "day_key"，于是模拟盘模式下页面上的
        日内盈亏/回撤显示的是实盘账户的数字，day_key 也永远停在上一次写旧键的日期。
        """
        v = self._venue(venue or "okx")
        equity, _ = self._venue_account(v)
        start = self.state.get(f"{v}_day_start_equity") or 0
        peak = self.state.get(f"{v}_peak_equity") or 0
        return {
            "venue": v,
            "halted": self.is_halted(v),
            "halt_reason": self.halt_reason(v),
            "reduce_hint": self.reduce_hint(v),
            "breaker_in_progress": v in self._breaker_pending,
            "day_key": self.state.get(f"{v}_day_key"),
            "day_start_equity": start,
            "daily_pnl_pct": round((equity - start) / start * 100, 2) if start else 0,
            "peak_equity": peak,
            "drawdown_pct": round((peak - equity) / peak * 100, 2) if peak else 0,
            "rules": self.rules,
            "env": self.env,
        }

    # ================= 熔断与 Kill Switch =================
    async def circuit_breaker(self, reason: str, venue: str = "okx") -> dict:
        venue = self._venue(venue)
        if not self._begin_breaker(reason, venue):
            return {"venue": venue, "already_halted": True}
        return await self._finish_breaker(reason, venue)

    async def _finish_breaker(self, reason: str, venue: str,
                              event: str = "circuit_breaker") -> dict:
        try:
            async with self._breaker_locks[venue]:
                log.error("风控熔断(%s): %s", venue, reason)
                manager_error = None
                if self.manager:
                    try:
                        await self.manager.halt_all(reason, venue=venue)
                    except Exception as e:
                        manager_error = f"策略停机: {e}"
                report = await self._flatten_all(reason, venue)
                if manager_error:
                    report["errors"].append(manager_error)
                outcome = "halted_with_errors" if report["errors"] else "liquidated+halted"
                db.add_risk_event(event, "error", outcome,
                                  {"venue": venue, "reason": reason, "report": report})
                event_bus.publish("risk", {"event": event, "venue": venue,
                                           "reason": reason, "report": report})
                return report
        finally:
            self._breaker_pending.discard(venue)

    async def kill_switch(self, actor: str = "user", venue: str = "okx") -> dict:
        venue = self._venue(venue)
        reason = "Kill Switch 手动触发"
        # 手动 Kill 可重试先前失败的平仓，但不能与正在执行的撤单平仓重叠。
        if not self._begin_breaker(reason, venue, force=True):
            return {"venue": venue, "already_halted": True, "breaker_in_progress": True}
        db.add_audit(actor, "kill_switch", {"venue": venue}, "executing")
        report = await self._finish_breaker(reason, venue, event="kill_switch")
        db.add_audit(actor, "kill_switch", {"venue": venue}, json.dumps(report, ensure_ascii=False))
        return report

    async def _flatten_all(self, reason: str, venue: str) -> dict:
        """撤全部挂单 + 全平合约持仓；单步失败重试 3 次（红线 M6-6）。"""
        venue = self._venue(venue)
        report = {"venue": venue, "canceled": 0, "closed": 0, "errors": [], "reason": reason}
        executor = self.paper if venue == "paper" else self.oms
        if not executor:
            report["errors"].append(f"{venue} 执行器未连接")
            return report
        pending = {"canceled": ("撤单", executor.cancel_all_orders),
                   "closed": ("平仓", executor.close_all_positions)}
        errors = {}
        for attempt in range(3):
            for key, (label, action) in list(pending.items()):
                try:
                    report[key] += await action()
                except Exception as e:
                    errors[key] = f"{label}: {e}"
                else:
                    pending.pop(key)
                    errors.pop(key, None)
            if not pending:
                break
            if attempt < 2:
                await asyncio.sleep(1.0)
        report["errors"] = list(errors.values())
        return report

    async def resume(self, actor: str = "user", venue: str = "okx") -> None:
        """人工解除当前 venue 熔断，撤单平仓进行中禁止提前恢复。"""
        v = self._venue(venue)
        if v in self._breaker_pending:
            raise RiskBlocked(f"{v} 正在执行撤单平仓，完成后才能恢复")
        async with self._breaker_locks[v]:
            if v in self._breaker_pending:
                raise RiskBlocked(f"{v} 正在执行撤单平仓，完成后才能恢复")
            self._migrate_legacy_state()
            self.state[f"{v}_halted"] = False
            self.state[f"{v}_halt_reason"] = ""
            eq, _ = self._venue_account(v)
            if eq > 0:
                self.state[f"{v}_day_start_equity"] = eq
            db.set_setting("risk_state", self.state)
            db.add_audit(actor, "risk_resume", {"venue": v}, "ok")
            event_bus.publish("risk", {"event": "resumed", "venue": v})
