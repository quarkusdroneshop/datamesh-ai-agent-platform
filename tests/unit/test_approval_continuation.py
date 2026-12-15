"""承認の返信は、承認を求めた担当 (前のターンの意図) に戻す。

「GPU を確保して」→ workflow が承認を求める → 「承認する」が schema_sync に回り、GPU が確保されなかった。
"""
import pytest

pytest.importorskip("langgraph")

try:
    import agent.orchestrator.graph as G
except ImportError as e:
    pytest.skip(f"graph を import できません: {e}", allow_module_level=True)

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage


def _classify(prev_intent, reply="承認する"):
    state = {"messages": [HumanMessage(content="GPUを確保して"),
                          AIMessage(content="承認をお願いします。"), HumanMessage(content=reply)],
             "thread_id": "t"}
    if prev_intent is not None:
        state["intent"] = prev_intent
    return G.intent_classifier_node(state)["intent"]


def test_approval_returns_to_previous_agent():
    assert _classify("workflow") == "workflow"


def test_approval_without_previous_intent_falls_back_to_schema_sync():
    assert _classify(None) == "schema_sync"
    assert _classify("unknown") == "schema_sync"


def test_short_followup_after_workflow_stays_in_workflow():
    st = {"messages": [HumanMessage(content="GPUの状況は？"), AIMessage(content="確保していません。"),
                       HumanMessage(content="状況は？")], "thread_id": "t", "intent": "workflow"}
    assert G.intent_classifier_node(st)["intent"] in ("workflow",)


def test_is_approval_reply():
    ai = AIMessage(content="承認をお願いします。")
    assert G._is_approval_reply([HumanMessage(content="GPU確保"), ai, HumanMessage(content="承認する")])
    assert G._is_approval_reply([HumanMessage(content="GPU確保"), ai, HumanMessage(content="8時間とする")])
    assert not G._is_approval_reply([HumanMessage(content="x"), AIMessage(content="確保しました。"), HumanMessage(content="承認する")])
    assert not G._is_approval_reply([HumanMessage(content="GPU確保"), ai, HumanMessage(content="関係のない、長い質問" * 20)])


def test_fake_execution_claim_is_replaced():
    fake = [AIMessage(content="実行: gpu_up(hours=8) を実行しました。達成")]
    out = G._drop_fake_execution_claim({"thread_id": "t"}, fake)
    assert "取り消しました" in out[-1].content
    ask = [AIMessage(content="gpu_up(hours=8) を実行します。承認をお願いします")]
    assert G._drop_fake_execution_claim({"thread_id": "t"}, ask) == ask
    done = [ToolMessage(content="{}", name="gpu_up", tool_call_id="1"), AIMessage(content="gpu_up(hours=8) を実行しました")]
    assert G._drop_fake_execution_claim({"thread_id": "t"}, done) == done


def test_pseudo_tool_replies_are_stripped_from_history():
    # 「gpu_status を実行します」とだけ書いた古い返信が履歴に残ると、小さいモデルがまねして、ツールを呼ばなくなる
    from langchain_core.messages import AIMessage, HumanMessage
    from agent.orchestrator import graph as G
    h = [HumanMessage(content="GPUの状況は?"),
         AIMessage(content="gpu_status を実行します。\n\n**GPU ステータス:** （ここに `gpu_status` の実行結果を挿入します。）"),
         HumanMessage(content="運用上の問題は?"),
         AIMessage(content="get_ops_status を実行します。**OpsStatus の結果に基づき、報告します。**"),
         AIMessage(content="現在、問題はありません。" * 3),
         AIMessage(content="", tool_calls=[{"name": "gpu_status", "args": {}, "id": "1"}])]
    out = G._strip_pseudo_tool_replies(h)
    assert [type(m).__name__ for m in out] == ["HumanMessage", "HumanMessage", "AIMessage", "AIMessage"]
    assert all("を実行します" not in str(m.content) for m in out)


def test_tool_status_detail_shows_path_but_not_content():
    d = G._tool_status_detail("write_file", {"file_path": "/workspace/r/A.java", "content": "SECRET" * 100})
    assert "/workspace/r/A.java" in d and "600 文字" in d and "SECRET" not in d
    assert G._tool_status_detail("run_maven", {"goal": "test"}) == " (test)"
    assert G._tool_status_detail("unknown_tool", {"a": 1}) == ""
    assert G._tool_status_detail("write_file", None) == ""


def test_gpu_down_success_notice_is_not_an_error():
    from langchain_core.messages import ToolMessage
    ok = ToolMessage(content='{"success": true}', name="gpu_down", tool_call_id="1")
    assert "GPU を停止しました" in G._partial_result_notice([ok], False)
    ng = ToolMessage(content='{"success": false, "error": "x"}', name="gpu_down", tool_call_id="2")
    assert "一時的なエラー" in G._partial_result_notice([ng], False)
