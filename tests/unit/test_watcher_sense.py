import importlib

import httpx
import pytest

W = importlib.import_module("agent.watcher.watcher")


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(W, "TOKEN", "t")
    monkeypatch.setattr(W, "CONSOLE", "http://console")


class _Resp:
    def __init__(self, body, code=200):
        self._b, self.status_code = body, code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("x", request=httpx.Request("GET", "http://x"), response=self)

    def json(self):
        return self._b


def test_snapshot_registry_maps_id_to_modified(monkeypatch):
    monkeypatch.setenv("ASITE_REGISTRY_URL", "http://reg/")
    seen = []
    monkeypatch.setattr(W.httpx, "get", lambda url, **k: (seen.append(url), _Resp({"artifacts": [{"id": "orders-in-value", "modifiedOn": "2026-12-22T00:00:00Z"}, {"id": "x", "modifiedBy": "u"}]}))[1])
    assert W.snapshot_registry("asite") == {"orders-in-value": "2026-12-22T00:00:00Z", "x": "u"}
    assert seen[0].startswith("http://reg/apis/registry/v2/search/artifacts")


def test_snapshot_registry_returns_none_when_unset_or_failing(monkeypatch):
    monkeypatch.delenv("BSITE_REGISTRY_URL", raising=False)
    assert W.snapshot_registry("bsite") is None
    monkeypatch.setenv("CSITE_REGISTRY_URL", "http://reg")
    monkeypatch.setattr(W.httpx, "get", lambda *a, **k: _Resp({}, 503))
    assert W.snapshot_registry("csite") is None


def test_sense_posts_k8s_and_registry_per_site_without_llm_or_chat(monkeypatch):
    posts = []
    seen = []
    monkeypatch.setattr(W, "snapshot_site", lambda s, light=False: (seen.append(light), {"routes": [], "deployments": []})[1])
    monkeypatch.setattr(W, "snapshot_registry", lambda s: {"a": "1"} if s != "bsite" else None)
    monkeypatch.setattr(W, "snapshot_topics", lambda s: ["t1", "t2"] if s == "asite" else None)
    monkeypatch.setattr(W, "post", lambda path, body: posts.append((path, body)) or {})
    monkeypatch.setattr(W, "report_to_chat", lambda *a, **k: pytest.fail("sense は AI チャットに報告しない"))
    monkeypatch.setattr(W, "enrich_with_llm", lambda *a, **k: pytest.fail("sense は LLM を使わない"))
    monkeypatch.setenv("WATCHER_MODE", "sense")
    assert W.main() == 0
    assert seen == [True, True, True]                # sense は軽い取得 (light=True) だけ使う
    assert [p for p, _ in posts].count("/api/watch/k8s") == 3
    regs = [b for p, b in posts if p == "/api/watch/registry"]
    tops = [b for p, b in posts if p == "/api/watch/topics"]
    assert tops == [{"site": "A", "topics": ["t1", "t2"]}]           # 取れなかったサイトは送らない
    assert [b["site"] for b in regs] == ["A", "C"] and regs[0]["artifacts"] == {"a": "1"}      # 取れなかった B は送らない


def test_sense_fails_without_token_and_when_every_site_fails(monkeypatch):
    monkeypatch.setattr(W, "TOKEN", "")
    assert W.sense_main() == 1
    monkeypatch.setattr(W, "TOKEN", "t")
    monkeypatch.setattr(W, "snapshot_site", lambda s, light=False: None)
    monkeypatch.setattr(W, "snapshot_registry", lambda s: None)
    assert W.sense_main() == 1


def test_light_snapshot_skips_heavy_display_data(monkeypatch):
    monkeypatch.setattr(W, "_site_api_get", lambda site, path: (True, {"items": []}))
    for f in ("_connectors", "_postgres", "_lakekeeper"):
        monkeypatch.setattr(W, f, lambda site, _f=f: pytest.fail(_f + " は軽い取得では呼ばない"))
    snap = W.snapshot_site("asite", light=True)
    assert set(snap) == {"site", "routes", "deployments"}
    monkeypatch.setattr(W, "_connectors", lambda site: [{"name": "c"}])
    monkeypatch.setattr(W, "_postgres", lambda site: [{"name": "p"}])
    monkeypatch.setattr(W, "_lakekeeper", lambda site: [{"name": "l"}])
    assert {"connectors", "postgres", "lakekeeper"} <= set(W.snapshot_site("asite"))      # 既定 (重い) 取得は、従来どおり


def test_snapshot_topics_none_when_unset_failing_or_empty(monkeypatch):
    import sys, types
    monkeypatch.delenv("ASITE_KAFKA_BOOTSTRAP", raising=False)
    assert W.snapshot_topics("asite") is None
    monkeypatch.setenv("ASITE_KAFKA_BOOTSTRAP", "h:9094")

    class C:
        topics = {}
        def __init__(self, conf): pass
        def list_topics(self, timeout): return types.SimpleNamespace(topics=C.topics)
        def close(self): pass
    monkeypatch.setitem(sys.modules, "confluent_kafka", types.SimpleNamespace(Consumer=C))
    assert W.snapshot_topics("asite") is None                  # 空は送らない (全部が消えたと誤検知しないため)
    C.topics = {"b": 1, "a": 1}
    assert W.snapshot_topics("asite") == ["a", "b"]

    class Bad(C):
        def list_topics(self, timeout): raise RuntimeError("down")
    monkeypatch.setitem(sys.modules, "confluent_kafka", types.SimpleNamespace(Consumer=Bad))
    assert W.snapshot_topics("asite") is None


def test_snapshot_display_has_no_routes_or_deployments(monkeypatch):
    monkeypatch.setattr(W, "_connectors", lambda s: [{"name": "c"}])
    monkeypatch.setattr(W, "_postgres", lambda s: None)
    monkeypatch.setattr(W, "_lakekeeper", lambda s: [{"name": "l"}])
    snap = W.snapshot_display("asite")
    assert snap == {"site": "A", "connectors": [{"name": "c"}], "lakekeeper": [{"name": "l"}]}
    monkeypatch.setattr(W, "_connectors", lambda s: None)
    monkeypatch.setattr(W, "_lakekeeper", lambda s: None)
    assert W.snapshot_display("asite") is None


def test_enrich_posts_display_only_runs_llm_and_reports(monkeypatch):
    posts, calls = [], []
    monkeypatch.setattr(W, "reap_expired", lambda: None)
    monkeypatch.setattr(W, "snapshot_display", lambda s: {"site": W.SITES[s], "postgres": [{"name": "p"}]} if s != "bsite" else None)
    monkeypatch.setattr(W, "snapshot_site", lambda *a, **k: pytest.fail("enrich は k8s の差分用の取得をしない"))
    monkeypatch.setattr(W, "post", lambda path, body: posts.append((path, body)) or {})
    monkeypatch.setattr(W, "enrich_with_llm", lambda: calls.append("llm"))
    monkeypatch.setattr(W, "gpu_summary", lambda: [])
    monkeypatch.setattr(W, "open_proposal_titles", lambda: [])
    monkeypatch.setattr(W, "report_to_chat", lambda res, **k: calls.append(("chat", k.get("failed"))))
    monkeypatch.setenv("WATCHER_USE_LLM", "1")
    monkeypatch.setenv("WATCHER_MODE", "enrich")
    assert W.main() == 0
    assert [b["site"] for _, b in posts] == ["A", "C"] and all("routes" not in b and "deployments" not in b for _, b in posts)
    assert calls == ["llm", ("chat", False)]


def test_enrich_survives_llm_step_failure(monkeypatch):
    seen = []
    monkeypatch.setattr(W, "reap_expired", lambda: None)
    monkeypatch.setattr(W, "snapshot_display", lambda s: {"site": W.SITES[s], "postgres": [{"name": "p"}]})
    monkeypatch.setattr(W, "post", lambda path, body: {})
    monkeypatch.setattr(W, "enrich_with_llm", lambda: (_ for _ in ()).throw(httpx.ConnectError("console down")))
    monkeypatch.setattr(W, "gpu_summary", lambda: [])
    monkeypatch.setattr(W, "open_proposal_titles", lambda: [])
    monkeypatch.setattr(W, "report_to_chat", lambda res, **k: seen.append((res, k.get("failed"))))
    monkeypatch.setenv("WATCHER_USE_LLM", "1")
    assert W.enrich_main() == 0                                       # 送信は済んでいるので、ジョブは成功
    assert any("LLM での補強に失敗" in r for r in seen[0][0]) and seen[0][1] is False
