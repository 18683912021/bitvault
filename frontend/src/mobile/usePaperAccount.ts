import { useEffect, useState } from 'react';
import { getPaperAccount } from '../api/endpoints';
import type { PaperAccount } from '../api/types';

export function usePaperAccount(enabled: boolean, intervalMs: number) {
  const [account, setAccount] = useState<PaperAccount | null>(null);
  useEffect(() => {
    if (!enabled) {
      setAccount(null);
      return;
    }
    let active = true;
    let timer: number;
    const poll = async () => {
      try {
        const next = await getPaperAccount();
        if (active) setAccount(next);
      } catch { /* 下一次刷新重试 */ }
      if (active) timer = window.setTimeout(poll, intervalMs);
    };
    poll();
    return () => { active = false; window.clearTimeout(timer); };
  }, [enabled, intervalMs]);
  return [enabled ? account : null, setAccount] as const;
}
