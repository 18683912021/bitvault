// 移动端「我的」（深色）：驾驶模式 / 风控状态 / 系统信息 / 模拟盘重置 / 紧急制动。
import { useEffect, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { useAppStore } from '../store/useAppStore';
import { getBrainStatus, updateBrainConfig, resetPaperAccount, getStatus, killSwitch } from '../api/endpoints';
import { usePaperAccount } from './usePaperAccount';
import { isSignedIn, useBrowserSession } from '../api/session';
import { metaFromId } from '../components/InstrumentSelect';
import { MCard, MCardTitle, MButton, MDialog, PnLText, toast } from './shared';
import { tradingProductLabel } from '../utils/tradingProduct';
import BrowserAccess from '../components/BrowserAccess';
import PaperLeverageSelect from '../components/PaperLeverageSelect';
import PaperForwardCheck from '../components/PaperForwardCheck';

export default function MobileMine({ canDrive }: { canDrive: boolean }) {
  const nav = useNavigate();
  const venue = useAppStore((s) => s.venue);
  const instId = useAppStore((s) => s.instId);
  const hasKey = useAppStore((s) => s.hasKey);
  const wsConnected = useAppStore((s) => s.wsConnected);
  const [brain, setBrain] = useState<any>(null);
  const [sys, setSys] = useState<any>(null);
  const role = useBrowserSession(s => s.role);
  const canOperate = role === 'operator';
  const canRead = isSignedIn(role);
  const [paper, setPaper] = usePaperAccount(canRead && venue === 'paper', 5000);
  const [resetOpen, setResetOpen] = useState(false);
  const [killOpen, setKillOpen] = useState(false);
  const [modeConfirm, setModeConfirm] = useState<'normal' | 'sprint' | null>(null);
  const [busy, setBusy] = useState(false);
  const confirmedLeverage = modeConfirm === 'sprint'
    ? Math.min(10, brain?.leverage_cap ?? 10) : Math.min(2, brain?.leverage_cap ?? 2);

  useEffect(() => {
    const poll = async () => {
      try {
        const [b, s] = await Promise.all([getBrainStatus(), getStatus()]);
        setBrain(b);
        setSys(s);
      } catch { /* ignore */ }
    };
    poll();
    const t = setInterval(poll, 5000);
    return () => clearInterval(t);
  }, []);

  const switchMode = async (mode: 'normal' | 'sprint') => {
    const lev = mode === 'sprint' ? Math.min(10, brain?.leverage_cap ?? 10) : Math.min(2, brain?.leverage_cap ?? 2);
    setModeConfirm(null);
    setBusy(true);
    try {
      await updateBrainConfig({ mode, leverage: lev }, venue);
      setBrain(await getBrainStatus());
      toast(`已切换到${mode === 'sprint' ? '冲刺' : '稳健'}模式（${tradingProductLabel(instId, lev)} ${lev}x）`);
    } catch (e: any) {
      toast('切换失败：' + (e?.message || ''), 'err');
    } finally {
      setBusy(false);
    }
  };

  const doReset = async () => {
    setBusy(true);
    try {
      const { account } = await resetPaperAccount(10000);
      setPaper(account);
      toast('模拟盘已重置为 10,000 USDT');
    } catch (e: any) {
      toast('重置失败：' + (e?.message || ''), 'err');
    } finally {
      setBusy(false);
      setResetOpen(false);
    }
  };

  const doKill = async () => {
    setBusy(true);
    try {
      await killSwitch();
      toast('紧急制动已触发：所有策略停机，仅允许减仓');
    } catch (e: any) {
      toast('触发失败：' + (e?.message || ''), 'err');
    } finally {
      setBusy(false);
      setKillOpen(false);
    }
  };

  const entries = [
    { to: '/orders', label: '订单与成交', desc: '挂单、历史订单和费后盈亏' },
    { to: '/account', label: '账户资产', desc: '账户权益和持仓明细' },
    { to: '/risk', label: '风控中心', desc: '决策周期、熔断状态和风控规则' },
    { to: '/strategies', label: '策略实例', desc: '回测与实例管理（建议 PC 操作）' },
    { to: '/backtest', label: '回测中心', desc: '历史回测（建议 PC 操作）' },
    { to: '/notifications', label: '通知中心', desc: '系统通知' },
  ];

  return (
    <div className="space-y-3.5 p-3.5">
      <BrowserAccess />
      {/* 账户卡 */}
      <MCard glow>
        <MCardTitle title={venue === 'paper' ? '模拟盘账户' : 'OKX 实盘账户'} extra={
          <span className="text-[11px] text-white/55">{venue === 'paper' ? '虚拟资金' : '真实资金'}</span>
        } />
        {paper ? <div className="flex items-end justify-between">
          <div>
            <div className="text-[11px] text-white/58">账户权益</div>
            <div className="text-[30px] font-bold tabular-nums">
              <span className="text-[17px] text-white/50 font-medium">$</span>{paper.equity.toFixed(2)}
            </div>
          </div>
          <div className="text-right">
            <div className="text-[11px] text-white/58">累计盈亏</div>
            <PnLText v={paper.equity - paper.initial} className="text-[18px] font-bold tabular-nums" />
          </div>
          <div className="text-right">
            <div className="text-[11px] text-white/58">持仓</div>
            <div className="text-[18px] font-bold tabular-nums">{paper.positions.length}<span className="text-[11px] text-white/58">个</span></div>
          </div>
        </div> : <span className="text-[13px] text-white/55">
          {!canRead ? '登录后可查看账户资产' : venue === 'paper' ? '正在读取模拟账户…' : '实盘资产请在电脑端查看'}
        </span>}
      </MCard>

      {canRead && venue === 'paper' && <PaperForwardCheck />}

      {/* 驾驶模式 */}
      <MCard>
        <MCardTitle title="驾驶模式（杠杆）" extra={
          <span className="text-[11px] text-white/55">上限 {brain?.leverage_cap ?? 10}x</span>
        } />
        <div className="grid grid-cols-2 gap-3">
          <ModeBtn
            disabled={!canDrive || busy}
            active={brain?.mode === 'normal' && brain?.leverage === Math.min(2, brain?.leverage_cap ?? 10)}
            title="稳健"
            lev={`${Math.min(2, brain?.leverage_cap ?? 2)}x`}
            desc={tradingProductLabel(instId, Math.min(2, brain?.leverage_cap ?? 2))}
            onClick={() => setModeConfirm('normal')}
          />
          <ModeBtn
            disabled={!canDrive || busy}
            active={brain?.mode === 'sprint' && brain?.leverage === Math.min(10, brain?.leverage_cap ?? 10)}
            title="冲刺"
            lev={`${Math.min(10, brain?.leverage_cap ?? 10)}x`}
            desc={tradingProductLabel(instId, Math.min(10, brain?.leverage_cap ?? 10))}
            onClick={() => setModeConfirm('sprint')}
          />
        </div>
        {canDrive && venue === 'paper' && brain && <div className="mt-3 flex items-center justify-between text-[13px]">
          <span>杠杆倍数</span>
          <PaperLeverageSelect value={brain.leverage} cap={brain.leverage_cap ?? 10}
            refresh={async () => setBrain(await getBrainStatus())} />
        </div>}
        <p className="mt-3 text-[11px] text-white/50">杠杆调整保证金需求，下单金额由风险预算和单笔上限决定。</p>
      </MCard>

      {/* 紧急制动 */}
      <MCard>
        <div className="flex items-center justify-between gap-3">
          <div>
            <div className="text-[14px] font-semibold">紧急制动</div>
            <div className="text-[12px] text-white/58 mt-0.5">立即停机所有策略与开仓，仅允许减仓</div>
          </div>
          <button
            disabled={!canOperate || busy}
            onClick={() => setKillOpen(true)}
            className="shrink-0 px-4 h-10 rounded-xl text-[13px] font-bold text-[#ff4d67] border border-[#ff4d67]/45 bg-[#ff4d67]/10"
          >
            触发熔断
          </button>
        </div>
      </MCard>


      {/* 系统信息 */}
      <MCard>
        <MCardTitle title="系统信息" />
        <InfoRow k="驾驶标的" v={metaFromId(instId).label} />
        <InfoRow k="自动驾驶" v={brain?.enabled ? `运行中（${brain?.mode === 'sprint' ? '冲刺' : '稳健'} ${brain?.leverage}x · ${brain?.period}）` : '已刹车'} />
        <InfoRow k="执行通道" v={venue === 'okx' ? '实盘 · 真实资金' : '模拟 · 虚拟资金'} />
        <InfoRow k="OKX Key" v={hasKey ? `已连接（${sys?.env || '—'}）` : '未连接 · 请用 PC 端配置'} />
        <InfoRow k="实时连接" v={!canOperate ? '公开行情定时刷新' : wsConnected ? '正常' : '正在重连'} />
      </MCard>

      {/* 模拟盘重置 */}
      <MCard>
        <div className="flex items-center justify-between">
          <div>
            <div className="text-[14px] font-semibold">模拟盘重置</div>
            <div className="text-[12px] text-white/58 mt-0.5">恢复为 10,000 USDT 初始资金</div>
          </div>
          <button
            disabled={!canOperate || busy}
            className="shrink-0 px-4 h-10 rounded-xl text-[13px] font-medium text-white/75 border border-white/15 bg-white/[0.06]"
            onClick={() => setResetOpen(true)}
          >
            重置
          </button>
        </div>
      </MCard>

      {/* 功能入口 */}
      <MCard>
        <MCardTitle title="更多功能" />
        {entries.map((e) => (
          <button
            key={e.to}
            onClick={() => nav(e.to)}
            className="w-full flex items-center justify-between py-2.5 border-b border-white/[0.05] last:border-0"
          >
            <span>
              <span className="text-[14px] font-medium text-white/85">{e.label}</span>
              <span className="text-[12px] text-white/45 ml-2">{e.desc}</span>
            </span>
            <span className="text-white/25">›</span>
          </button>
        ))}
      </MCard>

      <div className="text-center text-[11px] text-white/20 pb-2">BitVault · H5 驾驶舱 · v1.2</div>

      <MDialog
        open={modeConfirm != null}
        title={`切换到${modeConfirm === 'sprint' ? '冲刺' : '稳健'}模式？`}
        desc={`将使用${tradingProductLabel(instId, confirmedLeverage)} ${confirmedLeverage}x（风控上限 ${brain?.leverage_cap ?? 10}x）。杠杆调整保证金需求，下单金额由风险预算和单笔上限决定。`}
        okText="确认切换"
        onOk={() => switchMode(modeConfirm!)}
        onClose={() => setModeConfirm(null)}
      />
      <MDialog
        open={resetOpen}
        title="重置模拟盘？"
        desc="将清空本地模拟账户的全部资产与成交记录，恢复为 10,000 USDT。该操作不可回退。"
        okText="确认重置"
        danger
        onOk={doReset}
        onClose={() => setResetOpen(false)}
      />
      <MDialog
        open={killOpen}
        title="触发紧急制动？"
        desc="将触发全局熔断：所有策略停机、禁止开仓，仅允许减仓。解除需在风控中心人工确认。"
        okText="确认制动"
        danger
        onOk={doKill}
        onClose={() => setKillOpen(false)}
      />
    </div>
  );
}

function ModeBtn({ active, title, lev, desc, onClick, disabled }: {
  active: boolean; title: string; lev: string; desc: string; onClick: () => void; disabled: boolean;
}) {
  return (
    <button
      disabled={disabled}
      onClick={onClick}
      className={`rounded-xl py-3 text-center border transition-all ${
        active
          ? 'border-[#7ba3ff]/60 bg-gradient-to-br from-[#3b82f6]/20 to-[#8b5cf6]/20 shadow-[0_0_16px_rgba(59,130,246,0.2)]'
          : 'border-white/[0.08] bg-white/[0.03]'}`}
    >
      <div className="text-[15px] font-bold text-white/85">{title}</div>
      <div className={`text-[20px] font-bold mt-0.5 tabular-nums ${active ? 'text-[#a5c8ff]' : 'text-white/50'}`}>{lev}</div>
      <div className="text-[11px] text-white/55 mt-0.5">{desc}</div>
    </button>
  );
}

function InfoRow({ k, v }: { k: string; v: string }) {
  return (
    <div className="flex justify-between py-1.5 border-b border-white/[0.05] last:border-0 text-[13px]">
      <span className="text-white/58">{k}</span>
      <span className="font-medium text-right text-white/85">{v}</span>
    </div>
  );
}
