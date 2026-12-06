import { useState } from 'react';
import { Button, Card, Input, Space, message } from 'antd';
import { setApiToken, tokenSource, useApiToken } from '../api/client';

export default function AccessTokenSetting() {
  const [value, setValue] = useState('');
  const [busy, setBusy] = useState(false);
  const source = tokenSource();
  const token = useApiToken();
  if (source === 'builtin' && token) return null;

  const save = async () => {
    const token = value.trim();
    if (!token || busy) return;
    setBusy(true);
    try {
      const res = await fetch('/api/paper/account', { headers: { Authorization: `Bearer ${token}` } });
      if (!res.ok) {
        message.error(res.status === 401 ? '访问令牌无效' : '服务暂时无法验证令牌');
        return;
      }
      setApiToken(token);
      setValue('');
      message.success('服务访问令牌已保存');
    } catch {
      message.error('无法连接服务');
    } finally {
      setBusy(false);
    }
  };

  return <Card size="small" title="本机访问令牌" style={{ marginBottom: 16 }}>
    <Space.Compact style={{ width: '100%' }}>
      <Input.Password aria-label="服务访问令牌" autoComplete="off" value={value}
        placeholder={source === 'manual' ? '输入新令牌以更换' : '输入 BitVault 服务访问令牌'}
        onChange={e => setValue(e.target.value)} onPressEnter={save} />
      <Button onClick={save} loading={busy} disabled={!value.trim()}>验证并保存</Button>
    </Space.Compact>
  </Card>;
}
