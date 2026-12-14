from types import SimpleNamespace

from agent.orchestrator.approval import approval_reply


def _m(t):
    return SimpleNamespace(content=t)


def test_reply_from_result():
    assert approval_reply({"messages": [_m("a"), _m("PR 作成")], "requires_approval": True}) == ("PR 作成", True)


def test_none_result_falls_back_to_saved_state():
    assert approval_reply(None, {"messages": [_m("保存済み")]}) == ("保存済み", False)


def test_empty_messages_falls_back():
    assert approval_reply({"messages": []}, {"messages": [_m("x")], "requires_approval": True}) == ("x", True)


def test_nothing_available_does_not_raise():
    assert approval_reply(None, None) == ("", False)
