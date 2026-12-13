import importlib
import time

import pytest

G = importlib.import_module("agent.orchestrator.coding_gpu")
W = importlib.import_module("agent.watcher.watcher")


def _ts(offset=0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + offset))


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("GPU_TARGETS", "ms-a:dep-a,ms-b:dep-b")


class Fake:
    """Kubernetes API の代役。path の前方一致で応答を返し、呼び出しを記録する。"""
    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def __call__(self, method, path, body=None, *a, **k):
        self.calls.append((method, path, body))
        for (m, prefix), resp in self.routes.items():
            if m == method and path.startswith(prefix):
                return resp
        return False, "404"


DEP = "/apis/apps/v1/namespaces/ai-model-serving/deployments/"
JOBS = "/apis/batch/v1/namespaces/ai-agent-platform/jobs"
CJ = "/apis/batch/v1/namespaces/ai-agent-platform/cronjobs/datamesh-watcher"
CRON = {"spec": {"jobTemplate": {"spec": {"template": {"spec": {
    "containers": [{"name": "w", "image": "img", "env": [{"name": "A", "value": "1"}]}], "serviceAccountName": "ai-agent-sa"}}}}}}


def test_ready_when_a_deployment_has_a_ready_replica(monkeypatch):
    f = Fake({("GET", DEP + "dep-a"): (True, {"status": {"readyReplicas": 0}}),
              ("GET", DEP + "dep-b"): (True, {"status": {"readyReplicas": 1}})})
    monkeypatch.setattr(G, "_k8s", f)
    assert G.status() == {"state": "ready", "deployment": "dep-b", "message": "Qwen4 は使えます"}


def test_starting_while_an_ensure_job_runs(monkeypatch):
    f = Fake({("GET", DEP): (True, {"status": {}}),
              ("GET", JOBS): (True, {"items": [{"metadata": {"creationTimestamp": _ts(-120)}, "status": {"active": 1}}]})})
    monkeypatch.setattr(G, "_k8s", f)
    s = G.status()
    assert s["state"] == "starting" and 100 <= s["elapsedSeconds"] <= 200


def test_failed_job_is_reported_for_a_while_then_forgotten(monkeypatch):
    job = lambda off: {"metadata": {"creationTimestamp": _ts(off)}, "status": {"conditions": [{"type": "Failed", "status": "True"}]}}
    f = Fake({("GET", DEP): (True, {"status": {}}), ("GET", JOBS): (True, {"items": [job(-60)]})})
    monkeypatch.setattr(G, "_k8s", f)
    assert G.status()["state"] == "failed"
    f.routes[("GET", JOBS)] = (True, {"items": [job(-7200)]})
    assert G.status()["state"] == "stopped"


def test_request_up_creates_one_ensure_job_from_the_cronjob(monkeypatch):
    f = Fake({("GET", DEP): (True, {"status": {}}), ("GET", JOBS): (True, {"items": []}),
              ("GET", CJ): (True, CRON), ("POST", JOBS): (True, {})})
    monkeypatch.setattr(G, "_k8s", f)
    assert G.request_up(100)["state"] == "starting"
    body = next(b for m, p, b in f.calls if m == "POST")
    c = body["spec"]["template"]["spec"]["containers"][0]
    env = {e["name"]: e["value"] for e in c["env"]}
    assert env["WATCHER_MODE"] == "ensure" and env["A"] == "1"
    assert float(env["ENSURE_HOURS"]) == G.MAX_HOURS          # 上限で切る
    assert body["spec"]["template"]["spec"]["restartPolicy"] == "Never"
    assert body["metadata"]["labels"][G.ENSURE_LABEL] == "true"


def test_request_up_does_nothing_when_already_ready_or_starting(monkeypatch):
    f = Fake({("GET", DEP + "dep-a"): (True, {"status": {"readyReplicas": 1}})})
    monkeypatch.setattr(G, "_k8s", f)
    assert G.request_up()["state"] == "ready"
    assert not [c for c in f.calls if c[0] == "POST"]


def test_request_up_reports_when_it_cannot_read_the_cronjob(monkeypatch):
    f = Fake({("GET", DEP): (True, {"status": {}}), ("GET", JOBS): (True, {"items": []})})
    monkeypatch.setattr(G, "_k8s", f)
    assert G.request_up()["state"] == "failed"


# ---- watcher: 期限切れの停止 ----
def test_reap_expired_scales_down_only_expired_targets(monkeypatch):
    monkeypatch.setattr(W, "TARGETS", [("ms-a", "dep-a"), ("ms-b", "dep-b")])
    ms = lambda off: (True, {"metadata": {"annotations": {W.EXPIRES: _ts(off)}}})
    f = Fake({("GET", W._MS_PATH.format(ms="ms-a")): ms(-10), ("GET", W._MS_PATH.format(ms="ms-b")): ms(3600),
              ("PATCH", ""): (True, {})})
    monkeypatch.setattr(W, "_k8s", f)
    W.reap_expired()
    scaled = [p for m, p, b in f.calls if m == "PATCH" and p.endswith("/scale")]
    assert any("dep-a/scale" in p for p in scaled) and any("ms-a/scale" in p for p in scaled)
    assert not any("dep-b" in p or "ms-b" in p for p in scaled)


def test_set_expiry_never_shortens_a_later_expiry(monkeypatch):
    later = _ts(10 * 3600)
    f = Fake({("GET", W._MS_PATH.format(ms="ms-a")): (True, {"metadata": {"annotations": {W.EXPIRES: later}}}),
              ("PATCH", ""): (True, {})})
    monkeypatch.setattr(W, "_k8s", f)
    W._set_expiry("ms-a", 1)
    patch = next(b for m, p, b in f.calls if m == "PATCH")
    assert patch["metadata"]["annotations"][W.EXPIRES] == later
    assert patch["metadata"]["annotations"]["datamesh-watcher/owner"] == W.ENSURE_OWNER


def test_ensure_main_fails_when_no_gpu_can_be_secured(monkeypatch):
    monkeypatch.setattr(W, "node_up", lambda: None)
    assert W.ensure_main() == 1


def test_ensure_main_sets_expiry_on_success(monkeypatch):
    monkeypatch.setattr(W, "TARGETS", [("ms-a", "dep-a")])
    monkeypatch.setattr(W, "MODEL_DEPLOY", "dep-a")
    monkeypatch.setattr(W, "node_up", lambda: "ms-a")
    monkeypatch.setattr(W, "gpu_up", lambda: True)
    got = []
    monkeypatch.setattr(W, "_set_expiry", lambda ms, h: got.append((ms, h)))
    assert W.ensure_main() == 0 and got == [("ms-a", 4.0)]


# ─── Qwen4 が無くても、Qwen3 が応答するなら、それで実施する (Qwen4 は起動しない) ──────────

def test_status_ready_with_qwen3_fallback_and_no_job(monkeypatch):
    fake = Fake({("GET", "/apis/apps/v1/namespaces/"): (True, {"status": {"readyReplicas": 0}})})
    monkeypatch.setattr(G, "_k8s", fake)
    L = importlib.import_module("agent.common.llm")
    monkeypatch.setattr(L, "coding_fallback", lambda: ("http://qwen3:8000/v1", "qwen3-32b", "k"))
    st = G.status()
    assert st["state"] == "ready" and st["fallback"] is True and "qwen3-32b" in st["message"]
    assert G.request_up()["state"] == "ready"
    assert not [c for c in fake.calls if c[0] == "POST"]        # Job を作らない (GPU を増やさない)


def test_status_stopped_when_no_fallback(monkeypatch):
    monkeypatch.setattr(G, "_k8s", Fake({("GET", "/apis/apps/v1/namespaces/"): (True, {"status": {}}),
                                         ("GET", "/apis/batch/v1/namespaces/"): (True, {"items": []})}))
    L = importlib.import_module("agent.common.llm")
    monkeypatch.setattr(L, "coding_fallback", lambda: None)
    assert G.status()["state"] == "stopped"
