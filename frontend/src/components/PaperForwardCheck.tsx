import { useState } from 'react';
import { Button, Descriptions, Modal } from 'antd';
import { getPaperForwardValidation } from '../api/endpoints';
import type { PaperForwardValidation } from '../api/types';
import { fmtTime } from '../utils/format';

const states: Record<PaperForwardValidation['state'], string> = {
  not_started: '尚未设置核对起点', awaiting_fills: '等待上线后的第一笔成交',
  open: '持仓中，账户清仓后核对现金', verified: '已与空仓现金变动核对',
  mismatch: '现金变动与成交账本有差额', incomplete: '成交或持仓记录待核查',
  account_reset: '模拟账户已重置，本次核对已结束',
};
const amount = (v?: number | null) => v == null ? '—' : `${v.toFixed(6)} USDT`;

export default function PaperForwardCheck() {
  const [report, setReport] = useState<PaperForwardValidation | null>(null);
  const [busy, setBusy] = useState(false);
  const open = async () => {
    setBusy(true);
    try { setReport(await getPaperForwardValidation()); }
    catch { /* API client displays the error. */ }
    finally { setBusy(false); }
  };
  return <>
    <Button size="small" onClick={open} loading={busy}>查看上线后费后对账</Button>
    <Modal title="上线后费后对账" open={!!report} onCancel={() => setReport(null)} footer={null}>
      {report && <Descriptions column={1} size="small" items={[
        { key: 'state', label: '核对状态', children: states[report.state] },
        ...(report.baseline ? [
          { key: 'start', label: '起点', children: fmtTime(report.baseline.started_at) },
          { key: 'cash', label: '起点现金', children: amount(report.baseline.opening_cash) },
        ] : []),
        ...(report.fill_count != null ? [
          { key: 'count', label: '新增成交 / 完整平仓', children: `${report.fill_count} 笔 / ${report.closed_rounds} 轮` },
          { key: 'gross', label: '已平仓毛盈亏', children: amount(report.realized_gross) },
          { key: 'open', label: '已平仓轮次开仓费', children: amount(report.opening_fees) },
          { key: 'close', label: '已平仓轮次平仓费', children: amount(report.closing_fees) },
          { key: 'net', label: '已平仓费后盈亏', children: amount(report.net_pnl) },
          { key: 'change', label: '空仓现金变动', children: amount(report.flat_cash_change) },
          { key: 'diff', label: '对账差额', children: amount(report.difference) },
        ] : []),
      ]} />}
    </Modal>
  </>;
}
