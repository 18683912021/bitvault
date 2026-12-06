import { useState } from 'react';
import { App, Select } from 'antd';
import { updateBrainConfig } from '../api/endpoints';

export default function PaperLeverageSelect({ value, cap, refresh }: {
  value: number; cap: number; refresh: () => Promise<void>;
}) {
  const { modal } = App.useApp();
  const [saving, setSaving] = useState(false);
  const choose = (leverage: number) => {
    modal.confirm({
      title: `将模拟盘杠杆从 ${value}x 改为 ${leverage}x？`,
      content: '新倍数用于后续开仓，已有持仓沿用开仓时的倍数。',
      okText: '确认修改', cancelText: '取消',
      onOk: async () => {
        setSaving(true);
        try {
          await updateBrainConfig({ leverage }, 'paper');
          await refresh();
        } finally { setSaving(false); }
      },
    });
  };
  return <Select aria-label="模拟盘杠杆倍数" size="small" value={value} loading={saving} disabled={saving}
    style={{ minWidth: 72 }} onChange={choose}
    options={Array.from({ length: cap }, (_, i) => ({ value: i + 1, label: `${i + 1}x` }))} />;
}
