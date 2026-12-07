# BitVault 策略研究说明（Pullback 实验开关）

> 状态：**研究阶段原型**。默认正式策略（official）与生产行为 100% 一致；
> 本实验仅用于收集样本，**不构成参数/策略调整建议**。

---

## 1. 实验开关使用方式

- 配置字段：`strategy_mode`
  - `official`（**默认**）：pullback 被准入层拦截（与生产完全一致）；
  - `research_pullback` 额外允许 **pullback** 进入后续评分、守卫和风控流程。
  - `research_pullback_htf` 在同一组候选上增加中周期反向过滤，仅供模拟盘研究。用法与对照结果见第 9 节。
- 运行时切换（服务器/本地皆可，BCL/A 受 auth+confirm 保护）：

```bash
# 开启实验
curl -X POST https://bitvault.iyouzi.cc/api/brain/config \
  -H "Authorization: Bearer <BV_API_TOKEN>" -H "Content-Type: application/json" \
  -d '{"strategy_mode":"research_pullback","confirm":true}'

# 切回正式
curl -X POST .../api/brain/config -d '{"strategy_mode":"official","confirm":true}'
```

- venue（paper/okx）独立配置（`autopilot_config_{venue}`）。原有 `research_pullback` 可在两个通道使用。
- 状态查看：`GET /api/brain/status` → `strategy_mode`；
- 开关为**运行时切换**：改的是配置持久化值，下一次决策立即生效；不重启服务。

## 2. 当前正式策略基线（不允许更改的部分）

| 项 | 约束 |
|---|---|
| 准入 | require_setup=true + setup_filter="breakout_retest"（official 下 pullback 拦截） |
| Score | SCORE_MIN=70，权重 20/15/15/15/10/10/15 |
| Guards | 11 项全过（regime/htf_conflict/score/rr/chase/divergence/sl_range/structure_room/cost/risk_state/liq_safety） |
| RR | ≥2.0 |
| Regime | classify_regime 七态（阈值不变） |
| 仓位 | 1% 风险预算 × _risk_tier(1/0.5/0.25/0) × reduce_hint(0.5) |
| SL/TP | 结构止损 0.4~2.5%；TP1=1R25%→TP2=2R35%→trail 2.5ATR→TP3=3R；时间止损 120bar |
| 杠杆 | normal=2x / sprint=min(10, cap)（cap=13 上限） |
| 风控 | check_pretrade（支持集/熔断/杠杆上限/频率/单笔/占比）+ 自动熔断（venue 分账）+ kill_switch |
| SHORT 额外 | 自动驾驶要求 leverage > 1。候选形态由当前策略模式决定。 |

## 3. 实验策略定义（research_pullback）

- **唯一变化**：`_setup_gate()` 准入层对 `pullback` 返回放行；
- 之后 **detect_setup → score_side → plan_trade → check_gate(11) → position_size → risk.check_pretrade → execution** 全部为现有正式实现，一个参数都不改；
- 因此 pullback 通过全部 11 守卫的概率由真实规则决定——这正是要收集的样本；
- 不绕过：HTF conflict、chase、divergence、sl_range、structure room、cost、risk_state、liq_safety、杠杆、清算距离。

## 4. 数据字段（日志 & trade_journal）

每次决策（signals, instance_id=0）已含：
`action`（decide:wait / gate:long|short:pass|fail）+ `payload`：
- `strategy_mode`、`regime`、`regime_reason`、`htf_4h/htf_1h`、`eval_details`（side/setup/skip/score/gate/detail）
- 开仓质量：`signal_score`、`rr`、`checks`（十一项每项 ok/why）、`plan`(entry/sl/tp…)、`block_layer`（wait 卡层：data_insufficient/stale_data/live_not_ready/has_position/throttle/setup_or_gate）

每笔已平仓（trade_journal 表）已含：
`ts/venue/inst_id/side/entry_px/exit_px/sz/sl_px/tp1_px/tp2_px/mfe_px/mae_px/mfe_r/mae_r/pnl/fees/leverage/risk_tier/regime/setup/score/htf_4h/htf_1h/exit_reason/hold_bars/open_ts/strategy_mode/guards_json`

## 5. 统计口径与工具

```bash
python backend/scripts/stats_strategy_mode.py            # 服务器库
# 或本地： cd backend && python scripts/stats_strategy_mode.py
```
输出：卡层分布、mode×regime×setup×结果矩阵、gate pass/fail、score 分布（min/avg/max）、守卫失败 TOP、trade_journal 胜率/均值R/PF/MFE/MAE（按 mode 分组）。

## 6. 研究问题 ↔ 所需样本

1. pullback 各 regime 表现 → 矩阵 `(strateg_mode, regime, setup, result)`
2. Score 分布 → `score` 组（缺样本即说明被守卫/准入拦截）
3. 拦截 pullback 的 Guards → `guard_fail` 计数
4. 最终通过率 → gate pass / (gate pass+gate fail+准入外) ；注意区分"卡准入"与"卡守卫"
5. 胜率/平均 R/PF/MaxDD → trade_journal（需至少 20+ 笔 close 才有意义）
6. MFE/MAE → journal mfe_r/mae_r（同 setup 分组）
7. trend_up/range/trend_down 差异 → 矩阵按 regime 切开
8. breakout_retest vs pullback 差异 → 两 mode 同表对比

## 7. 结果评估纪律（防过拟合）

- **严禁**根据短期样本（<30 笔平仓或 <2 周）直接调整任何正式参数；
- 评估采用**时间顺序**（不 shuffle）：先做 OOS 切分/随后的 Walk-Forward（见 scripts/run_walk_forward.py 等既有工具），规则口径与 `rules_backtest.py` 共享；
- 转正判据（供后续决策，本轮不执行）建议：在 paper 上积累 ≥50 笔平仓且（时序 OOS 上）满足：PF≥1.15、胜率×均值R 优于官方同窗口、最大回撤无恶化、MFE/MAE 分布尾部可接受；再走一次 holdout 复核后，由人工决策是否提交为正式策略变更；
- 任何阶段都不允许把 research_pullback 自动转为正式、不自动调参、不根据历史结果自动改参数。

## 8. 安全影响（不变）

- research 模式运行在 paper 或 okx 均**不绕过**：venue 隔离、Bearer/confirm 鉴权、risk.check_pretrade、set_leverage、private_ws 健康门、自动熔断；
- Journal/日志记录 strategy_mode，统计可区分 official vs research（字段为每笔/每次决策的 payload/列）。

## 9. 中周期反向过滤实验（2026-12-04）

`research_pullback_htf` 复用 `research_pullback` 的形态准入、评分、仓位和退出。在趋势行情中，中周期明确下跌时跳过做多，明确上涨时跳过做空。5 分钟策略使用已收盘的 1 小时 K 线判定中周期。横盘或缺少中周期方向时，继续执行原有守卫。决策明细中的 `mid_htf_conflict` 记录判定结果。

在模拟盘的 `POST /api/brain/config` 请求体中指定 `{"strategy_mode":"research_pullback_htf","confirm":true}` 可选用实验组，指定 `research_pullback` 可选用对照组。配置接口单独保存当前通道的选择，状态接口返回生效模式。

### 复现历史对照

从项目根目录运行以下命令。脚本使用 OKX 已收盘行情，检查每根 K 线时间连续、价格有效，并把两个模式的逐笔结果和六个行情文件的 SHA-256 写入 `backend/data/paper_review_20261204/report.json`。

```bash
python backend/scripts/validate_entry_rules.py --study paper-htf
```

两组均使用工作区回测引擎，每个标的、每段各从 10,000 USDT 空仓开始，单笔名义金额上限 200 USDT。手续费为单边 0.10%，滑点为单边 0.02%。决策只使用当时已收盘的行情，下一根开盘成交，同根同时触及止盈和止损时先计止损。模型未计借币利息、资金费或逐笔盘口冲击。

| 标的 | 窗口（北京时间） | 对照组净盈亏 / 回合数 | 过滤组净盈亏 / 回合数 | 对照组 / 过滤组最大回撤 |
| --- | --- | ---: | ---: | ---: |
| ETH-USDT | 9 月 1 日 08:00 至 11 月 1 日 08:00 | +0.54 / 11 | −1.11 / 9 | 0.07% / 0.06% |
| ETH-USDT | 11 月 1 日 08:00 至 12 月 4 日 21:20 | −5.62 / 5 | −5.29 / 4 | 0.06% / 0.05% |
| BTC-USDT | 9 月 1 日 08:00 至 11 月 1 日 08:00 | −1.25 / 5 | −1.25 / 5 | 0.02% / 0.02% |
| BTC-USDT | 11 月 1 日 08:00 至 12 月 4 日 21:20 | −2.81 / 10 | +0.36 / 8 | 0.07% / 0.04% |

表中盈亏单位为 USDT。ETH 后段两组的盈利回合均为零，过滤组在前段还错过了盈利交易。后段包含提出假设时已看过的线上交易，两段均为历史复盘。当前结果支持把规则作为可选的模拟盘实验，尚不足以替换默认策略。

## 10. BTC 模拟盘周期复盘（2026-12-07）

12 月 7 日 09:10 的 BTC-USDT 空单在约 91 秒后止损。成交价差亏损 1.0947 USDT，双边手续费 0.4010 USDT，费后净亏 1.4957 USDT。当时 4 小时趋势向下，1 小时趋势向上。用下单前已收盘的 K 线重放，原模式以 70 分通过，`research_pullback_htf` 在中周期冲突检查拦下同一信号。

两段使用相同的 OKX 历史数据日期、10 倍杠杆、200 USDT 单笔上限、15 分钟平仓冷却和 60 分钟连亏休眠。手续费为单边 0.10%，滑点为单边 0.02%。借币利息与资金费未计入。

| BTC-USDT 配置 | 11 月 7 日 08:00 至 11 月 22 日 08:00 | 11 月 22 日 08:00 至 12 月 7 日 09:00 |
| --- | ---: | ---: |
| 1 分钟，原模式 | −2.63 USDT / 5 轮 | −6.89 USDT / 13 轮 |
| 1 分钟，中周期过滤 | −2.63 USDT / 5 轮 | −6.89 USDT / 13 轮 |
| 5 分钟，原模式 | −0.75 USDT / 4 轮 | +0.90 USDT / 7 轮 |
| 5 分钟，中周期过滤 | −0.75 USDT / 4 轮 | +4.08 USDT / 5 轮 |

时间为北京时间。ETH 在相同窗口的 5 分钟过滤组前段净亏 6.79 USDT，后段无成交。本轮只把 5 分钟加中周期过滤用作 BTC 模拟盘试验，后续按 `research_pullback_htf` 的完整成交轮次核对双边手续费和费后净盈亏。

试验于 12 月 7 日 20:52 在空仓时启用。切换前最后一笔模拟成交编号为 82，原对账基线之后的两轮净盈亏合计 +1.7690 USDT。

```bash
python backend/scripts/validate_entry_rules.py --study paper-htf-1m
python backend/scripts/validate_entry_rules.py --study paper-htf-5m
```
