// 交易闭环表：FIFO 开平配对，展示开仓价 / 平仓价 / 资费 / 净收入，模拟盘与 OKX 通用。
import { useEffect, useState, useCallback } from 'react';
import { Table, Empty, Statistic, Row, Col, Tag } from 'antd';
import { getRoundtrips } from '../api/endpoints';
import { fmtPx, fmtTime, pnlColor } from '../utils/format';
import type { RoundTrip, RoundTripSummary } from '../api/types';

export function fmtSource(s?: string): string {
  if (!s || s === 'manual') return '手动';
  if (s.startsWith('autopilot')) return '自动驾驶';
  if (s.startsWith('strategy')) return `策略${s.replace(/^strategy[:_]*/, '')}`;
  return s;
}

function fmtHold(s?: number): string {
  if (!s || s <= 0) return '--';
  if (s < 60) return `${s}秒`;
  if (s < 3600) return `${Math.floor(s / 60)}分钟`;
  if (s < 86400) return `${(s / 3600).toFixed(1)}小时`;
  return `${(s / 86400).toFixed(1)}天`;
}

const pad = { padding: '12px 16px 0' } as const;

export default function RoundTripTable({ venue, pageSize = 10 }: { venue: 'paper' | 'okx'; pageSize?: number }) {
  const [data, setData] = useState<RoundTripSummary | null>(null);
  const [loading, setLoading] = useState(false);

  const refresh = useCallback(async () => {
    setLoading(true);
    try { setData(await getRoundtrips(venue, 200)); }
    catch { /* Service and session errors are handled by the client. */ }
    finally { setLoading(false); }
  }, [venue]);

  useEffect(() => {
    refresh();
    const t = setInterval(refresh, 5000);
    return () => clearInterval(t);
  }, [refresh]);

  const closed = [...(data?.closed ?? [])].reverse(); // 最新平仓在前
  const verified = closed.filter(r => r.accounting_complete !== false && r.pnl != null && r.fee != null);
  const pnlSum = verified.reduce((a, r) => a + r.pnl!, 0);
  const feeSum = verified.reduce((a, r) => a + r.fee!, 0);
  const wins = verified.filter((r) => r.pnl! > 0).length;
  const winRate = verified.length ? (wins / verified.length) * 100 : 0;

  return (
    <div>
      {/* venue 区分横幅：模拟盘蓝色 / OKX 实盘橙色，一眼分清 */}
      <div
        className={venue === 'paper' ? 'rt-venue-paper' : 'rt-venue-okx'}
        style={{ margin: '12px 16px 0', padding: '6px 12px', borderRadius: 6, fontWeight: 600, fontSize: 13 }}
      >
        {venue === 'paper' ? '本地模拟盘（虚拟 USDT，自动驾驶在此通道运行）' : 'OKX 实盘账户（真实资金）'}
      </div>
      <Row gutter={16} style={pad}>
        <Col xs={8} md={4}>
          <Statistic title="完整交易" value={data?.total ?? 0} suffix="轮" loading={loading} />
        </Col>
        <Col xs={8} md={5}>
          <Statistic title="交易净收益（最近200轮，未计持仓成本）" value={pnlSum} precision={4} suffix="USDT"
            valueStyle={{ color: pnlColor(pnlSum) || undefined }} loading={loading} />
        </Col>
        <Col xs={8} md={5}>
          <Statistic title="已核算轮次交易费" value={feeSum} precision={4} suffix="USDT" loading={loading} />
        </Col>
        <Col xs={8} md={4}>
          <Statistic title={`胜率（${verified.length}轮已核算）`} value={verified.length ? winRate : '--'} precision={1} suffix="%" loading={loading} />
        </Col>
        <Col xs={16} md={6}>
          <Statistic title="未平仓交易" value={data?.open_rounds?.length ?? 0} suffix="轮" loading={loading} />
        </Col>
      </Row>
      {verified.length < closed.length && <div style={pad}>部分轮次费用币种或规格待核对，暂不计入收益和胜率。</div>}
      <div style={{ ...pad, color: '#8c8c8c', fontSize: 12 }}>每轮合并分批平仓；已核算表示成交与交易费资料齐全，以上收益未计借币利息及资金费。</div>
      <Table
        style={{ marginTop: 8, padding: '0 16px 8px' }}
        size="small"
        rowKey={(r: RoundTrip) => r.round_id || `${r.inst_id}-${r.side}-${r.open_ts}-${r.close_ts}-${r.open_px}`}
        dataSource={closed}
        loading={loading}
        rowClassName={(r: RoundTrip) => (r.pnl != null && r.pnl > 0 ? 'rt-profit' : r.pnl != null && r.pnl < 0 ? 'rt-loss' : '')}
        pagination={closed.length > pageSize ? { pageSize, size: 'small' } : false}
        locale={{ emptyText: <Empty description="暂无已平仓交易" style={{ padding: 30 }} /> }}
        columns={[
          { title: '平仓时间', dataIndex: 'close_ts', width: 150, render: fmtTime },
          { title: '币种', dataIndex: 'inst_id', width: 120 },
          { title: '方向', dataIndex: 'side', width: 60, render: (s: string) => (
            <Tag color={s === 'short' ? 'red' : 'green'}>{s === 'short' ? '空' : '多'}</Tag>
          ) },
          { title: '开仓价', dataIndex: 'open_px', width: 100, render: fmtPx },
          { title: '平仓价', dataIndex: 'close_px', width: 100, render: fmtPx },
          { title: '数量', dataIndex: 'sz', width: 90, render: (v: number) => v?.toFixed(6) },
          { title: '交易费', dataIndex: 'fee', width: 90, render: (v: number | null) => <span style={{ color: '#8c8c8c' }}>{v == null ? '待核对' : v.toFixed(4)}</span> },
          { title: '交易净收益', dataIndex: 'pnl', width: 110, render: (v: number | null) => (
            v == null ? <Tag>待核对</Tag> : <span style={{ color: pnlColor(v) || undefined }}>{v > 0 ? '+' : ''}{v.toFixed(4)}</span>
          ) },
          { title: '收益率', dataIndex: 'pnl_pct', width: 90, render: (v: number | null) => (
            v == null ? '待核对' : <span style={{ color: pnlColor(v) || undefined }}>{v > 0 ? '+' : ''}{(v * 100).toFixed(2)}%</span>
          ) },
          { title: '持仓', dataIndex: 'hold_s', width: 80, render: fmtHold },
          { title: '来源', dataIndex: 'source', width: 90, render: (s: string) => fmtSource(s) },
        ]}
      />
    </div>
  );
}
