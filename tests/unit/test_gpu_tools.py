"""チャットの GPU ツール (状態・確保・延長・停止)。Kubernetes API は、代役で置き換える。"""
import importlib
import time

import pytest

T = importlib.import_module("tools.gpu.gpu_tools")
G = importlib.import_module("agent.orchestrator.coding_gpu")


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("GPU_TARGETS", "ms-a:dep-a, ms-b:dep-b")


class Cluster:
    """MachineSet / Deployment の代役。(method, path) → 応答。PATCH は記録する。"""

    def __init__(self, machinesets):
        self.ms = machinesets          # name -> dict(replicas, owner, expires, type)
        self.patches = []

    def __call__(self, method, path, body=None):
        if method == "GET" and "/machinesets/" in path:
            name = path.rsplit("/", 1)[1]
            m = self.ms[name]
            ann = {}
            if m.get("owner"):
                ann[T.OWNER] = m["owner"]
            if m.get("expires"):
                ann[T.EXPIRES] = m["expires"]
            return True, {"metadata": {"annotations": ann},
                          "spec": {"replicas": m["replicas"], "template": {"spec": {"providerSpec": {"value": {"instanceType": m.get("type", "g6e.12xlarge")}}}}},
                          "status": {"readyReplicas": m["replicas"]}}
        if method == "PATCH":
            self.patches.append((path, body))
            return True, {}
        return False, "unexpected"


def _use(monkeypatch, cluster):
    monkeypatch.setattr(T, "_call", cluster)
    monkeypatch.setattr(G, "status", lambda: {"state": "ready"})


def test_status_idle(monkeypatch):
    _use(monkeypatch, Cluster({"ms-a": {"replicas": 0}, "ms-b": {"replicas": 0}}))
    r = T.gpu_status.invoke({})
    assert r["success"] and r["active"] == [] and "課金は発生していません" in r["message"]


def test_status_shows_active_and_expiry(monkeypatch):
    _use(monkeypatch, Cluster({"ms-a": {"replicas": 1, "owner": "coding-ensure", "expires": "2026-12-14T16:03:03Z"}, "ms-b": {"replicas": 0}}))
    r = T.gpu_status.invoke({})
    assert [a["machineset"] for a in r["active"]] == ["ms-a"] and "2026-12-14T16:03:03Z" in r["message"]


@pytest.mark.parametrize("h", [0, -1, 13, 100])
def test_hours_out_of_range_is_rejected(monkeypatch, h):
    _use(monkeypatch, Cluster({"ms-a": {"replicas": 0}, "ms-b": {"replicas": 0}}))
    for t in (T.gpu_up, T.gpu_extend):
        assert t.invoke({"hours": h})["success"] is False


def test_up_requests_ensure_job(monkeypatch):
    _use(monkeypatch, Cluster({"ms-a": {"replicas": 0}, "ms-b": {"replicas": 0}}))
    got = []
    monkeypatch.setattr(G, "request_up", lambda h=None: got.append(h) or {"state": "starting", "message": "起動を要求しました"})
    r = T.gpu_up.invoke({"hours": 6})
    assert r["success"] and got == [6.0] and "自動停止" in r["note"]


def test_up_failure_is_reported(monkeypatch):
    _use(monkeypatch, Cluster({"ms-a": {"replicas": 0}, "ms-b": {"replicas": 0}}))
    monkeypatch.setattr(G, "request_up", lambda h=None: {"state": "failed", "message": "要求できません"})
    assert T.gpu_up.invoke({"hours": 4})["success"] is False


def test_extend_only_touches_ensure_owned(monkeypatch):
    c = Cluster({"ms-a": {"replicas": 1, "owner": "coding-ensure"}, "ms-b": {"replicas": 1, "owner": "claude-manual"}})
    _use(monkeypatch, c)
    r = T.gpu_extend.invoke({"hours": 8})
    assert r["success"] and r["extended"] == ["ms-a"]
    path, body = c.patches[0]
    assert path.endswith("/machinesets/ms-a")
    exp = time.mktime(time.strptime(body["metadata"]["annotations"][T.EXPIRES], "%Y-%m-%dT%H:%M:%SZ")) - time.timezone
    assert abs(exp - (time.time() + 8 * 3600)) < 5


def test_extend_without_active_gpu_fails(monkeypatch):
    _use(monkeypatch, Cluster({"ms-a": {"replicas": 0}, "ms-b": {"replicas": 0}}))
    assert T.gpu_extend.invoke({"hours": 4})["success"] is False


def test_down_scales_model_then_machineset_and_skips_manual(monkeypatch):
    c = Cluster({"ms-a": {"replicas": 1, "owner": "coding-ensure"}, "ms-b": {"replicas": 1, "owner": "claude-manual"}})
    _use(monkeypatch, c)
    r = T.gpu_down.invoke({})
    assert r["success"] and r["stopped"] == ["ms-a"] and r["skipped"] == ["ms-b"]
    paths = [p for p, _ in c.patches]
    assert paths[0].endswith("/deployments/dep-a/scale") and paths[1].endswith("/machinesets/ms-a/scale")
    assert all("ms-b" not in p and "dep-b" not in p for p in paths)


def test_down_when_nothing_is_running(monkeypatch):
    _use(monkeypatch, Cluster({"ms-a": {"replicas": 0}, "ms-b": {"replicas": 0}}))
    r = T.gpu_down.invoke({})
    assert r["success"] and r["stopped"] == []


def test_gpu_tools_need_approval_and_admin():
    agent = importlib.import_module("agent.workflow-agent.agent")
    for name in ("gpu_up", "gpu_extend", "gpu_down"):
        assert name in agent.APPROVAL_REQUIRED_TOOLS
    assert "gpu_status" not in agent.APPROVAL_REQUIRED_TOOLS
    P = importlib.import_module("agent.orchestrator.policy")
    assert {"gpu_up", "gpu_extend", "gpu_down"} <= set(P.DEFAULT_POLICY["admin_only"])
