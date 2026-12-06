import { useEffect } from 'react';
import { Outlet, useLocation, useNavigate } from 'react-router-dom';
import { Layout, Menu, Badge, Space, Typography, Button, theme } from 'antd';
import {
  DashboardOutlined, WalletOutlined,
  UnorderedListOutlined, SafetyCertificateOutlined,
  SettingOutlined, BellOutlined, WifiOutlined, DisconnectOutlined, LineChartOutlined,
  ExperimentOutlined, RobotOutlined,
} from '@ant-design/icons';
import KillSwitch from '../components/KillSwitch';
import HeaderControl from '../components/HeaderControl';
import { useIsMobile } from '../useIsMobile';
import MobileLayout from '../mobile/MobileLayout';
import { useAppStore } from '../store/useAppStore';
import { useBitVaultWS } from '../ws/useBitVaultWS';
import { getStatus, getNotifications, getTicker } from '../api/endpoints';
import { canControlDriving, canViewAccount, isSignedIn, roleLabels, useBrowserSession, useSessionSync } from '../api/session';
import BrowserAccess from '../components/BrowserAccess';
import { useMarketStore } from '../store/useMarketStore';
import { fmtTime } from '../utils/format';

const { Header, Sider, Content } = Layout;

const NAV = [
  { key: '/', label: '总览', icon: <DashboardOutlined /> },
  { key: '/market', label: '行情', icon: <LineChartOutlined /> },
  { key: '/account', label: '账户资产', icon: <WalletOutlined /> },
  { key: '/orders', label: '订单管理', icon: <UnorderedListOutlined /> },
  { key: '/risk', label: '风控中心', icon: <SafetyCertificateOutlined /> },
  { key: '/strategies', label: '策略实例', icon: <RobotOutlined />, admin: true },
  { key: '/backtest', label: '回测中心', icon: <ExperimentOutlined />, admin: true },
  { key: '/notifications', label: '通知中心', icon: <BellOutlined />, admin: true },
  { key: '/settings', label: '系统设置', icon: <SettingOutlined /> },
];

export default function MainLayout() {
  const nav = useNavigate();
  const loc = useLocation();
  const { token } = theme.useToken();
  const wsConnected = useAppStore((s) => s.wsConnected);
  const unread = useAppStore((s) => s.unread);
  const setEnv = useAppStore((s) => s.setEnv);
  const setHasKey = useAppStore((s) => s.setHasKey);
  const setRisk = useAppStore((s) => s.setRisk);
  const setVenue = useAppStore((s) => s.setVenue);
  const setInstId = useAppStore((s) => s.setInstId);
  const setNotifications = useAppStore((s) => s.setNotifications);
  const isMobile = useIsMobile();
  useSessionSync();
  const role = useBrowserSession(s => s.role);
  const canOperate = role === 'operator';
  const instId = useAppStore(s => s.instId);
  const venue = useAppStore(s => s.venue);
  const canDrive = canControlDriving(role, venue);
  useBitVaultWS(canOperate);

  useEffect(() => {
    if (wsConnected) return;
    let active = true;
    let timer: number;
    const poll = async () => {
      try {
        const tick = await getTicker(instId);
        if (active && tick.instId === instId) useMarketStore.getState().upsertTicker(tick);
      } catch { /* 下一次刷新重试 */ }
      if (active) timer = window.setTimeout(poll, 5000);
    };
    poll();
    return () => { active = false; window.clearTimeout(timer); };
  }, [instId, wsConnected]);

  // 初始拉一次状态 + 通知（WS 连接后会增量更新）
  // 注意：必须放在移动端分支之前执行——H5 依赖这里同步 hasKey/venue/inst_id，
  // 否则手机上"实盘"永远未连接而无法切换。
  useEffect(() => {
    const poll = async () => {
      try {
        const st = await getStatus();
        setEnv(st.env);
        setHasKey(st.has_key);
        setRisk(st.risk);
        if (st.venue) setVenue(st.venue);   // 同步后端系统级模式（paper/okx）
        if (st.inst_id) setInstId(st.inst_id);   // 同步驾驶标的（币种+合约/现货）
      } catch { /* ignore */ }
    };
    poll();
    const t = setInterval(poll, 10000);
    return () => clearInterval(t);
  }, [setEnv, setHasKey, setRisk, setVenue, setInstId]);

  useEffect(() => {
    if (!canOperate) {
      setNotifications([]);
      return;
    }
    let active = true;
    const poll = async () => {
      try {
        const ns = await getNotifications(50);
        if (active && useBrowserSession.getState().role === 'operator') setNotifications(ns);
      } catch { /* 表单负责恢复失效令牌 */ }
    };
    poll();
    const t = window.setInterval(poll, 10000);
    return () => { active = false; window.clearInterval(t); };
  }, [canOperate, setNotifications]);

  // 移动端（H5）：独立信息架构与交互层（顶部驾驶条 + 底部 TabBar），PC 布局不受影响。
  if (isMobile) {
    return <MobileLayout />;
  }

  const publicPage = ['/', '/market'].includes(loc.pathname);
  const paperPage = canViewAccount(role, venue) && ['/orders', '/account', '/risk'].includes(loc.pathname);
  const showPage = publicPage || canOperate || paperPage;
  // 顶部保持中性简洁：自动驾驶跟随系统级模式（顶栏 Switch + 彩色徽章 + 模式切换）

  return (
    <Layout style={{ minHeight: '100vh' }}>
      <Sider
        breakpoint="lg"
        collapsedWidth={0}
        width={208}
        style={{ background: '#001529' }}
      >
        <div
          style={{
            height: 56,
            color: '#fff',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            fontWeight: 700,
            fontSize: 18,
            letterSpacing: 1,
          }}
        >
          BitVault
        </div>
        <Menu
          theme="dark"
          mode="inline"
          selectedKeys={[loc.pathname]}
          items={NAV.filter(item => !item.admin || canOperate).map(({ key, label, icon }) => ({ key, label, icon }))}
          onClick={({ key }) => nav(key)}
        />
        <div style={{ padding: '8px 16px', color: '#888', fontSize: 11 }}>
          BTC 量化交易操作系统
          <br />
          © 2026 BitVault
        </div>
      </Sider>
      <Layout>
        <Header
          style={{
            position: 'sticky',
            top: 0,
            zIndex: 100,
            background: token.colorBgContainer,
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            padding: '0 20px',
            height: 52,
            lineHeight: '52px',
            boxShadow: '0 2px 8px rgba(0,0,0,0.08)',
          }}
        >
          <Space size="middle">
            <Typography.Text strong>BitVault</Typography.Text>
            <Typography.Text type="secondary">
              {wsConnected ? (
                <><WifiOutlined /> 已连接</>
              ) : (
                <><DisconnectOutlined /> {canOperate ? '连接中…' : isSignedIn(role) ? roleLabels[role] : '公开浏览'}</>
              )}
            </Typography.Text>
          </Space>
          <Space size="middle">
            {canDrive && <HeaderControl canSwitchVenue={canOperate} />}
            {canOperate ? <>
            <Badge
              count={unread}
              size="small"
              offset={[-4, 4]}
              style={{ display: unread ? 'inline' : 'none' }}
            >
              <BellOutlined
                style={{ fontSize: 18, color: token.colorText }}
                onClick={() => nav('/notifications')}
              />
            </Badge>
            <KillSwitch />
            </> : <Button onClick={() => nav('/settings')}>{isSignedIn(role) ? '登录设置' : '登录账户'}</Button>}
          </Space>
        </Header>
        <Content style={{ margin: 16, padding: 16, background: token.colorBgContainer, borderRadius: 8, minHeight: 'auto' }}>
          {showPage ? <Outlet key={role} /> : <BrowserAccess />}
        </Content>
        <Layout.Footer style={{ textAlign: 'center', color: '#999', fontSize: 12 }}>
          BitVault · BTC 量化交易操作系统 · {fmtTime(Date.now())}
        </Layout.Footer>
      </Layout>
    </Layout>
  );
}
