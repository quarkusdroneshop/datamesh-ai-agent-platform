"""ルーターが返す宛先が、グラフに実在することの検査。

過去に platform_ops 意図がルーティングされても、グラフにノードが無く実行されない不備があった。
"""
import pytest

pytest.importorskip("langgraph")

try:
    import agent.orchestrator.graph as G
except ImportError as e:  # 依存が壊れた環境 (openmetadata-ingestion の sqlfluff など) では検査できない
    pytest.skip(f"graph を import できません: {e}", allow_module_level=True)

from agent.orchestrator.router import _INTENT_TO_AGENT


def _targets_of_classifier() -> set[str]:
    g = G.create_graph().get_graph()
    return {e.target for e in g.edges if e.source == "intent_classifier"}


def _node_for(agent: str) -> str:
    return "chitchat" if agent == "chitchat" else f"{agent}_agent"


@pytest.mark.parametrize("intent,agent", sorted(_INTENT_TO_AGENT.items()))
def test_every_intent_has_a_node(intent, agent):
    assert _node_for(agent) in _targets_of_classifier(), f"意図 {intent} の宛先 {agent} がグラフにありません"


def test_every_subagent_config_has_a_node():
    for name in G._SUBAGENT_CONFIGS:
        assert f"{name}_agent" in G.create_graph().get_graph().nodes


def test_approval_agents_return_to_themselves():
    g = G.create_graph().get_graph()
    back = {e.target for e in g.edges if e.source == "human_approval"}
    for name in ("schema", "registration", "workflow", "planning", "coding"):
        assert f"{name}_agent" in back
    # 読み取り専用のエージェントは、承認ノードを通らない
    for name in ("governance", "operations", "validation", "search"):
        assert f"{name}_agent" not in back
