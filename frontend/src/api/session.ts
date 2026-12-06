import { useEffect } from 'react';
import { create } from 'zustand';
import { useAccountStore } from '../store/useAccountStore';
import { useAppStore } from '../store/useAppStore';
import { useOrderStore } from '../store/useOrderStore';
import { useStrategyStore } from '../store/useStrategyStore';

export type AccessRole = 'paper_read' | 'paper_control' | 'operator';
export type BrowserRole = 'loading' | 'guest' | 'pending' | AccessRole;
export const roleLabels: Record<AccessRole, string> = {
  paper_read: '模拟盘只读', paper_control: '模拟盘驾驶', operator: '交易与管理',
};
export function isSignedIn(role: BrowserRole): role is AccessRole {
  return role === 'paper_read' || role === 'paper_control' || role === 'operator';
}
export function canControlDriving(role: BrowserRole, venue: string): boolean {
  return role === 'operator' || (role === 'paper_control' && venue === 'paper');
}
export function canViewAccount(role: BrowserRole, venue: string): boolean {
  return role === 'operator' || (venue === 'paper' && isSignedIn(role));
}
interface BrowserSession { role: BrowserRole; expires_at?: number; code?: string }
export const useBrowserSession = create<BrowserSession>(() => ({ role: 'loading' }));
const CHANGE = 'bv_session_changed';
const LEGACY = 'bv_api_token';
let generation = 0;
let refreshing: Promise<void> | null = null;
let triedRuntimeToken = false;

async function sessionRequest<T>(path: string, options: RequestInit = {}): Promise<T> {
  const res = await fetch('/api/browser/' + path, {
    credentials: 'same-origin', cache: 'no-store', ...options,
    headers: { 'X-BitVault-Browser': '1', ...options.headers },
  });
  if (!res.ok) {
    const error = await res.json().catch(() => ({}));
    throw Object.assign(new Error(error.detail || '无法连接登录服务'), { status: res.status });
  }
  return res.json();
}

function publish(session: BrowserSession) {
  const previous = useBrowserSession.getState().role;
  if (isSignedIn(previous) && previous !== session.role) {
    useAccountStore.setState(useAccountStore.getInitialState());
    useOrderStore.setState(useOrderStore.getInitialState());
    useStrategyStore.setState(useStrategyStore.getInitialState());
    useAppStore.getState().setNotifications([]);
  }
  useBrowserSession.setState(session, true);
}

export function refreshSession() {
  if (refreshing) return refreshing;
  const revision = generation;
  refreshing = (async () => {
    let result = await sessionRequest<BrowserSession>('session');
    const runtime = window as Window & { __BV_TOKEN__?: string };
    const legacy = localStorage.getItem(LEGACY) || (!triedRuntimeToken && runtime.__BV_TOKEN__);
    if (legacy && revision === generation) {
      if (result.role !== 'operator' && /^[\x21-\x7e]+$/.test(legacy)) {
        try {
          result = await sessionRequest<BrowserSession>('migrate', {
            method: 'POST', headers: { Authorization: 'Bearer ' + legacy },
          });
        } catch (err) {
          if ((err as { status?: number }).status !== 401) throw err;
        }
      }
      localStorage.removeItem(LEGACY);
      triedRuntimeToken = true;
      delete runtime.__BV_TOKEN__;
    }
    if (revision === generation) publish(result);
  })().catch(() => {
    if (revision === generation && useBrowserSession.getState().role === 'loading') publish({ role: 'guest' });
  }).finally(() => { refreshing = null; });
  return refreshing;
}

export function sessionExpired() {
  generation++;
  publish({ role: 'guest' });
  void refreshSession();
}

export async function changeSession(action: 'pair' | 'logout') {
  const revision = ++generation;
  const result = await sessionRequest<BrowserSession>(action, { method: 'POST' });
  if (revision === generation) publish(result);
  localStorage.setItem(CHANGE, String(Date.now()));
}

export function approveBrowser(code: string, role: AccessRole) {
  return sessionRequest('approve', { method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ code, role }) });
}

export function useSessionSync() {
  const pending = useBrowserSession(s => s.role === 'pending');
  useEffect(() => {
    const refresh = () => { void refreshSession(); };
    const storage = (e: StorageEvent) => { if (e.key === CHANGE || e.key === LEGACY) refresh(); };
    refresh();
    const timer = window.setInterval(refresh, pending ? 2000 : 60000);
    window.addEventListener('focus', refresh);
    window.addEventListener('storage', storage);
    return () => {
      window.clearInterval(timer);
      window.removeEventListener('focus', refresh);
      window.removeEventListener('storage', storage);
    };
  }, [pending]);
}

export function canRequest(method: string, path: string, venue?: string): boolean {
  const role = useBrowserSession.getState().role;
  if (role === 'operator') return true;
  if (method === 'POST' && canControlDriving(role, useAppStore.getState().venue)) {
    return ['/instrument', '/brain/config', '/brain/autopilot/start', '/brain/autopilot/stop'].includes(path);
  }
  if (method !== 'GET') return false;
  if (path.startsWith('/market/') || ['/status','/health','/instrument','/venue','/brain/status','/brain/history'].includes(path)) return true;
  return isSignedIn(role) && (['/paper/account','/paper/forward-validation'].includes(path) ||
    (venue === 'paper' && ['/orders','/trades','/roundtrips'].includes(path)));
}
