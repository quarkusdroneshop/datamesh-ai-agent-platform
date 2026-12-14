"""Coding Agent だけを Claude (Sonnet) で動かす設定の検査。外部とは通信しない。"""
import sys
import types

import pytest

from agent.common import llm as L


@pytest.fixture
def fake_anthropic(monkeypatch):
    """langchain_anthropic が入っていない環境でも検査できるよう、差し替える。"""
    made = {}

    class ChatAnthropic:
        def __init__(self, **kw):
            made.update(kw)
            self.kw = kw

    mod = types.ModuleType("langchain_anthropic")
    mod.ChatAnthropic = ChatAnthropic
    monkeypatch.setitem(sys.modules, "langchain_anthropic", mod)
    return made


@pytest.fixture(autouse=True)
def base_env(monkeypatch):
    for k in ("CODING_LLM_PROVIDER", "CODING_LLM_MODEL", "CODING_LLM_MAX_TOKENS", "CODING_ANTHROPIC_API_KEY",
              "LLM_CODING_BASE_URL", "LLM_CODING_MODEL", "LLM_CODING_API_KEY", "LLM_CODING_MAX_LEN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("LLM_CHAT_BASE_URL", "http://small:8080/v1")
    monkeypatch.setenv("LLM_CHAT_MODEL", "gemma4-e2b")


def test_default_coding_uses_the_small_model_like_other_agents():
    m = L.get_llm(role="coding")
    assert m.model_name == "gemma4-e2b"
    assert not L.coding_uses_claude()


def test_claude_only_for_coding_role(monkeypatch, fake_anthropic):
    monkeypatch.setenv("CODING_LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("CODING_ANTHROPIC_API_KEY", "k-test")
    c = L.get_llm(role="coding", max_tokens=8192)
    assert c.kw["model"] == "claude-sonnet-5-5" and c.kw["max_tokens"] == 8192 and c.kw["temperature"] == 0
    # 他の役割は、これまでどおり小型モデル
    assert L.get_llm(role="chat").model_name == "gemma4-e2b"
    assert L.get_llm().model_name == "gemma4-e2b"
    assert L.get_llm(role="analysis").model_name == "gemma4-e2b"


def test_model_can_be_overridden(monkeypatch, fake_anthropic):
    monkeypatch.setenv("CODING_LLM_PROVIDER", "Anthropic")
    monkeypatch.setenv("CODING_ANTHROPIC_API_KEY", "k")
    monkeypatch.setenv("CODING_LLM_MODEL", "claude-opus-5-5")
    assert L.get_llm(role="coding").kw["model"] == "claude-opus-5-5"


def test_missing_key_fails_closed_not_falling_back(monkeypatch, fake_anthropic):
    monkeypatch.setenv("CODING_LLM_PROVIDER", "anthropic")
    with pytest.raises(RuntimeError, match="CODING_ANTHROPIC_API_KEY"):
        L.get_llm(role="coding")
    monkeypatch.setenv("CODING_ANTHROPIC_API_KEY", "   ")
    with pytest.raises(RuntimeError):
        L.get_llm(role="coding")


def test_coding_max_tokens_setting(monkeypatch):
    assert L.coding_max_tokens() == 8192
    monkeypatch.setenv("CODING_LLM_MAX_TOKENS", "4096")
    assert L.coding_max_tokens() == 4096
    monkeypatch.setenv("CODING_LLM_MAX_TOKENS", "abc")
    assert L.coding_max_tokens() == 8192
    monkeypatch.setenv("CODING_LLM_MAX_TOKENS", "10")
    assert L.coding_max_tokens() == 1024


def test_graph_clamp_and_role(monkeypatch):
    try:
        from agent.orchestrator import graph as G
    except Exception as e:  # noqa: BLE001  (依存が壊れた環境では検査できない)
        pytest.skip(f"graph を import できません: {e}")
    # Coding は、モデルに関わらず、別の上限 (長いファイルを write_file の引数に書くため。2048 だと content が切れる)
    assert G._clamp_tool_agent_max_tokens(1024, "coding") == 8192
    monkeypatch.setenv("CODING_LLM_PROVIDER", "anthropic")
    assert G._clamp_tool_agent_max_tokens(1024, "coding") == 8192
    assert G._clamp_tool_agent_max_tokens(8192, "workflow") == 2048        # 他の Agent は変わらない
    assert G._llm_role("coding") == "coding" and G._llm_role("workflow") == "chat"


def test_flatten_content_blocks():
    try:
        from agent.orchestrator import graph as G
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"graph を import できません: {e}")
    from langchain_core.messages import AIMessage
    m = AIMessage(content=[{"type": "text", "text": "承認"}, {"type": "tool_use", "id": "t", "name": "x", "input": {}},
                           {"type": "text", "text": "してください"}],
                  tool_calls=[{"name": "x", "args": {}, "id": "t"}])
    G._flatten_content(m)
    assert m.content == "承認してください" and m.tool_calls                  # ツール呼び出しは残る
    s = AIMessage(content="そのまま")
    G._flatten_content(s)
    assert s.content == "そのまま"


# ─── Coding Agent 専用の vLLM (例: Qwen4)。外部には送らない ──────────────────────

def test_coding_uses_dedicated_vllm_when_configured(monkeypatch):
    monkeypatch.setenv("LLM_CODING_BASE_URL", "http://qwen4:8000/v1")
    monkeypatch.setenv("LLM_CODING_MODEL", "qwen4-35b-a3b")
    m = L.get_llm(role="coding")
    assert m.model_name == "qwen4-35b-a3b"
    assert str(m.openai_api_base).startswith("http://qwen4:8000")
    assert not L.coding_uses_claude()


def test_dedicated_vllm_does_not_change_other_roles(monkeypatch):
    monkeypatch.setenv("LLM_CODING_BASE_URL", "http://qwen4:8000/v1")
    monkeypatch.setenv("LLM_CODING_MODEL", "qwen4-35b-a3b")
    assert L.get_llm(role="chat").model_name == "gemma4-e2b"
    assert L.get_llm().model_name == "gemma4-e2b"
    assert L.get_llm(role="analysis").model_name == "gemma4-e2b"


def test_dedicated_vllm_requires_model_name(monkeypatch):
    # モデル名が無いまま、別のエンドポイントへ送らない
    monkeypatch.setenv("LLM_CODING_BASE_URL", "http://qwen4:8000/v1")
    with pytest.raises(RuntimeError, match="LLM_CODING_MODEL"):
        L.get_llm(role="coding")


def test_claude_provider_still_wins_over_dedicated_vllm(monkeypatch, fake_anthropic):
    # 両方を設定した場合は、明示の CODING_LLM_PROVIDER=anthropic が優先される (従来の動作を壊さない)
    monkeypatch.setenv("CODING_LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("CODING_ANTHROPIC_API_KEY", "k")
    monkeypatch.setenv("LLM_CODING_BASE_URL", "http://qwen4:8000/v1")
    monkeypatch.setenv("LLM_CODING_MODEL", "qwen4-35b-a3b")
    assert L.get_llm(role="coding").kw["model"] == "claude-sonnet-5-5"


def test_dedicated_vllm_uses_its_own_context_length(monkeypatch):
    # chat の文脈長 (小型モデルの 16384 など) で、Qwen4 (65536) の出力を削らない。専用の設定が無ければ従来どおり
    monkeypatch.setattr(L, "MODEL_MAX_LEN", 16384)
    monkeypatch.setenv("LLM_CODING_BASE_URL", "http://qwen4:8000/v1")
    monkeypatch.setenv("LLM_CODING_MODEL", "qwen4-35b-a3b")
    assert L.get_llm(role="coding", max_tokens=30000).max_tokens == 16384 - L.INPUT_HEADROOM_TOKENS
    monkeypatch.setenv("LLM_CODING_MAX_LEN", "65536")
    assert L.get_llm(role="coding", max_tokens=30000).max_tokens == 30000
    assert L.get_llm(role="chat", max_tokens=30000).max_tokens == 16384 - L.INPUT_HEADROOM_TOKENS


# ─── Qwen4 が無く、Qwen3 が応答するときは、Qwen3 で実施する ─────────────────────────

def _qwen_env(monkeypatch, alive):
    monkeypatch.setenv("LLM_CODING_BASE_URL", "http://qwen4:8000/v1")
    monkeypatch.setenv("LLM_CODING_MODEL", "qwen4-35b-a3b")
    monkeypatch.setenv("LLM_CODING_MAX_LEN", "65536")
    monkeypatch.setenv("LLM_CHAT_ALT_BASE_URL", "http://qwen3:8000/v1")
    monkeypatch.setenv("LLM_CHAT_ALT_MODEL", "qwen3-32b")
    monkeypatch.setattr(L, "_alive", lambda base, key: base in alive)


def test_coding_falls_back_to_qwen3_when_qwen4_is_down(monkeypatch):
    _qwen_env(monkeypatch, alive={"http://qwen3:8000/v1"})
    m = L.get_llm(role="coding", max_tokens=30000)
    assert m.model_name == "qwen3-32b"
    assert str(m.openai_api_base).startswith("http://qwen3:8000")
    assert m.max_tokens == 24576 - L.INPUT_HEADROOM_TOKENS      # Qwen3 の文脈長 (24576) に合わせる


def test_coding_prefers_qwen4_when_it_answers(monkeypatch):
    _qwen_env(monkeypatch, alive={"http://qwen4:8000/v1", "http://qwen3:8000/v1"})
    m = L.get_llm(role="coding", max_tokens=30000)
    assert m.model_name == "qwen4-35b-a3b" and m.max_tokens == 30000


def test_coding_fallback_can_be_disabled(monkeypatch):
    _qwen_env(monkeypatch, alive={"http://qwen3:8000/v1"})
    monkeypatch.setenv("LLM_CODING_FALLBACK_ALT", "0")
    assert L.get_llm(role="coding").model_name == "qwen4-35b-a3b"
    assert L.coding_fallback() is None


def test_no_fallback_when_neither_answers(monkeypatch):
    _qwen_env(monkeypatch, alive=set())
    assert L.get_llm(role="coding").model_name == "qwen4-35b-a3b"
    assert not L.coding_using_fallback()
