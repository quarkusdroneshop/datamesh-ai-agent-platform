"""Validation Tool (受け入れ確認の計画・HTTP の観測・Avro 後方互換) の単体テスト。"""
import importlib
import json
from pathlib import Path

import pytest
import yaml

V = importlib.import_module("tools.validation.validation_tools")


# ─── 受け入れ確認の計画 ──────────────────────────────────────────────────────

def _spec(**over):
    s = {
        "feature": "reward-point-grant",
        "contracts": {"events": "なし", "apis": "GET /rewards/{customerId} を追加"},
        "acceptance_examples": [{"given": "残高0", "when": "1000円の注文", "then": "残高10"}],
        "postconditions": [{"id": "POST-1", "text": "残高が増える"}, {"id": "POST-2", "text": "冪等"}],
    }
    s.update(over)
    return s


def test_plan_lists_examples_and_postconditions():
    p = V.build_validation_plan(_spec())
    ids = [c["id"] for c in p["checks"]]
    assert ids == ["AC-1", "POST-1", "POST-2"]
    assert p["observable_endpoints"] == ["/rewards/{customerId}"]
    assert p["notes"] == []


def test_plan_marks_actions():
    p = V.build_validation_plan(_spec())
    by = {c["id"]: c for c in p["checks"]}
    assert by["AC-1"]["needs_action"] is True and by["POST-1"]["needs_action"] is False


def test_plan_warns_when_nothing_observable():
    p = V.build_validation_plan(_spec(contracts={"apis": "なし"}))
    assert p["observable_endpoints"] == [] and p["notes"]


def test_plan_non_mapping():
    assert V.build_validation_plan("x")["notes"]


def test_plan_tool_reads_file(monkeypatch, tmp_path):
    monkeypatch.setattr(V, "_resolve_safe", lambda p: (True, Path(p)))
    f = tmp_path / "s.yaml"
    f.write_text(yaml.safe_dump(_spec(), allow_unicode=True), encoding="utf-8")
    r = V.plan_acceptance_checks.invoke({"spec_path": str(f)})
    assert r["success"] and len(r["checks"]) == 3
    monkeypatch.setattr(V, "_resolve_safe", lambda p: (False, Path(p)))
    assert V.plan_acceptance_checks.invoke({"spec_path": str(f)})["success"] is False


# ─── URL の許可リスト ────────────────────────────────────────────────────────

BASES = ["http://counter.dev.svc:8080", "https://api.example.test/v1"]


@pytest.mark.parametrize("url", [
    "http://counter.dev.svc:8080/rewards/C1",
    "http://counter.dev.svc:8080",
    "https://api.example.test/v1/x?y=1",
    "https://api.example.test/v1",
])
def test_allowed_urls(url):
    assert V.is_allowed_url(url, BASES)


@pytest.mark.parametrize("url", [
    "http://counter.dev.svc:9090/x",             # ポートが違う
    "https://counter.dev.svc:8080/x",            # スキームが違う
    "http://evil.test/x",                        # 別ホスト
    "http://counter.dev.svc.evil.test:8080/x",   # 前方一致のすり抜け
    "http://counter.dev.svc:8080@evil.test/x",   # userinfo を使ったすり抜け
    "http://user:pw@counter.dev.svc:8080/x",     # 認証情報つき
    "https://api.example.test/v10/x",            # パスの前方一致のすり抜け
    "https://api.example.test/other",
    "file:///etc/passwd",
    "ftp://counter.dev.svc:8080/x",
    "",
])
def test_rejected_urls(url):
    assert not V.is_allowed_url(url, BASES)


def test_check_http_requires_configuration(monkeypatch):
    monkeypatch.delenv("VALIDATION_BASE_URLS", raising=False)
    r = V.check_http_endpoint.invoke({"url": "http://counter.dev.svc:8080/x"})
    assert r["success"] is False and "VALIDATION_BASE_URLS" in r["error"]


def test_check_http_rejects_unlisted_url(monkeypatch):
    monkeypatch.setenv("VALIDATION_BASE_URLS", "http://counter.dev.svc:8080")
    r = V.check_http_endpoint.invoke({"url": "http://evil.test/x"})
    assert r["success"] is False and "許可されていない" in r["error"]


class _Resp:
    def __init__(self, status, text):
        self.status_code, self.text = status, text


def test_check_http_calls_get_without_redirects(monkeypatch):
    monkeypatch.setenv("VALIDATION_BASE_URLS", "http://counter.dev.svc:8080")
    seen = {}

    def fake_get(url, timeout, follow_redirects):
        seen.update(url=url, follow=follow_redirects)
        return _Resp(200, json.dumps({"balance": 10}))

    monkeypatch.setattr(V.httpx, "get", fake_get)
    r = V.check_http_endpoint.invoke({"url": "http://counter.dev.svc:8080/rewards/C1",
                                      "expect_json_path": "balance", "expect_equals": "10"})
    assert r["success"] and r["passed"] is True and r["actual"] == 10
    assert seen["follow"] is False


# ─── 応答の判定 ──────────────────────────────────────────────────────────────

def test_evaluate_ok_and_status_mismatch():
    assert V.evaluate_http_result(200, "{}")["passed"] is True
    r = V.evaluate_http_result(500, "{}")
    assert not r["passed"] and "500" in r["reasons"][0]


def test_evaluate_json_value():
    body = json.dumps({"a": {"b": [{"c": 10}]}, "ok": True, "s": "x"})
    assert V.evaluate_http_result(200, body, json_path="a.b[0].c", equals="10")["passed"]
    assert not V.evaluate_http_result(200, body, json_path="a.b[0].c", equals="11")["passed"]
    assert V.evaluate_http_result(200, body, json_path="s", equals="x")["passed"]
    assert not V.evaluate_http_result(200, body, json_path="missing")["passed"]
    assert not V.evaluate_http_result(200, body, json_path="a.b[3]")["passed"]


def test_evaluate_bool_is_not_int():
    # True == 1 だが、別の値として扱う
    assert not V.evaluate_http_result(200, json.dumps({"ok": True}), json_path="ok", equals="1")["passed"]
    assert V.evaluate_http_result(200, json.dumps({"ok": True}), json_path="ok", equals="true")["passed"]


def test_evaluate_non_json_body():
    r = V.evaluate_http_result(200, "<html>", json_path="a")
    assert not r["passed"] and "JSON ではありません" in r["reasons"][0]


# ─── Avro の後方互換 ─────────────────────────────────────────────────────────

def rec(*fields, name="OrderUp"):
    return {"type": "record", "name": name, "fields": list(fields)}


def f(name, t, **kw):
    return {"name": name, "type": t, **kw}


OLD = rec(f("orderId", "string"), f("qty", "int"))


def test_identical_is_compatible():
    assert V.avro_backward_problems(OLD, OLD) == []


def test_added_field_needs_default():
    new = rec(f("orderId", "string"), f("qty", "int"), f("note", "string"))
    assert any("default" in p for p in V.avro_backward_problems(OLD, new))
    ok = rec(f("orderId", "string"), f("qty", "int"), f("note", ["null", "string"], default=None))
    assert V.avro_backward_problems(OLD, ok) == []


def test_removed_field_is_compatible():
    assert V.avro_backward_problems(OLD, rec(f("orderId", "string"))) == []


def test_type_promotion_is_compatible_but_not_narrowing():
    wide = rec(f("orderId", "string"), f("qty", "long"))
    assert V.avro_backward_problems(OLD, wide) == []          # int -> long は読める
    assert V.avro_backward_problems(wide, OLD) != []          # long -> int は読めない


def test_incompatible_type_change():
    new = rec(f("orderId", "string"), f("qty", "string"))
    assert any("qty" in p for p in V.avro_backward_problems(OLD, new))


def test_string_bytes_promotion():
    a, b = rec(f("x", "string")), rec(f("x", "bytes"))
    assert V.avro_backward_problems(a, b) == [] and V.avro_backward_problems(b, a) == []


def test_union_rules():
    old = rec(f("x", ["null", "string"]))
    assert V.avro_backward_problems(old, rec(f("x", ["null", "string", "int"]))) == []   # 枝の追加は読める
    assert V.avro_backward_problems(old, rec(f("x", "string"))) != []                    # null を読めなくなる
    assert V.avro_backward_problems(rec(f("x", "string")), old) == []                    # union への拡張は読める


def test_enum_symbol_removal():
    old = rec(f("k", {"type": "enum", "name": "K", "symbols": ["A", "B"]}))
    new = rec(f("k", {"type": "enum", "name": "K", "symbols": ["A"]}))
    assert V.avro_backward_problems(old, new) != []
    new_default = rec(f("k", {"type": "enum", "name": "K", "symbols": ["A"], "default": "A"}))
    assert V.avro_backward_problems(old, new_default) == []
    grown = rec(f("k", {"type": "enum", "name": "K", "symbols": ["A", "B", "C"]}))
    assert V.avro_backward_problems(old, grown) == []


def test_nested_array_map_record_and_logical_type():
    ts_old = rec(f("t", {"type": "long", "logicalType": "timestamp-millis"}))
    assert V.avro_backward_problems(ts_old, ts_old) == []
    old = rec(f("items", {"type": "array", "items": rec(f("sku", "string"), name="Item")}),
              f("m", {"type": "map", "values": "int"}))
    bad = rec(f("items", {"type": "array", "items": rec(f("sku", "int"), name="Item")}),
              f("m", {"type": "map", "values": "string"}))
    probs = V.avro_backward_problems(old, bad)
    assert any("items[]" in p for p in probs) and any("m{}" in p for p in probs)


def test_record_rename_is_reported():
    assert V.avro_backward_problems(OLD, rec(f("orderId", "string"), f("qty", "int"), name="Other")) != []


def test_compare_tool_and_invalid_json():
    r = V.compare_avro_schemas.invoke({"old_schema_json": json.dumps(OLD), "new_schema_json": json.dumps(OLD)})
    assert r["success"] and r["compatible"] is True
    assert V.compare_avro_schemas.invoke({"old_schema_json": "{", "new_schema_json": "{}"})["success"] is False


# ─── レジストリ連携 ──────────────────────────────────────────────────────────

class _RegResp:
    def __init__(self, status, data=None):
        self.status_code, self._d = status, data

    def json(self):
        return self._d


def test_registry_compat_uses_site_url_and_reports(monkeypatch):
    monkeypatch.setenv("BSITE_APICURIO_REGISTRY_URL", "http://reg-b:8080/")
    seen = {}
    monkeypatch.setattr(V.httpx, "get", lambda url, timeout, follow_redirects: (seen.update(url=url), _RegResp(200, OLD))[1])
    new = rec(f("orderId", "string"), f("qty", "int"), f("note", "string"))
    r = V.check_event_schema_compat.invoke({"artifact_id": "orders-up", "new_schema_json": json.dumps(new), "site": "bsite"})
    assert r["success"] and r["compatible"] is False
    assert seen["url"] == "http://reg-b:8080/apis/registry/v2/groups/default/artifacts/orders-up"


def test_registry_unregistered_and_errors(monkeypatch):
    monkeypatch.setenv("APICURIO_REGISTRY_URL", "http://reg:8080")
    monkeypatch.setattr(V.httpx, "get", lambda *a, **k: _RegResp(404))
    r = V.check_event_schema_compat.invoke({"artifact_id": "new-one", "new_schema_json": json.dumps(OLD)})
    assert r["success"] and r["registered"] is False and r["compatible"] is True
    monkeypatch.setattr(V.httpx, "get", lambda *a, **k: _RegResp(500))
    assert V.check_event_schema_compat.invoke({"artifact_id": "x", "new_schema_json": "{}"})["success"] is False


@pytest.mark.parametrize("kw", [
    {"artifact_id": "../../admin", "site": ""},
    {"artifact_id": "a/b", "site": ""},
    {"artifact_id": "ok", "site": "dsite"},
    {"artifact_id": "ok", "site": "", "group": "g/../x"},
])
def test_registry_rejects_bad_inputs(monkeypatch, kw):
    monkeypatch.setenv("APICURIO_REGISTRY_URL", "http://reg:8080")
    called = []
    monkeypatch.setattr(V.httpx, "get", lambda *a, **k: called.append(1))
    r = V.check_event_schema_compat.invoke({"new_schema_json": "{}", **kw})
    assert r["success"] is False and not called


def test_registry_requires_url(monkeypatch):
    monkeypatch.delenv("CSITE_APICURIO_REGISTRY_URL", raising=False)
    r = V.check_event_schema_compat.invoke({"artifact_id": "x", "new_schema_json": "{}", "site": "csite"})
    assert r["success"] is False and "CSITE_APICURIO_REGISTRY_URL" in r["error"]
