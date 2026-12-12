"""OKX WebSocket 客户端：公共/私有频道、登录、心跳、指数退避重连、自动重订阅、代理支持。

私有频道登录签名：base64(hmac_sha256(secret, timestamp + 'GET' + '/users/self/verify'))

代理支持（websockets>=14）：
- 自动检测环境变量 WSS_PROXY / HTTPS_PROXY / https_proxy / all_proxy
- 通过 HTTP CONNECT 隧道穿透 HTTP 代理建立 WSS 连接
- 如需禁用代理：设置 NO_PROXY 包含目标域名，或清空上述环境变量
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import time
from typing import Awaitable, Callable
from urllib.parse import urlparse

from websockets.asyncio.client import connect as ws_connect

from app.exchange.okx_client import OkxClient

log = logging.getLogger("bitvault.okx_ws")


def _proxy_from_env() -> str | None:
    """从环境变量检测代理 URL，优先级：WSS_PROXY > HTTPS_PROXY > https_proxy > all_proxy。"""
    for key in ("WSS_PROXY", "HTTPS_PROXY", "https_proxy", "all_proxy"):
        val = os.environ.get(key)
        if val and val.strip():
            return val.strip()
    return None


def _should_bypass_proxy(ws_url: str) -> bool:
    """检查 NO_PROXY 规则是否匹配 WS 目标主机。"""
    no_proxy = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
    if not no_proxy:
        return False
    host = urlparse(ws_url).hostname or ""
    patterns = [p.strip() for p in no_proxy.split(",") if p.strip()]
    for pat in patterns:
        if host == pat or host.endswith("." + pat) or pat == "*":
            return True
    return False


class OkxWebSocket:
    def __init__(
        self,
        url: str,
        client: OkxClient | None = None,
        on_message: Callable[[dict], Awaitable[None]] | None = None,
        on_status: Callable[[str], None] | None = None,
        name: str = "ws",
    ):
        self.url = url
        self.client = client
        self.on_message = on_message
        self.on_status = on_status
        self.name = name
        self._ws = None
        self._channels: list[dict] = []
        self._tasks: list[asyncio.Task] = []
        self._stopping = False
        self.status = "disconnected"
        self.last_msg_ts = 0.0

    def set_channels(self, channels: list[dict]) -> None:
        """channels: [{"channel":"candle1m","instId":"BTC-USDT"}, ...]"""
        self._channels = channels

    async def force_reconnect(self) -> None:
        """强制重连：关闭当前连接，_run 循环会按新 backoff 重连并重新订阅全部频道。
        用于"连接看似在但业务数据断流"的自愈（如 business candle 通道 300s 无推送）。"""
        if self._ws:
            try:
                await self._ws.close()
            except Exception:
                pass

    async def resubscribe(self, channels: list[dict]) -> None:
        """动态重订阅（标的切换）：退旧订阅、订新订阅。断开时仅更新列表，重连自动生效。"""
        old = self._channels
        self._channels = channels
        if not self._ws or self.status != "connected":
            return
        try:
            if old:
                await self._ws.send(json.dumps({"op": "unsubscribe", "args": old}))
        except Exception as e:
            log.warning("[%s] 退订阅失败: %s", self.name, e)
        try:
            await self._ws.send(json.dumps({"op": "subscribe", "args": channels}))
        except Exception as e:
            log.warning("[%s] 订阅失败: %s", self.name, e)

    async def start(self) -> None:
        self._stopping = False
        self._tasks.append(asyncio.create_task(self._run()))

    async def stop(self) -> None:
        self._stopping = True
        for t in self._tasks:
            t.cancel()
        if self._ws:
            try:
                await self._ws.close()
            except Exception:
                pass
        self.status = "disconnected"

    def _login_payload(self) -> dict | None:
        if not self.client or not self.client.api_key:
            return None
        # 使用与 REST 一致的时间源（含偏移）
        from datetime import datetime, timezone, timedelta
        now = datetime.now(timezone.utc) + timedelta(milliseconds=self.client._time_offset_ms)
        ts = str(int(now.timestamp()))
        prehash = ts + "GET" + "/users/self/verify"
        sign = base64.b64encode(
            hmac.new(self.client.secret.encode(), prehash.encode(), hashlib.sha256).digest()
        ).decode()
        return {
            "op": "login",
            "args": [
                {
                    "apiKey": self.client.api_key,
                    "passphrase": self.client.passphrase,
                    "timestamp": ts,
                    "sign": sign,
                }
            ],
        }

    async def _run(self) -> None:
        backoff = 1.0
        while not self._stopping:
            connected_at = None
            try:
                ws_kwargs: dict = {"ping_interval": None, "max_size": 2**23, "open_timeout": 15}
                proxy = _proxy_from_env()
                if proxy and not _should_bypass_proxy(self.url):
                    ws_kwargs["proxy"] = proxy
                    log.debug("[%s] 使用代理", self.name)
                async with ws_connect(self.url, **ws_kwargs) as ws:
                    self._ws = ws
                    login = self._login_payload()
                    if login:
                        try:
                            await asyncio.wait_for(self._login(ws, login), timeout=10)
                        except Exception:
                            self._set_status("login_failed")
                            raise
                    if self._channels:
                        await ws.send(json.dumps({"op": "subscribe", "args": self._channels}))
                    self.last_msg_ts = time.time()
                    connected_at = time.monotonic()
                    self._set_status("connected")
                    tasks = {
                        asyncio.create_task(self._recv_loop(ws)),
                        asyncio.create_task(self._ping_loop(ws)),
                    }
                    try:
                        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                        for task in done:
                            task.result()
                    finally:
                        for task in tasks:
                            task.cancel()
                        await asyncio.gather(*tasks, return_exceptions=True)
            except asyncio.CancelledError:
                return
            except Exception as e:
                log.warning("[%s] 连接异常: %s", self.name, e)
            finally:
                self._ws = None
            self._set_status("reconnecting")
            # 连接稳定后才重置退避，避免握手成功后立即断开的连接频繁重试。
            if connected_at is not None and time.monotonic() - connected_at >= 60:
                backoff = 1.0
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60.0)

    async def _login(self, ws, payload: dict) -> None:
        await ws.send(json.dumps(payload))
        while True:
            ack = json.loads(await ws.recv())
            event = ack.get("event")
            code = str(ack.get("code", ""))
            # 服务通知可能先于登录回执到达。
            if event == "login" and code == "0":
                return
            if event in ("login", "error"):
                raise ConnectionError(f"OKX WS 登录失败（code={code}）")

    async def _recv_loop(self, ws) -> None:
        async for raw in ws:
            if raw == "pong":
                # P1-4：pong 必须刷新心跳（否则私有频道静默期每 45s 误超时重连）
                self.last_msg_ts = time.time()
                continue
            self.last_msg_ts = time.time()
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            if msg.get("event") in ("subscribe", "unsubscribe", "error"):
                if msg.get("event") == "error":
                    log.error("[%s] 订阅错误: %s", self.name, msg)
                continue
            if self.on_message:
                await self.on_message(msg)

    async def _ping_loop(self, ws) -> None:
        while True:
            await asyncio.sleep(20)
            await ws.send("ping")
            # 心跳超时检测：45s 无任何消息视为断线，抛出异常触发重连
            if time.time() - self.last_msg_ts > 45 and self.last_msg_ts > 0:
                raise ConnectionError("heartbeat timeout")

    def _set_status(self, s: str) -> None:
        if self.status != s:
            self.status = s
            log.info("[%s] 状态 -> %s", self.name, s)
            if self.on_status:
                self.on_status(s)

    async def send(self, payload: dict) -> None:
        if self._ws:
            await self._ws.send(json.dumps(payload))
