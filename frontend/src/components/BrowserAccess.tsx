import { useState } from 'react';
import { Button, Card, Input, Select, Space, Typography } from 'antd';
import { approveBrowser, changeSession, isSignedIn, roleLabels, useBrowserSession } from '../api/session';
import type { AccessRole } from '../api/session';

export default function BrowserAccess() {
  const session = useBrowserSession();
  const [code, setCode] = useState('');
  const [role, setRole] = useState<AccessRole>('paper_read');
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState('');
  const signedLabel = isSignedIn(session.role) ? roleLabels[session.role] : null;
  const run = async (action: () => Promise<unknown>) => {
    setBusy(true);
    setNotice('');
    try { await action(); }
    catch (e) { setNotice(e instanceof Error ? e.message : '请求失败，请重试'); }
    finally { setBusy(false); }
  };
  return <Card size="small" title={signedLabel ? '浏览器登录' : '登录 BitVault'} style={{ marginBottom: 16 }}>
    <Space direction="vertical" style={{ width: '100%' }}>
      {session.role === 'loading' ? '正在检查登录状态…' : signedLabel ? <>
        <span>已登录 · {signedLabel}</span>
        {session.role === 'paper_read' && <span>切换标的、杠杆和启停自动驾驶需要模拟盘驾驶权限。</span>}
        <Button size="small" disabled={busy} onClick={() => run(() => changeSession('logout'))}>退出登录</Button>
        {session.role === 'operator' && <>
          <Typography.Text strong>授权其他浏览器</Typography.Text>
          <Input aria-label="待授权浏览器编号" placeholder="另一台设备显示的编号" value={code}
            maxLength={11} onChange={e => setCode(e.target.value.toUpperCase())} />
          <Select aria-label="浏览器权限" value={role} onChange={setRole}
            options={[{ value: 'paper_read', label: '仅查看模拟盘' }, { value: 'paper_control', label: '模拟盘驾驶（标的、杠杆与启停）' }, { value: 'operator', label: '交易与管理（含实盘操作）' }]} />
          <Button disabled={busy || !/^[A-F0-9]{5}-?[A-F0-9]{5}$/.test(code.trim())} onClick={() => run(async () => {
            await approveBrowser(code, role);
            setCode(''); setRole('paper_read'); setNotice('已授权该浏览器');
          })}>确认授权</Button>
        </>}
      </> : session.role === 'pending' ? <>
        <span>在已登录的管理设备打开「设置 → 授权其他浏览器」，确认下方编号。编号五分钟内有效。</span>
        <Typography.Text strong style={{ fontSize: 21, letterSpacing: 2 }}>
          {session.code?.slice(0, 5)}-{session.code?.slice(5)}
        </Typography.Text>
        <Button size="small" disabled={busy} onClick={() => run(() => changeSession('logout'))}>取消登录</Button>
      </> : <>
        <span>登录后可查看获授权的账户。首次登录由已登录的管理设备或服务器管理员确认。</span>
        <Button type="primary" loading={busy} onClick={() => run(() => changeSession('pair'))}>登录此浏览器</Button>
      </>}
      {notice && <span role="status">{notice}</span>}
    </Space>
  </Card>;
}
