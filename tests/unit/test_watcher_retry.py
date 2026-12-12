import importlib

import httpx
import pytest

W = importlib.import_module("agent.watcher.watcher")


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setattr(W.time, "sleep", lambda s: None)          # 待たない
    monkeypatch.setenv("WATCHER_RETRY_SECONDS", "1000")
    monkeypatch.setattr(W, "TOKEN", "t")
    monkeypatch.setattr(W, "CONSOLE", "http://console")


class _Resp:
    def __init__(self, code, body=None):
        self.status_code, self._b = code, body or {}
    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("x", request=httpx.Request("POST", "http://console"), response=self)
    def json(self):
        return self._b


def _seq(monkeypatch, outcomes):
    calls = []
    def fake(*a, **k):
        calls.append(1)
        o = outcomes[min(len(calls) - 1, len(outcomes) - 1)]
        if isinstance(o, Exception):
            raise o
        return o
    monkeypatch.setattr(W.httpx, "post", fake)
    return calls


def test_recovers_after_console_comes_back(monkeypatch):
    calls = _seq(monkeypatch, [httpx.ConnectError("refused"), httpx.ConnectError("refused"), _Resp(200, {"open": 0})])
    assert W.post("/api/watch/k8s", {}) == {"open": 0}
    assert len(calls) == 3


def test_retries_on_503_during_rollout(monkeypatch):
    calls = _seq(monkeypatch, [_Resp(503), _Resp(200, {"ok": 1})])
    assert W.post("/x", {}) == {"ok": 1} and len(calls) == 2


def test_auth_error_is_not_retried(monkeypatch):
    calls = _seq(monkeypatch, [_Resp(401)])
    with pytest.raises(httpx.HTTPStatusError):
        W.post("/x", {})
    assert len(calls) == 1                                          # 401 は、待っても直らない


def test_gives_up_after_deadline(monkeypatch):
    monkeypatch.setenv("WATCHER_RETRY_SECONDS", "0")
    calls = _seq(monkeypatch, [httpx.ConnectError("refused")])
    with pytest.raises(httpx.ConnectError):
        W.post("/x", {})
    assert len(calls) == 1


def test_open_proposal_titles_retries(monkeypatch):
    seq = [httpx.ConnectError("refused"), _Resp(200, {"proposals": [{"title": "a", "status": "open"}, {"title": "b", "status": "approved"}]})]
    n = []
    def fake_get(*a, **k):
        n.append(1)
        o = seq[min(len(n) - 1, 1)]
        if isinstance(o, Exception):
            raise o
        return o
    monkeypatch.setattr(W.httpx, "get", fake_get)
    assert W.open_proposal_titles() == ["a"]
