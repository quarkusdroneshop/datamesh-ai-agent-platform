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
    env = {e["name"]: e.get("value") for e in c["env"]}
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


# ─── 容量不足のときの再試行 (全ての候補が駄目でも、待って、先頭から試し直す) ──────────────────

def test_ensure_main_retries_until_a_node_is_secured(monkeypatch):
    monkeypatch.setenv("ENSURE_MAX_ATTEMPTS", "4")
    monkeypatch.setenv("ENSURE_RETRY_MINUTES", "20")
    results = iter([None, None, "ms-a"])
    monkeypatch.setattr(W, "node_up", lambda: next(results))
    monkeypatch.setattr(W, "gpu_up", lambda: True)
    monkeypatch.setattr(W, "_set_expiry", lambda ms, h: None)
    monkeypatch.setattr(W, "TARGETS", [("ms-a", "dep-a")])
    monkeypatch.setattr(W, "MODEL_DEPLOY", "dep-a")
    slept = []
    monkeypatch.setattr(W.time, "sleep", lambda sec: slept.append(sec))
    assert W.ensure_main() == 0
    assert slept == [1200, 1200]          # 2 回失敗 → 20 分待つ × 2 → 3 回目で確保


def test_ensure_main_gives_up_after_max_attempts(monkeypatch):
    monkeypatch.setenv("ENSURE_MAX_ATTEMPTS", "3")
    monkeypatch.setenv("ENSURE_RETRY_MINUTES", "5")
    calls = []
    monkeypatch.setattr(W, "node_up", lambda: calls.append(1))     # 常に None
    slept = []
    monkeypatch.setattr(W.time, "sleep", lambda sec: slept.append(sec))
    assert W.ensure_main() == 1
    assert len(calls) == 3 and slept == [300, 300]    # 最後の失敗のあとは、待たない


def test_ensure_main_defaults_to_a_single_attempt(monkeypatch):
    monkeypatch.delenv("ENSURE_MAX_ATTEMPTS", raising=False)
    calls = []
    monkeypatch.setattr(W, "node_up", lambda: calls.append(1))
    monkeypatch.setattr(W.time, "sleep", lambda sec: pytest.fail("待ってはいけない"))
    assert W.ensure_main() == 1 and len(calls) == 1


def test_retry_policy_and_deadline(monkeypatch):
    monkeypatch.setenv("ENSURE_MAX_ATTEMPTS", "6")
    monkeypatch.setenv("ENSURE_RETRY_MINUTES", "20")
    monkeypatch.setenv("ENSURE_APAC", "0")
    assert G.retry_policy() == (6, 20.0)
    # 1 回 5400 秒 + 再試行 5 回 × (待ち 1200 秒 + 余裕 900 秒)
    assert G.deadline_seconds(6, 20.0) == 5400 + 5 * 2100
    # APAC への切り替えを許すときは、試行ごとに、確保と応答待ち (3600 + 900 秒) を足す
    monkeypatch.setenv("ENSURE_APAC", "auto")
    monkeypatch.delenv("GPU_REMOTE_READY_TIMEOUT", raising=False)
    assert G.deadline_seconds(6, 20.0) == 5400 + 5 * 2100 + 6 * 4500
    monkeypatch.setenv("ENSURE_MAX_ATTEMPTS", "999")
    assert G.retry_policy()[0] == 24      # 上限


def test_request_up_passes_retry_settings_to_the_job(monkeypatch):
    monkeypatch.setenv("ENSURE_MAX_ATTEMPTS", "3")
    monkeypatch.setenv("ENSURE_RETRY_MINUTES", "10")
    monkeypatch.setenv("ENSURE_APAC", "0")
    cj = {"spec": {"jobTemplate": {"spec": {"template": {"spec": {"containers": [{"env": [
        {"name": "ENSURE_MAX_ATTEMPTS", "value": "old"}]}]}}}}}}
    fake = Fake({("GET", "/apis/batch/v1/namespaces/"): (True, cj), ("POST", ""): (True, {})})
    monkeypatch.setattr(G, "_k8s", fake)
    monkeypatch.setattr(G, "status", lambda: {"state": "stopped"})
    G.request_up(2)
    job = next(b for m, p, b in fake.calls if m == "POST")
    env = {e["name"]: e.get("value") for e in job["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert env["ENSURE_MAX_ATTEMPTS"] == "3" and env["ENSURE_RETRY_MINUTES"] == "10.0"
    assert job["spec"]["activeDeadlineSeconds"] == 5400 + 2 * (600 + 900)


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
