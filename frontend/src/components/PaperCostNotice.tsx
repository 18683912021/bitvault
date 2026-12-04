import type { PaperCostModel } from '../api/types';

export default function PaperCostNotice({ model, dark = false }: { model?: PaperCostModel; dark?: boolean }) {
  const pct = (rate: number) => `${(rate * 100).toFixed(2)}%`;
  return (
    <div style={{ marginTop: 10, padding: '8px 12px', borderRadius: 8, fontSize: 12,
      color: dark ? '#e1c48d' : '#785b25', background: dark ? 'rgba(212,177,106,0.08)' : '#fffbe6' }}>
      <strong>模拟成本口径</strong>
      {model ? <>
        <div>固定手续费：挂单 {pct(model.fee_maker)} / 吃单 {pct(model.fee_taker)} 每边；市价滑点 {pct(model.slippage)} 每边。</div>
        <div>借币年利率：{model.borrow.annual_rate == null ? '未知，未计利息' : pct(model.borrow.annual_rate)}；永续资金费{model.funding.included_in_pnl ? '已计入' : '未计入'}。</div>
        {!model.accounting_complete && <div>当前收益已计交易费，仍缺持仓成本；固定费率并非账户实际费率。</div>}
      </> : <div>成本模型未返回，完整收益口径待确认。</div>}
    </div>
  );
}
