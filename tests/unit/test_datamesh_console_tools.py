from unittest.mock import patch

from agent.orchestrator.router import classify_intent_detailed
from tools.datamesh import console_tools as ct


class _Resp:
    def __init__(self, code, body):
        self.status_code, self._b, self.text = code, body, str(body)

    def json(self):
        return self._b


def test_register_success_and_token_header(monkeypatch):
    monkeypatch.setenv("DATAMESH_CONSOLE_TOKEN", "secret")
    with patch.object(ct.httpx, "request", return_value=_Resp(200, {"ok": True, "app": {"id": "x"}})) as req:
        r = ct.register_datamesh_app.invoke({"app_id": "x", "name": "X", "consumes": ["dataproduct-customer-360"]})
    assert r["success"] and r["app"]["id"] == "x"
    assert req.call_args.kwargs["headers"]["X-Console-Token"] == "secret"
    assert req.call_args.kwargs["json"]["consumes"] == ["dataproduct-customer-360"]


def test_register_rejected_returns_error():
    with patch.object(ct.httpx, "request", return_value=_Resp(400, {"ok": False, "error": "未知のトピック: nope"})):
        r = ct.register_datamesh_app.invoke({"app_id": "x", "name": "X", "consumes": ["nope"]})
    assert not r["success"] and "未知のトピック" in r["error"]


def test_connection_error_is_reported():
    with patch.object(ct.httpx, "request", side_effect=RuntimeError("boom")):
        r = ct.remove_datamesh_app.invoke({"app_id": "x"})
    assert not r["success"] and "接続できません" in r["error"]


def test_map_requests_route_to_schema_agent():
    for text in ["Customer UIをマップに追加して", "データメッシュのマップにアプリを反映して"]:
        intent = classify_intent_detailed(text)
        assert "schema" in str(intent).lower(), (text, intent)


def test_get_ops_status_calls_console_and_returns_problems(monkeypatch):
    monkeypatch.setenv("DATAMESH_CONSOLE_TOKEN", "secret")
    body = {"ok": True, "summary": "異常 1 件、注意 0 件", "counts": {"down": 1, "warn": 0},
            "problems": [{"level": "down", "area": "PostgreSQL", "target": "B サイト droneshopdb", "message": "起動していない"}]}
    with patch.object(ct.httpx, "request", return_value=_Resp(200, body)) as req:
        r = ct.get_ops_status.invoke({})
    assert r["success"] and r["problems"][0]["area"] == "PostgreSQL" and r["counts"]["down"] == 1
    assert req.call_args.args[0] == "GET" and req.call_args.args[1].endswith("/api/ops-summary")


def test_get_ops_status_reports_connection_error():
    with patch.object(ct.httpx, "request", side_effect=RuntimeError("boom")):
        r = ct.get_ops_status.invoke({})
    assert not r["success"] and "接続できません" in r["error"]
