"""コーディング担当の、調べるだけの呼び出しの連続を止める部品。"""

from agent.orchestrator import graph as g


def test_readonly_tools_are_the_investigation_ones():
    assert {"git_search_source", "read_file", "git_read_file", "search_files", "list_directory"} <= g._CODING_READONLY_TOOLS
    assert "write_file" not in g._CODING_READONLY_TOOLS
    assert "run_maven" not in g._CODING_READONLY_TOOLS


def test_limit_defaults_and_env(monkeypatch):
    monkeypatch.delenv("CODING_MAX_READONLY_STREAK", raising=False)
    assert g._coding_readonly_limit() == 14
    monkeypatch.setenv("CODING_MAX_READONLY_STREAK", "3")
    assert g._coding_readonly_limit() == 4  # 下限
    monkeypatch.setenv("CODING_MAX_READONLY_STREAK", "x")
    assert g._coding_readonly_limit() == 14


def test_message_tells_to_write_in_existing_file():
    m = g._readonly_streak_message(14)
    assert m["success"] is False
    assert "write_file" in m["error"] and "KafkaService" in m["error"]
