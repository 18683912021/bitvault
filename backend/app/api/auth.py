"""本机与受信网络浏览器访问，脚本使用 Bearer Token，高风险操作校验 confirm。"""
from __future__ import annotations

import hmac
from urllib.parse import urlsplit

from fastapi import Request, Response
from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse

from app import config

PUBLIC_GET = {
    "/api/status",
    "/api/health",
    "/api/brain/status",
    "/api/brain/history",
    "/api/venue",
    "/api/instrument",
}
LOOPBACK = {"localhost", "127.0.0.1", "::1"}

# 高风险写操作 → 必须 confirm=true（请求体 JSON 中）
HIGH_RISK_PATHS = (
    "/api/order/place",
    "/api/order/cancel",
    "/api/account/close-position",
    "/api/risk/kill-switch",
    "/api/risk/rules",
    "/api/brain/config",
    "/api/brain/autopilot/",
    "/api/venue",
    "/api/instrument",
    "/api/strategies/instances",
    "/api/market/download-history",
)


def is_public_get(request_path: str, method: str) -> bool:
    return method == "GET" and (request_path in PUBLIC_GET or request_path.startswith("/api/market/"))


def browser_can_operate(connection: HTTPConnection) -> bool:
    """使用 Uvicorn 从可信反代取得的地址，勿直接读取客户端的转发头。"""
    if not connection.client:
        return False
    origin = connection.headers.get("origin")
    websocket = connection.scope["type"] == "websocket"
    if not websocket and connection.headers.get("x-bitvault-browser") != "1":
        return False
    if not origin and (websocket or connection.scope["method"] not in ("GET", "HEAD")):
        return False

    scheme = {"ws": "http", "wss": "https"}.get(connection.url.scheme, connection.url.scheme)
    host_origin = f"{scheme}://{connection.headers.get('host', '')}"
    peer = connection.client.host
    if config.BROWSER_ORIGIN:
        return (scheme == "https" and host_origin == config.BROWSER_ORIGIN and
                peer in config.BROWSER_CLIENT_IPS and origin in (None, host_origin))

    if (peer not in LOOPBACK or connection.url.hostname not in LOOPBACK or
            "x-forwarded-for" in connection.headers or "forwarded" in connection.headers):
        return False
    if origin in (None, host_origin):
        return True
    return origin in config.ALLOWED_ORIGINS and urlsplit(origin).hostname in LOOPBACK


def valid_api_token(token: str) -> bool:
    expected = config.API_TOKEN.strip()
    return bool(expected and token) and hmac.compare_digest(token.encode(), expected.encode())


def _check_token(request: Request) -> Response | None:
    """返回 None=通过；否则返回 401 响应。"""
    auth = request.headers.get("authorization", "")
    if auth:
        if auth.startswith("Bearer ") and valid_api_token(auth[7:].strip()):
            return None
        return JSONResponse(status_code=401, content={"detail": "访问令牌无效"})
    if browser_can_operate(request):
        return None
    return JSONResponse(status_code=401, content={"detail": "当前访问来源无操作权限"})


async def check_confirm(request: Request) -> Response | None:
    """高风险 POST：请求体 JSON 中 confirm===true（布尔真值），或 query ?confirm=true
    （无 body 端点如 kill-switch），否则 400。"""
    if str(request.query_params.get("confirm", "")).lower() == "true":
        return None
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict) or body.get("confirm") is not True:
        return JSONResponse(status_code=400,
                            content={"detail": "高风险操作需要 confirm=true（防误操作）"})
    return None


async def auth_middleware(request: Request, call_next):
    path = request.url.path
    if not path.startswith("/api/"):
        return await call_next(request)

    public_read = is_public_get(path, request.method)
    response = None if public_read else _check_token(request)
    if response is None and request.method in ("POST", "PUT", "PATCH", "DELETE"):
        if any(path.startswith(p) for p in HIGH_RISK_PATHS):
            response = await check_confirm(request)
    if response is None:
        response = await call_next(request)
    if not public_read or path == "/api/status":
        response.headers["Cache-Control"] = "private, no-store"
    return response
