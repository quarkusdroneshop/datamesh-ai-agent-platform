"""LLM が必須の引数を欠いてツールを呼んでも、ターンを落とさず、エラーを返して呼び直させる。"""
import pytest

pytest.importorskip("langgraph")

try:
    import agent.orchestrator.graph as G
except ImportError as e:  # 依存が壊れた環境 (sqlfluff など) では検査できない
    pytest.skip(f"graph を import できません: {e}", allow_module_level=True)

from tools.filesystem.filesystem_tools import write_file


def test_missing_required_argument_returns_error_dict():
    r = G._invoke_tool_safely(write_file, "write_file", {"file_path": "/workspace/x/A.java"})
    assert r["success"] is False
    assert "write_file" in r["error"] and "もう一度呼んで" in r["error"] and "content" in r["error"]


def test_valid_call_passes_through(tmp_path, monkeypatch):
    class T:
        def invoke(self, args):
            return {"success": True, "echo": args}
    assert G._invoke_tool_safely(T(), "t", {"a": 1}) == {"success": True, "echo": {"a": 1}}


def test_tool_that_raises_is_reported():
    class T:
        def invoke(self, args):
            raise RuntimeError("boom")
    r = G._invoke_tool_safely(T(), "t", {})
    assert r["success"] is False and "boom" in r["error"]
