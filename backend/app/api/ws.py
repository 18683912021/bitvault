"""浏览器 WebSocket 推送：事件总线 → 前端实时数据（tick/bar/depth/trade/order/account/log/risk）。
浏览器使用同源操作会话。原有 API 客户端可继续使用查询参数鉴权。"""
from __future__ import annotations

import asyncio
import hmac
import json
import time

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app import config
from app.api.browser_sessions import same_origin, session_for
from app.core import event_bus

router = APIRouter()

TOPICS = ["tick", "bar", "depth", "trade", "order", "account", "log", "risk", "strategy", "forecast"]


def _ws_verify_token(token: str) -> bool:
    """校验 WebSocket ?token 参数（与 HTTP Bearer Token 同源校验）。"""
    expected = config.API_TOKEN.strip()
    if not expected:
        return False   # fail-closed：未配置令牌时拒绝一切 WS 连接
    return bool(token) and hmac.compare_digest(token.encode(), expected.encode())


@router.websocket("/ws")
async def ws_endpoint(websocket: WebSocket):
    token = websocket.query_params.get("token", "")
    session = session_for(websocket) if not token and same_origin(websocket) else None
    if not (_ws_verify_token(token) or (session and session["role"] == "operator")):
        await websocket.close(code=4001, reason="access denied: invalid or missing token")
        return
    await websocket.accept()
    q = event_bus.subscribe(TOPICS)
    try:
        # 连接即推快照
        s = websocket.app.state.svc
        await websocket.send_text(json.dumps({
            "topic": "snapshot",
            "data": {
                "tickers": s.data.tickers,
                "env": s.env,
                "risk": s.risk.status(s.venue),
            },
        }, ensure_ascii=False, default=str))
        next_check = 0.0
        while True:
            if session and (time.monotonic() >= next_check or time.time() >= session["expires_at"]):
                current = session_for(websocket)
                if not current or current["role"] != "operator":
                    await websocket.close(code=4001)
                    break
                next_check = time.monotonic() + 5
            try:
                topic, data, ts = await asyncio.wait_for(q.get(), 5) if session else await q.get()
            except asyncio.TimeoutError:
                continue
            if session and (time.time() >= session["expires_at"] or
                            (topic in ("order","account","log","risk","strategy") and not session_for(websocket))):
                await websocket.close(code=4001)
                break
            payload = {"topic": topic, "data": data, "ts": ts}
            await websocket.send_text(json.dumps(payload, ensure_ascii=False, default=str))
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        event_bus.unsubscribe(q, TOPICS)
