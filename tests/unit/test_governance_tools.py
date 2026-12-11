"""Governance Tool の判定ロジック (純粋関数) の単体テスト。"""
import importlib

G = importlib.import_module("tools.governance.governance_tools")


def _deployment(env):
    return {"metadata": {"name": "counter"},
            "spec": {"template": {"spec": {"containers": [{"name": "app", "env": env}]}}}}


def _cm_env(name, cm, key, optional=False):
    ref = {"name": cm, "key": key}
    if optional:
        ref["optional"] = True
    return {"name": name, "valueFrom": {"configMapKeyRef": ref}}


# ─── 必須設定の漏れ ──────────────────────────────────────────────────────────

def test_missing_configmap_key_is_high():
    # 過去事例: droneshop-config に APICURIO_REGISTRY_URL が無い
    d = _deployment([_cm_env("APICURIO_REGISTRY_URL", "droneshop-config", "APICURIO_REGISTRY_URL")])
    f = G.analyze_env_refs(d, {"droneshop-config": {"KAFKA_BOOTSTRAP_URLS": "x"}}, {})
    assert [x["rule"] for x in f] == ["config-key-missing"]
    assert f[0]["severity"] == "high"


def test_empty_value_is_medium():
    d = _deployment([_cm_env("A", "cfg", "A")])
    f = G.analyze_env_refs(d, {"cfg": {"A": "  "}}, {})
    assert f[0]["rule"] == "config-value-empty" and f[0]["severity"] == "medium"


def test_missing_configmap_and_secret():
    d = _deployment([
        _cm_env("A", "nocfg", "A"),
        {"name": "S", "valueFrom": {"secretKeyRef": {"name": "nosecret", "key": "k"}}},
    ])
    rules = {x["rule"] for x in G.analyze_env_refs(d, {}, {})}
    assert rules == {"config-ref-missing", "secret-ref-missing"}


def test_secret_key_missing():
    d = _deployment([{"name": "S", "valueFrom": {"secretKeyRef": {"name": "sec", "key": "pw"}}}])
    f = G.analyze_env_refs(d, {}, {"sec": {"other"}})
    assert f[0]["rule"] == "secret-key-missing"


def test_optional_refs_are_ignored():
    d = _deployment([_cm_env("A", "cfg", "A", optional=True)])
    assert G.analyze_env_refs(d, {"cfg": {}}, {}) == []


def test_all_ok_passes():
    d = _deployment([_cm_env("A", "cfg", "A")])
    assert G.analyze_env_refs(d, {"cfg": {"A": "v"}}, {}) == []
    assert G._verdict([]) == "PASS"


# ─── catalog-info.yaml ───────────────────────────────────────────────────────

def _catalog(**over):
    c = {
        "metadata": {"name": "quarkusdroneshop-web", "annotations": {
            "backstage.io/kubernetes-id": "quarkusdroneshop-web",
            "backstage.io/kubernetes-label-selector": "app.kubernetes.io/instance=quarkusdroneshop-web",
            "tekton.dev/cicd": "true",
        }},
        "spec": {"owner": "user:default/x", "lifecycle": "production", "system": "a-cluster"},
    }
    for k, v in over.items():
        c[k] = v
    return c


def test_valid_catalog_passes():
    assert G.validate_catalog_info(_catalog()) == []


def test_tekton_enabled_alone_is_not_enough():
    c = _catalog()
    c["metadata"]["annotations"].pop("tekton.dev/cicd")
    c["metadata"]["annotations"]["rhdh.redhat.com/tekton-enabled"] = "true"
    rules = [x["rule"] for x in G.validate_catalog_info(c)]
    assert "tekton-cicd-annotation" in rules


def test_missing_spec_fields():
    c = _catalog(spec={"owner": "x"})
    rules = [x["rule"] for x in G.validate_catalog_info(c)]
    assert rules.count("catalog-spec-missing") == 2  # lifecycle, system


def test_label_mismatch_with_deployment():
    f = G.validate_catalog_info(_catalog(), {"app.kubernetes.io/instance": "web"})
    assert [x["rule"] for x in f] == ["topology-label-mismatch"]


def test_label_match_with_deployment():
    assert G.validate_catalog_info(_catalog(), {"app.kubernetes.io/instance": "quarkusdroneshop-web"}) == []


# ─── 仕様とテストの対応 ──────────────────────────────────────────────────────

def _spec(**over):
    s = {
        "feature": "reward-point-grant",
        "functional_requirements": [{"id": "FR-1", "text": "t"}],
        "preconditions": [{"id": "PRE-1", "text": "t"}],
        "postconditions": [{"id": "POST-1", "text": "t"}, {"id": "POST-2", "text": "t"}],
        "acceptance_examples": [{"given": "g", "when": "w", "then": "t"}],
        "open_questions": [],
    }
    s.update(over)
    return s


def test_untested_postcondition_is_reported():
    f = G.analyze_spec_coverage(_spec(), {"T.java": "// POST-1 PRE-1"})
    assert [(x["rule"], "POST-2" in x["detail"]) for x in f] == [("spec-untested", True)]


def test_full_coverage_passes():
    assert G.analyze_spec_coverage(_spec(), {"T.java": "POST-1 POST-2 PRE-1"}) == []


def test_empty_required_section_and_open_questions():
    f = G.analyze_spec_coverage(_spec(postconditions=[], open_questions=["取消は?"]), {"T.java": "PRE-1"})
    rules = {x["rule"] for x in f}
    assert rules == {"spec-section-empty", "spec-open-question"}


def test_id_prefix_is_not_confused():
    # POST-1 は POST-10 の中には含まれない扱い (\b で区切る)
    f = G.analyze_spec_coverage(_spec(postconditions=[{"id": "POST-1"}]), {"T.java": "POST-10 PRE-1"})
    assert [x["rule"] for x in f] == ["spec-untested"]
    assert "POST-1" in f[0]["detail"]


def test_sorted_by_severity():
    fs = [G._finding("low", "a", "t", "d", "f"), G._finding("high", "b", "t", "d", "f")]
    assert [x["severity"] for x in G._sorted(fs)] == ["high", "low"]
