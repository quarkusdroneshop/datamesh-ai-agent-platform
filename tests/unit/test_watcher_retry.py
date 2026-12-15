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


def test_expiry_goes_to_the_acquired_machineset_not_the_first_with_same_model(monkeypatch):
    """同じモデルを使う MachineSet が複数ある (g6e / p4d)。期限は、確保した MachineSet に付ける。"""
    from agent.watcher import watcher as W
    monkeypatch.setattr(W, "TARGETS", [("ms-g6e", "vllm-2a"), ("ms-p4d", "vllm-2a"), ("ms-other", "vllm-2b")])
    monkeypatch.setattr(W, "MODEL_DEPLOY", "vllm-2a")
    assert W._expiry_target("ms-p4d") == "ms-p4d"           # 自分が確保したもの

    replicas = {"ms-g6e": 0, "ms-p4d": 1}
    monkeypatch.setattr(W, "_k8s", lambda method, path, *a, **k: (True, {"spec": {"replicas": replicas[path.rsplit("/", 1)[1]]}}))
    assert W._expiry_target("") == "ms-p4d"                  # 既に増えていた (台数 1 以上) もの
