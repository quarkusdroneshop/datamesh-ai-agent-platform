import asyncio
import importlib.util
import io
import json
from pathlib import Path

spec = importlib.util.spec_from_file_location("mcp_audit", Path(__file__).parents[2] / "mcp-server" / "audit.py")
audit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audit)


def call(path, body=b"", headers=(), status=200):
    out = io.StringIO()
    received = []

    async def app(scope, receive, send):
        received.append((await receive())["body"])
        await send({"type": "http.response.start", "status": status, "headers": []})

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        pass

    scope = {"type": "http", "method": "POST", "path": path, "headers": list(headers)}
    asyncio.run(audit.AuditLog(app, out)(scope, receive, send))
    assert received == [body]  # 本文はそのまま渡る
    return out.getvalue()


def test_tool_call_records_who_and_what_without_arguments():
    body = json.dumps({"method": "tools/call", "params": {"name": "get_topic_sample_data_tool",
                                                          "arguments": {"topic_fqn": "secret-topic"}}}).encode()
    text = call("/mcp", body, [(b"x-auth-sub", b"u-1"), (b"x-auth-username", b"alice"),
                               (b"authorization", b"Bearer abc.def")])
    line = json.loads(text)
    assert (line["sub"], line["user"], line["tool"], line["status"]) == ("u-1", "alice", "get_topic_sample_data_tool", 200)
    assert "secret-topic" not in text and "abc.def" not in text


def test_healthz_is_not_recorded():
    assert call("/healthz") == ""


def test_unreadable_body_is_still_recorded():
    line = json.loads(call("/mcp", b"not json", status=400))
    assert (line["rpc"], line["tool"], line["status"]) == ("", "", 400)
