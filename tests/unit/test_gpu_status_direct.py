"""GPU の状態の質問は、LLM を通さずに、gpu_status の結果を、そのまま返す (2026-12-19 のハルシネーション対策)。"""
import pytest

pytest.importorskip("langgraph")
from langchain_core.messages import AIMessage, HumanMessage  # noqa: E402

try:
    import agent.orchestrator.graph as graph  # noqa: E402
except ImportError as e:  # 依存が壊れた環境 (openmetadata-ingestion の sqlfluff など) では検査できない
    pytest.skip(f"graph を import できません: {e}", allow_module_level=True)


@pytest.mark.parametrize("text", [
    "GPUは取得できた？",
    "GPU の状況は?",
    "gpu 空いてる?",
    "GUP の状態を教えて",
    "GPU いつまで使える？",
    "Qwen4 は起動してる?",
    "gpu 課金されてる？",
    "g6e は確保できた?",
])
def test_status_questions_are_detected(text):
    assert graph._is_gpu_status_question([HumanMessage(content=text)])


@pytest.mark.parametrize("text", [
    "GPU を 8 時間確保して",
    "GPU を起動して",
    "gpu を止めて",
    "GPU の期限を延長して",
    "GPU を停止してください",
    "Qwen4 を起動したい",
    "GPU を解放して",
    "Kafka のトピックを作って",
    "はい",
    "承認します",
])
def test_operation_requests_and_other_texts_go_to_the_llm(text):
    assert not graph._is_gpu_status_question([HumanMessage(content=text)])


def test_last_message_must_be_from_human():
    assert not graph._is_gpu_status_question([HumanMessage(content="GPU の状況は?"), AIMessage(content="確認します")])
    assert not graph._is_gpu_status_question([])


def test_long_text_is_not_a_status_question():
    assert not graph._is_gpu_status_question([HumanMessage(content="GPU の状況は? " + "あ" * 200)])


def test_answer_uses_tool_result(monkeypatch):
    import tools.gpu as gpu_pkg

    class FakeTool:
        def invoke(self, _):
            return {"success": True, "message": "GPU を確保しています。自動停止の期限: ms-a: 2026-12-19T12:00:00Z",
                    "active": [{"machineset": "ms-a", "instanceType": "g6e.12xlarge", "replicas": 1, "ready": 1,
                                "owner": "coding-ensure", "expiresAt": "2026-12-19T12:00:00Z"}],
                    "coding_llm": {"state": "starting", "message": "Qwen4 を起動しています"}}
    monkeypatch.setattr(gpu_pkg, "gpu_status", FakeTool())
    text = graph._gpu_status_answer()
    assert "ms-a" in text and "g6e.12xlarge" in text and "2026-12-19T12:00:00Z" in text
    assert "Qwen4 を起動しています" in text


def test_answer_when_no_gpu(monkeypatch):
    import tools.gpu as gpu_pkg

    class FakeTool:
        def invoke(self, _):
            return {"success": True, "message": "GPU は確保していません (課金は発生していません)", "active": [],
                    "coding_llm": {"state": "stopped", "message": "Qwen4 は停止しています"}}
    monkeypatch.setattr(gpu_pkg, "gpu_status", FakeTool())
    text = graph._gpu_status_answer()
    assert "確保していません" in text and "停止しています" in text and "g6e" not in text


def test_answer_on_tool_failure(monkeypatch):
    import tools.gpu as gpu_pkg

    class FakeTool:
        def invoke(self, _):
            return {"success": False, "error": "HTTP 403"}
    monkeypatch.setattr(gpu_pkg, "gpu_status", FakeTool())
    assert "取得できませんでした" in graph._gpu_status_answer()

    class Boom:
        def invoke(self, _):
            raise RuntimeError("down")
    monkeypatch.setattr(gpu_pkg, "gpu_status", Boom())
    assert "取得できませんでした" in graph._gpu_status_answer()


def test_node_answers_without_calling_the_llm(monkeypatch):
    called = []
    monkeypatch.setattr(graph, "_invoke_subagent_ensured", lambda *a, **k: called.append(1) or [])
    monkeypatch.setattr(graph, "_gpu_status_answer", lambda: "GPU は確保していません")
    out = graph._approval_agent_node("workflow", {"messages": [HumanMessage(content="GPUは取得できた？")], "thread_id": "t"})
    assert not called
    assert out["requires_approval"] is False
    assert out["messages"][0].content == "GPU は確保していません"
    assert out["agent_output"]["messages"] == ["GPU は確保していません"]


def test_node_passes_operations_to_the_llm(monkeypatch):
    monkeypatch.setattr(graph, "_invoke_subagent_ensured",
                        lambda *a, **k: [AIMessage(content="何時間にしますか？承認をお願いします")])
    out = graph._approval_agent_node("workflow", {"messages": [HumanMessage(content="GPU を確保して")], "thread_id": "t"})
    assert out["requires_approval"] is True
