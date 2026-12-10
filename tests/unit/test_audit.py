"""監査ログ (agent/orchestrator/audit.py) の単体テスト。"""
import json
import uuid

import pytest

from agent.orchestrator import audit as A


@pytest.fixture(autouse=True)
def _clean(monkeypatch, tmp_path):
    A._BUFFER.clear()
    monkeypatch.delenv("AUDIT_LOG_FILE", raising=False)
    monkeypatch.setenv("AUDIT_PROMPT_PREVIEW", "20")


def test_secret_keys_are_masked():
    d = A.sanitize({"token": "abc", "Authorization": "Bearer x", "api_key": "k", "name": "ok", "nested": {"password": "p"}})
    assert d["token"] == d["Authorization"] == d["api_key"] == "***"
    assert d["nested"]["password"] == "***"
    assert d["name"] == "ok"


def test_long_values_are_clipped():
    assert "…(+" in A.sanitize("x" * 1000)


def test_message_is_not_stored_in_full():
    d = A.describe_text("あ" * 500)
    assert d["len"] == 500 and len(d["sha256"]) == 16
    assert len(d["preview"]) < 60


def test_preview_can_be_disabled(monkeypatch):
    monkeypatch.setenv("AUDIT_PROMPT_PREVIEW", "0")
    assert "preview" not in A.describe_text("secret text")


def test_audit_records_and_filters():
    A.audit("chat_request", "alice", "ok", thread_id="t1")
    A.audit("auth_denied", "anonymous", "denied", status=401)
    A.audit("approval", "bob", "ok", decision="approve")
    assert [r["event"] for r in A.recent(10)] == ["approval", "auth_denied", "chat_request"]  # 新しい順
    assert [r["actor"] for r in A.recent(10, actor="alice")] == ["alice"]
    assert len(A.recent(10, outcome="denied")) == 1
    assert A.recent(10, event="nope") == []


def test_audit_never_raises(monkeypatch):
    monkeypatch.setenv("AUDIT_LOG_FILE", "/nonexistent-dir/audit.log")
    A.audit("x", "u", "ok", obj=object())  # 書き込み失敗でも例外を出さない


def test_file_sink_is_json_lines(monkeypatch, tmp_path):
    f = tmp_path / "audit.jsonl"
    monkeypatch.setenv("AUDIT_LOG_FILE", str(f))
    A.audit("topic_register", "carol", "ok", site="A", topic="my-topic", token="should-not-appear")
    rec = json.loads(f.read_text().strip())
    assert rec["event"] == "topic_register" and rec["actor"] == "carol" and rec["topic"] == "my-topic"
    assert rec["token"] == "***" and "should-not-appear" not in f.read_text()


def test_tool_callback_records_start_and_end():
    cb = A.AuditToolCallback("dave", "th1", ["admin"])
    rid = uuid.uuid4()
    cb.on_tool_start({"name": "create_kafka_topic"}, "{'topic': 't'}", run_id=rid)
    cb.on_tool_end({"success": True}, run_id=rid)
    rid2 = uuid.uuid4()
    cb.on_tool_start({"name": "delete_kafka_topic"}, "x", run_id=rid2)
    cb.on_tool_end({"success": False, "error": "boom"}, run_id=rid2)
    ev = [(r["tool"], r["outcome"]) for r in reversed(A.recent(10))]
    assert ev == [("create_kafka_topic", "start"), ("create_kafka_topic", "ok"),
                  ("delete_kafka_topic", "start"), ("delete_kafka_topic", "error")]
    assert A.recent(1)[0]["error"] == "boom"


def test_rotation_keeps_limited_backups(monkeypatch, tmp_path):
    f = tmp_path / "audit.jsonl"
    monkeypatch.setenv("AUDIT_LOG_FILE", str(f))
    monkeypatch.setenv("AUDIT_LOG_MAX_BYTES", "400")
    monkeypatch.setenv("AUDIT_LOG_BACKUPS", "2")
    for i in range(40):
        A.audit("chat_request", "u", "ok", n=i)
    files = sorted(p.name for p in tmp_path.iterdir())
    assert files == ["audit.jsonl", "audit.jsonl.1", "audit.jsonl.2"]      # 2 世代まで
    assert all(p.stat().st_size < 1200 for p in tmp_path.iterdir())


def test_restart_restores_recent_from_file(monkeypatch, tmp_path):
    f = tmp_path / "audit.jsonl"
    monkeypatch.setenv("AUDIT_LOG_FILE", str(f))
    for i in range(5):
        A.audit("approval", "bob", "ok", n=i)
    f.write_text(f.read_text() + "this is not json\n")                      # 壊れた行は飛ばす
    A._BUFFER.clear()                                                       # 再起動を模擬
    assert A.load_from_file() == 5
    assert [r["n"] for r in A.recent(10)] == [4, 3, 2, 1, 0]


def test_load_without_file_is_noop(monkeypatch):
    monkeypatch.delenv("AUDIT_LOG_FILE", raising=False)
    assert A.load_from_file() == 0
