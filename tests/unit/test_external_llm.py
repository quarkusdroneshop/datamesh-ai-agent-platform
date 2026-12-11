"""外部 LLM API に送る前の検査と監査 (ADR-0007)。外部とは通信しない。"""
import sys
import types

import pytest

from agent.common import external_llm as E
from agent.orchestrator import guardrails

AWS = "AKIAABCDEFGHIJKLMNOP"
GH = "ghp_" + "a" * 36
CARD = "4111 1111 1111 1111"          # Luhn に通るテスト用のカード番号


@pytest.fixture
def audits(monkeypatch):
    rec = []
    monkeypatch.setattr(E, "audit", lambda event, actor="", outcome="ok", **f: rec.append({"event": event, "actor": actor, "outcome": outcome, **f}))
    return rec


# ─── 検査 ────────────────────────────────────────────────────────────────────

def test_scan_text_counts_without_returning_values():
    f = guardrails.scan_text(f"key {AWS} and {GH}, mail a@b.co, tel 03-1234-5678, card {CARD}")
    assert f["secret:aws_access_key"] == 1 and f["secret:github_token"] == 1
    assert f["pii:email"] == 1 and f["pii:phone"] == 1 and f["pii:card"] == 1
    assert guardrails.scan_text("") == {} and guardrails.scan_text("ふつうの仕様です") == {}


def test_scan_ignores_guardrail_mode(monkeypatch):
    monkeypatch.setenv("GUARDRAIL_MODE", "off")                 # チャットのガードレールを切っても、外部送信の検査は止めない
    assert "secret:aws_access_key" in guardrails.scan_text(AWS)
    with pytest.raises(E.ExternalLLMBlocked):
        E.check_and_audit(AWS, actor="u")


@pytest.mark.parametrize("text", [f"aws {AWS}", f"token {GH}", "password = 'supersecretvalue99'",
                                  "-----BEGIN RSA PRIVATE KEY-----", f"card {CARD}"])
def test_blocks_secrets_and_cards(audits, text):
    with pytest.raises(E.ExternalLLMBlocked):
        E.check_and_audit(text, actor="alice", model="m", purpose="coding")
    assert audits[0]["outcome"] == "denied"


def test_pii_email_phone_is_recorded_not_blocked(audits):
    E.check_and_audit("author: dev@example.com tel 03-1234-5678", actor="alice", model="m")
    assert audits[0]["outcome"] == "ok" and "pii:email=1" in audits[0]["detected"]


def test_clean_text_passes(audits):
    E.check_and_audit("FR-1 注文完了時にポイントを付与する", actor="alice", model="claude-sonnet-5-5", purpose="coding")
    a = audits[0]
    assert a["event"] == "external_llm_call" and a["outcome"] == "ok" and a["destination"] == "anthropic"
    assert a["model"] == "claude-sonnet-5-5" and a["detected"] == ""


# ─── 監査に本文を残さない ────────────────────────────────────────────────────

def test_audit_has_no_body_or_matched_value(audits):
    body = f"仕様の本文です。 {AWS}"
    with pytest.raises(E.ExternalLLMBlocked) as ex:
        E.check_and_audit(body, actor="alice")
    dumped = str(audits[0])
    assert AWS not in dumped and "仕様の本文" not in dumped          # 本文も、一致した値も残さない
    assert AWS not in str(ex.value)                                  # 利用者に見せる文にも出さない
    assert audits[0]["chars"] == len(body) and len(audits[0]["sha256"]) == 16
    assert "aws_access_key=1" in audits[0]["detected"]


def test_real_audit_sanitizer_does_not_mask_detected():
    """実際の audit() を通しても、検知の種類と件数が潰れない (キー名による伏せ字に当たらない)。"""
    from agent.orchestrator import audit as A
    out = A.sanitize({"detected": "aws_access_key=1", "destination": "anthropic", "sha256": "abc"})
    assert out["detected"] == "aws_access_key=1" and out["sha256"] == "abc"


# ─── メッセージの文字列化 ────────────────────────────────────────────────────

def test_messages_to_text_covers_blocks_and_tool_call_args():
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
    msgs = [HumanMessage(content="仕様を実装して"),
            AIMessage(content=[{"type": "text", "text": "書きます"}], tool_calls=[{"name": "write_file", "args": {"content": f"k={AWS}"}, "id": "1"}]),
            ToolMessage(content="ビルド出力", tool_call_id="1")]
    t = E.messages_to_text(msgs)
    assert "仕様を実装して" in t and "書きます" in t and "ビルド出力" in t
    assert AWS in t                                                    # ツール呼び出しの引数に書かれた秘密も、検査の対象


# ─── Coding Agent の Claude クライアント ─────────────────────────────────────

@pytest.fixture
def fake_anthropic(monkeypatch):
    calls = []

    class ChatAnthropic:
        def __init__(self, **kw):
            self.model = kw["model"]

        def _generate(self, messages, *a, **k):
            calls.append(messages)
            return "generated"

    mod = types.ModuleType("langchain_anthropic")
    mod.ChatAnthropic = ChatAnthropic
    monkeypatch.setitem(sys.modules, "langchain_anthropic", mod)
    monkeypatch.setenv("CODING_LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("CODING_ANTHROPIC_API_KEY", "k")
    return calls


def test_claude_client_checks_before_sending(fake_anthropic, audits):
    from langchain_core.messages import HumanMessage
    from agent.common import llm as L
    c = L.get_llm(role="coding")
    assert c._generate([HumanMessage(content="きれいな仕様")]) == "generated"
    assert len(fake_anthropic) == 1 and audits[-1]["outcome"] == "ok" and audits[-1]["purpose"] == "coding"
    with pytest.raises(E.ExternalLLMBlocked):
        c._generate([HumanMessage(content=f"token {GH}")])
    assert len(fake_anthropic) == 1                                    # 止めたので、送っていない
    assert audits[-1]["outcome"] == "denied"


# ─── watcher ─────────────────────────────────────────────────────────────────

def test_watcher_does_not_post_when_blocked(monkeypatch, audits):
    try:
        from agent.watcher import watcher as W
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"watcher を import できません: {e}")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    posted = []
    monkeypatch.setattr(W.httpx, "post", lambda *a, **k: posted.append(1))
    with pytest.raises(E.ExternalLLMBlocked):
        W._chat_claude(f"差分: password = 'supersecretvalue99' {AWS}")
    assert posted == [] and audits[-1]["actor"] == "watcher" and audits[-1]["outcome"] == "denied"


# ─── graph: 止めたときは、理由を返して止まる ─────────────────────────────────

def test_graph_returns_notice_without_retry(monkeypatch):
    try:
        from agent.orchestrator import graph as G
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"graph を import できません: {e}")
    from langchain_core.messages import HumanMessage
    n = {"c": 0}

    class LLM:
        def bind_tools(self, tools):
            return self

        def invoke(self, messages):
            n["c"] += 1
            raise E.ExternalLLMBlocked("外部の AI サービスに送る内容に、秘密情報が含まれていたため、送信を止めました。")

    monkeypatch.setattr(G, "get_llm", lambda **k: LLM())
    out = G._invoke_subagent("coding", False, 2048, [HumanMessage(content="実装して")])
    assert n["c"] == 1                                                  # 縮小して再試行しない
    assert "送信を止めました" in out[-1].content and "承認" not in out[-1].content   # 承認待ちと誤判定されない
