"""Workflow Tool (ランブック検証・完了条件の判定) の単体テスト。"""
import importlib
from pathlib import Path

import pytest
import yaml

W = importlib.import_module("tools.workflow.workflow_tools")

RUNBOOK_DIR = Path(__file__).resolve().parents[2] / "workflows" / "runbooks"


def _step(**over):
    s = {"id": "s1", "title": "t", "action": "a", "done_when": "d"}
    s.update(over)
    return s


# ─── ランブックの検証 ────────────────────────────────────────────────────────

def test_valid_runbook_has_no_errors():
    assert W.validate_runbook({"name": "x", "description": "d", "steps": [_step()]}) == []


def test_done_when_is_required():
    errs = W.validate_runbook({"name": "x", "description": "d", "steps": [_step(done_when="")]})
    assert any("done_when" in e for e in errs)


def test_duplicate_step_id_and_bad_approval_flag():
    rb = {"name": "x", "description": "d", "steps": [_step(), _step(requires_approval="yes")]}
    errs = W.validate_runbook(rb)
    assert any("重複" in e for e in errs) and any("requires_approval" in e for e in errs)


def test_non_mapping_runbook():
    assert W.validate_runbook(["x"])


@pytest.mark.parametrize("path", sorted(RUNBOOK_DIR.glob("*.yaml")), ids=lambda p: p.stem)
def test_shipped_runbooks_are_valid(path):
    rb = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert W.validate_runbook(rb) == []
    assert rb["name"] == path.stem


def test_changing_steps_require_approval():
    # クラスターを変更するアクション (apply_manifest / restart_deployment) のステップは承認必須
    for path in RUNBOOK_DIR.glob("*.yaml"):
        rb = yaml.safe_load(path.read_text(encoding="utf-8"))
        for st in rb["steps"]:
            action = str(st["action"])
            if action.strip() in ("apply_manifest", "restart_deployment", "scale_deployment"):
                assert st.get("requires_approval") is True, f"{path.stem}/{st['id']}"


def test_shipped_runbooks_do_not_use_3scale():
    for path in RUNBOOK_DIR.glob("*.yaml"):
        text = path.read_text(encoding="utf-8")
        # 「3scale の手順は使わない」という注意書き以外では言及しない
        for line in text.splitlines():
            if "3scale" in line.lower():
                assert "使わない" in line, f"{path.name}: {line}"


def test_get_runbook_rejects_bad_names(monkeypatch):
    r = W.get_runbook.invoke({"name": "../etc/passwd"})
    assert r["success"] is False


def test_get_runbook_not_found():
    assert W.get_runbook.invoke({"name": "no-such-runbook"})["success"] is False


def test_get_runbook_ok():
    r = W.get_runbook.invoke({"name": "incident-orders-up-stall"})
    assert r["success"] is True and r["runbook"]["steps"]


def test_list_runbooks_lists_shipped():
    names = {x["name"] for x in W.list_runbooks.invoke({})["runbooks"]}
    assert {"incident-orders-up-stall", "service-onboarding", "cluster-migration", "environment-bootstrap"} <= names


# ─── ロールアウトの完了条件 ──────────────────────────────────────────────────

def _deploy(replicas=2, ready=2, available=2, updated=2, gen=3, observed=3):
    return {"metadata": {"generation": gen}, "spec": {"replicas": replicas},
            "status": {"readyReplicas": ready, "availableReplicas": available, "updatedReplicas": updated,
                       "observedGeneration": observed}}


def test_rollout_done():
    assert W.analyze_rollout(_deploy())["done"] is True


@pytest.mark.parametrize("kw", [
    {"ready": 1}, {"available": 1}, {"updated": 1}, {"observed": 2},  # 更新途中・未観測
])
def test_rollout_not_done(kw):
    assert W.analyze_rollout(_deploy(**kw))["done"] is False


def test_scaled_to_zero_is_not_done():
    assert W.analyze_rollout(_deploy(replicas=0, ready=0, available=0, updated=0))["done"] is False


# ─── Connectivity Link の Policy ────────────────────────────────────────────

def _policy(name, **conds):
    return {"metadata": {"name": name},
            "status": {"conditions": [{"type": k, "status": v, "message": "m"} for k, v in conds.items()]}}


def test_policy_all_enforced():
    assert W.analyze_policy_status("authpolicies.kuadrant.io", [_policy("a", Accepted="True", Enforced="True")]) == []


def test_policy_not_enforced_and_missing():
    p = W.analyze_policy_status("tlspolicies.kuadrant.io", [_policy("t", Accepted="True", Enforced="False"), _policy("u")])
    got = {(x["name"], x["condition"], x["status"]) for x in p}
    assert got == {("t", "Enforced", "False"), ("u", "Accepted", "missing"), ("u", "Enforced", "missing")}
