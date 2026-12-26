"""MCP の呼び出しの監査ログ。

Gateway (Connectivity Link) が認証した利用者を x-auth-sub / x-auth-username ヘッダーで渡す。
ここでは 1 回の呼び出しを 1 行の JSON にして、標準出力に出す。引数やトークンは残さない。
Gateway で拒否された呼び出し (401 / 403) はここに届かないので、Gateway のアクセスログを見る。
"""

import json
import sys
from datetime import datetime, timezone

# 本文からツール名を読むのは、この大きさまで
_MAX_BODY = 65536


def _rpc(body: bytes) -> tuple[str, str]:
    """JSON-RPC の本文から (メソッド, ツール名) を読む。読めなければ空。"""
    try:
        message = json.loads(body)
        method = str(message.get("method", ""))
        tool = str(message.get("params", {}).get("name", "")) if method == "tools/call" else ""
        return method, tool
    except (ValueError, AttributeError):
        return "", ""


class AuditLog:
    """ASGI ミドルウェア。/healthz 以外の HTTP の呼び出しを記録する。"""

    def __init__(self, app, out=None):
        self.app = app
        self.out = out

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("path") == "/healthz":
            await self.app(scope, receive, send)
            return

        headers = {k.decode("latin-1").lower(): v.decode("utf-8", "replace") for k, v in scope.get("headers", [])}
        body = bytearray()
        status = 0

        async def receive_and_keep():
            message = await receive()
            if message["type"] == "http.request" and len(body) < _MAX_BODY:
                body.extend(message.get("body", b"")[: _MAX_BODY - len(body)])
            return message

        async def send_and_keep(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive_and_keep, send_and_keep)
        finally:
            method, tool = _rpc(bytes(body))
            line = {
                "event": "mcp_audit",
                "time": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                "sub": headers.get("x-auth-sub", ""),
                "user": headers.get("x-auth-username", ""),
                "request_id": headers.get("x-request-id", ""),
                "method": scope.get("method", ""),
                "path": scope.get("path", ""),
                "rpc": method,
                "tool": tool,
                "status": status,
            }
            print(json.dumps(line, ensure_ascii=False), file=self.out or sys.stdout, flush=True)
