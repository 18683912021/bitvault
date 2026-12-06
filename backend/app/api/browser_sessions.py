"""First-party browser sessions shared by the desktop and mobile interfaces."""
from __future__ import annotations

import hashlib
import hmac
import secrets
import sqlite3
import time
from typing import Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel
from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse

from app import config, db

router = APIRouter(prefix="/api/browser")
COOKIE = "__Host-bv_session"
PAIR_SECONDS = 300
SESSION_SECONDS = 7 * 86400
ROLES = ("paper_read", "paper_control", "operator")
# Fields the paper driving interface can change. Other settings belong to the owner.
PAPER_DRIVING_FIELDS = {
    "/api/instrument": {"inst_id"},
    "/api/brain/config": {"mode", "leverage", "period"},
    "/api/brain/autopilot/start": set(),
    "/api/brain/autopilot/stop": set(),
}


def _digest(value: str) -> str:
    return hmac.new(config.API_TOKEN.strip().encode(), value.encode(), hashlib.sha256).hexdigest()


def session_for(conn: HTTPConnection) -> dict | None:
    raw = conn.cookies.get(COOKIE, "")
    if len(raw) != 43 or not config.API_TOKEN.strip():
        return None
    return db.query_one("SELECT role,code,expires_at FROM browser_sessions WHERE id=? AND expires_at>?",
                        (_digest(raw), int(time.time())))


def same_origin(conn: HTTPConnection) -> bool:
    origin = conn.headers.get("origin", "")
    try:
        parsed = urlsplit(origin)
        if parsed.scheme not in ("https", "http") or parsed.path or parsed.query or parsed.fragment:
            return False
        if parsed.netloc == conn.headers.get("host") and parsed.scheme == "https":
            return True
        # Vite's local dev proxy rewrites Host to the loopback upstream.
        loopback = ("localhost", "127.0.0.1", "::1")
        return (conn.url.hostname in loopback and parsed.hostname in loopback and
                (parsed.netloc == conn.headers.get("host") or origin in config.ALLOWED_ORIGINS))
    except ValueError:
        return False


def browser_write(conn: HTTPConnection) -> bool:
    return conn.headers.get("x-bitvault-browser") == "1" and same_origin(conn)


def paper_read_allowed(request: Request) -> bool:
    if request.method != "GET":
        return False
    path = request.url.path
    if path in ("/api/paper/account", "/api/paper/forward-validation"):
        return True
    return (path in ("/api/orders", "/api/trades", "/api/roundtrips") and
            request.query_params.getlist("venue") == ["paper"])


def _reply(session: dict | None = None, raw: str | None = None) -> JSONResponse:
    result = {"role": "guest"} if not session else {
        "role": session["role"], "expires_at": session["expires_at"]}
    if session and session["role"] == "pending":
        result["code"] = session["code"]
    response = JSONResponse(result, headers={"Cache-Control": "no-store"})
    if raw:
        response.set_cookie(COOKIE, raw, max_age=SESSION_SECONDS, httponly=True, secure=True,
                            samesite="strict", path="/")
    return response


def _require_browser(request: Request) -> None:
    if not browser_write(request):
        raise HTTPException(403, "请从本站发起登录")
    if not config.API_TOKEN.strip():
        raise HTTPException(503, "服务器尚未启用登录")


@router.get("/session")
def status(request: Request):
    return _reply(session_for(request))


@router.post("/pair")
def start_pair(request: Request):
    _require_browser(request)
    current = session_for(request)
    if current:
        return _reply(current)
    now = int(time.time())
    db.execute_count("DELETE FROM browser_sessions WHERE expires_at<=?", (now,))
    requester = _digest("client:" + (request.client.host if request.client else "unknown"))
    raw = secrets.token_urlsafe(32)
    expires = now + PAIR_SECONDS
    for _ in range(3):
        code = secrets.token_hex(5).upper()
        try:
            inserted = db.execute_count(
                "INSERT INTO browser_sessions(id,role,code,expires_at,requester)"
                " SELECT ?, 'pending', ?, ?, ? WHERE"
                " (SELECT COUNT(*) FROM browser_sessions WHERE role='pending' AND requester=?)<10 AND"
                " (SELECT COUNT(*) FROM browser_sessions WHERE role='pending')<1000",
                (_digest(raw), code, expires, requester, requester))
        except sqlite3.IntegrityError:
            continue
        if not inserted:
            raise HTTPException(429, "待确认的浏览器过多，请稍后再试")
        return _reply({"role": "pending", "expires_at": expires, "code": code}, raw)
    raise HTTPException(503, "请重新申请登录")


@router.post("/migrate")
def migrate(request: Request):
    """Only an already valid API credential can bootstrap an operator browser."""
    _require_browser(request)
    auth = request.headers.get("authorization", "")
    if not auth.startswith("Bearer ") or not hmac.compare_digest(
            auth[7:].strip().encode(), config.API_TOKEN.strip().encode()):
        raise HTTPException(401, "访问令牌无效")
    now = int(time.time())
    raw = secrets.token_urlsafe(32)
    expires = now + SESSION_SECONDS
    db.execute_count("DELETE FROM browser_sessions WHERE expires_at<=?", (now,))
    db.execute("INSERT INTO browser_sessions(id,role,expires_at) VALUES(?,'operator',?)",
               (_digest(raw), expires))
    old = request.cookies.get(COOKIE)
    if old:
        db.execute_count("DELETE FROM browser_sessions WHERE id=?", (_digest(old),))
    return _reply({"role": "operator", "expires_at": expires}, raw)


class Approval(BaseModel):
    code: str
    role: Literal["paper_read", "paper_control", "operator"] = "paper_read"


def approve_code(code: str, role: str) -> bool:
    if role not in ROLES:
        return False
    now = int(time.time())
    return db.execute_count(
        "UPDATE browser_sessions SET role=?, code=NULL, requester=NULL, expires_at=?"
        " WHERE role='pending' AND code=? AND expires_at>?",
        (role, now + SESSION_SECONDS, code.replace("-", "").strip().upper(), now)) == 1


@router.post("/approve")
def approve(body: Approval):
    # auth_middleware restricts this route to an authenticated operator.
    if not approve_code(body.code, body.role):
        raise HTTPException(400, "浏览器编号无效、已使用或已过期")
    return {"ok": True}


@router.post("/logout")
def logout(request: Request):
    _require_browser(request)
    raw = request.cookies.get(COOKIE)
    if raw:
        db.execute_count("DELETE FROM browser_sessions WHERE id=?", (_digest(raw),))
    response = _reply()
    response.delete_cookie(COOKIE, path="/", httponly=True, secure=True, samesite="strict")
    return response


if __name__ == "__main__":
    import argparse
    from pathlib import Path

    parser = argparse.ArgumentParser(description="确认浏览器屏幕上显示的一次性登录编号")
    parser.add_argument("code")
    parser.add_argument("--role", choices=ROLES, default="paper_read")
    args = parser.parse_args()
    if not Path(config.DB_PATH).is_file():
        parser.exit(1, "找不到运行中的 BitVault 数据库\n")
    db.init()
    if not approve_code(args.code, args.role):
        parser.exit(1, "编号无效、已使用或已过期\n")
    print("已确认浏览器登录", args.role)
