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


def test_compact_messages_replaces_old_tool_results_only_when_over_budget():
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
    msgs = [HumanMessage(content="依頼")]
    for i in range(20):
        msgs.append(AIMessage(content="", tool_calls=[{"name": "read_file", "args": {}, "id": f"c{i}"}]))
        msgs.append(ToolMessage(content="x" * 1000, tool_call_id=f"c{i}", name="read_file"))
    assert G._compact_messages(msgs, 10**9) is msgs            # 予算内なら、そのまま
    out = G._compact_messages(msgs, 12000)
    assert len(out) == len(msgs) and out is not msgs
    tools = [m for m in out if isinstance(m, ToolMessage)]
    assert all(m.tool_call_id == f"c{i}" for i, m in enumerate(tools))   # 対応は保つ
    assert tools[0].content.startswith("(省略") and tools[-1].content == "x" * 1000
    assert sum(len(m.content) for m in msgs if isinstance(m, ToolMessage)) == 20000  # 元は変えない
