"""向本机、受信网络的浏览器和已授权脚本推送事件。"""
from __future__ import annotations

import json

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.api.auth import browser_can_operate, valid_api_token
from app.core import event_bus

router = APIRouter()

TOPICS = ["tick", "bar", "depth", "trade", "order", "account", "log", "risk", "strategy", "forecast"]


@router.websocket("/ws")
async def ws_endpoint(websocket: WebSocket):
    token = websocket.query_params.get("token", "")
    allowed = valid_api_token(token) if token else browser_can_operate(websocket)
    if not allowed:
        await websocket.close(code=4001, reason="access denied")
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
        while True:
            topic, data, ts = await q.get()
            payload = {"topic": topic, "data": data, "ts": ts}
            await websocket.send_text(json.dumps(payload, ensure_ascii=False, default=str))
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        event_bus.unsubscribe(q, TOPICS)
