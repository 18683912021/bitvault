import { useEffect } from 'react';
import type { WsMessage, WsSnapshot } from '../api/types';
import { sessionExpired, useBrowserSession } from '../api/session';
import { useAppStore } from '../store/useAppStore';
import { useMarketStore } from '../store/useMarketStore';
import { useAccountStore } from '../store/useAccountStore';
import { useOrderStore } from '../store/useOrderStore';
import { useStrategyStore } from '../store/useStrategyStore';

// 单条 /ws 连接：连接即收 snapshot，随后按 topic 分发到各 store；断线指数退避重连。
export function useBitVaultWS(enabled: boolean) {
  useEffect(() => {
    if (!enabled) return;
    let stopped = false;
    let delay = 1000;
    let retry: number | undefined;
    let socket: WebSocket;
    const connect = () => {
      if (stopped) return;
      const proto = location.protocol === 'https:' ? 'wss' : 'ws';
      const ws = new WebSocket(`${proto}://${location.host}/ws`);
      socket = ws;

      ws.onopen = () => {
        if (stopped) return;
        delay = 1000;
        useAppStore.getState().setWsConnected(true);
      };

      ws.onmessage = (ev) => {
        if (stopped || useBrowserSession.getState().role !== 'operator') return;
        try {
          const msg: WsMessage = JSON.parse(ev.data);
          route(msg);
        } catch {
          /* ignore */
        }
      };

      ws.onclose = (ev) => {
        if (stopped) return;
        useAppStore.getState().setWsConnected(false);
        if (ev.code === 4001) {
          sessionExpired();
          return;
        }
        retry = window.setTimeout(connect, delay);
        delay = Math.min(delay * 2, 30000);
      };

      ws.onerror = () => {
        try { ws.close(); } catch { /* ignore */ }
      };
    };
    connect();
    return () => {
      stopped = true;
      window.clearTimeout(retry);
      socket.close();
      useAppStore.getState().setWsConnected(false);
    };
  }, [enabled]);
}

function route(msg: WsMessage) {
  const { topic, data } = msg;
  switch (topic) {
    case 'snapshot': {
      const s = data as WsSnapshot;
      useMarketStore.getState().setTickers(s.tickers || {});
      if (s.env) useAppStore.getState().setEnv(s.env);
      if (s.risk) useAppStore.getState().setRisk(s.risk);
      break;
    }
    case 'tick':
      useMarketStore.getState().upsertTicker(data);
      break;
    case 'bar':
      useMarketStore.getState().pushBar(data);
      break;
    case 'depth':
      useMarketStore.getState().setDepth(data);
      break;
    case 'trade':
      useMarketStore.getState().pushTrade(data);
      break;
    case 'forecast':
      useMarketStore.getState().setForecast(data);
      break;
    case 'order':
      useOrderStore.getState().upsertOrder(data);
      break;
    case 'account':
      useAccountStore.getState().setAccount(data);
      break;
    case 'log':
      useStrategyStore.getState().appendLog(data);
      break;
    case 'risk':
      useAppStore.getState().handleRiskEvent(data);
      break;
    case 'strategy':
      useStrategyStore.getState().handleStrategyEvent(data);
      break;
  }
}
