import type { Position } from '../api/types';

// Mirrors the backend's product mapping for the existing symbol + leverage controls.
export function tradingProductLabel(instId: string, leverage: number = 1, tdMode?: string): string {
  if (instId.endsWith('-SWAP')) return '永续合约';
  if (leverage > 1 || tdMode === 'isolated' || tdMode === 'cross') return '杠杆现货';
  return '现货';
}

export function livePositionDisplay(position: Position) {
  const [base, quote] = position.instId.split('-');
  const margin = position.instType === 'MARGIN' || !!position.posCcy;
  const swap = position.instType === 'SWAP' || position.instId.endsWith('-SWAP');
  let dir: '多' | '空' | '待确认';
  let size: number | null = Math.abs(position.pos);
  if (margin) {
    // MARGIN 空仓的 pos 是计价币余额；数量应显示基础币负债及应计利息。
    dir = position.posCcy === base ? '多' : position.posCcy === quote ? '空' : '待确认';
    if (dir === '空') {
      size = position.liabCcy === base && position.liab != null
        ? position.liab + (position.interest || 0) : null;
    } else if (dir === '待确认') size = null;
  } else {
    dir = position.posSide === 'short' ? '空' : position.posSide === 'long' ? '多'
      : position.pos >= 0 ? '多' : '空';
  }
  return { dir, size, unit: swap ? '张' : base,
    product: margin ? '杠杆现货' : swap ? '永续合约' : '现货' };
}
