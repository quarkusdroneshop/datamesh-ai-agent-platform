"""承認の返信は、承認を求めた担当 (前のターンの意図) に戻す。

「GPU を確保して」→ workflow が承認を求める → 「承認する」が schema_sync に回り、GPU が確保されなかった。
"""
import pytest

pytest.importorskip("langgraph")

try:
    import agent.orchestrator.graph as G
except ImportError as e:
    pytest.skip(f"graph を import できません: {e}", allow_module_level=True)

from langchain_core.messages import AIMessage, HumanMessage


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
