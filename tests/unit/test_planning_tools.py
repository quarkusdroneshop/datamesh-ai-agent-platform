"""Planning Tool (仕様ドラフトの検査・保存) の単体テスト。"""
import importlib
from pathlib import Path

import pytest
import yaml

P = importlib.import_module("tools.planning.planning_tools")
C = importlib.import_module("tools.coding.coding_tools")


def _spec(**over):
    s = {
        "feature": "reward-point-grant",
        "target_service": "quarkusdroneshop-counter",
        "summary": "s",
        "functional_requirements": [{"id": "FR-1", "text": "付与する"}],
        "preconditions": [{"id": "PRE-1", "text": "orderId がある", "on_violation": "DLQ"}],
        "postconditions": [{"id": "POST-1", "text": "残高が増える"}],
        "invariants": ["残高は負にならない"],
        "acceptance_examples": [{"given": "g", "when": "w", "then": "t"}],
        "non_functional": {"performance": "なし", "security": "s", "observability": "o"},
        "contracts": {"events": "なし", "apis": "なし"},
        "open_questions": [],
    }
    s.update(over)
    return s


def _y(spec):
    return yaml.safe_dump(spec, allow_unicode=True)


@pytest.fixture
def specs_dir(monkeypatch, tmp_path):
    d = tmp_path / "specs"
    monkeypatch.setattr(P, "_SPECS_DIR", d)
    monkeypatch.setattr(P, "_resolve_safe", lambda p: (True, Path(p)))
    return d


# ─── 検査 ────────────────────────────────────────────────────────────────────

def test_clean_draft_has_no_warnings():
    assert P.lint_spec_draft(_spec()) == []


def test_precondition_without_on_violation_warns():
    s = _spec(preconditions=[{"id": "PRE-1", "text": "t"}])
    assert any("on_violation" in w for w in P.lint_spec_draft(s))


def test_bad_and_duplicate_ids_warn():
    s = _spec(postconditions=[{"id": "POST-1", "text": "a"}, {"id": "POST-1", "text": "b"}, {"id": "P2", "text": "c"}])
    w = P.lint_spec_draft(s)
    assert any("重複" in x for x in w) and any("P2" in x for x in w)


def test_missing_non_functional_and_contracts_warn():
    w = P.lint_spec_draft(_spec(non_functional={}, contracts=None, invariants=[]))
    assert any("invariants" in x for x in w)
    assert any("non_functional.security" in x for x in w)
    assert any("contracts" in x for x in w)


def test_check_spec_draft_reports_open_questions_as_not_ready():
    r = P.check_spec_draft.invoke({"spec_yaml": _y(_spec(open_questions=["取消時は?"]))})
    assert r["success"] and r["ready_to_implement"] is False and r["questions"] == ["取消時は?"]


def test_check_spec_draft_invalid_yaml():
    assert P.check_spec_draft.invoke({"spec_yaml": "a: b: c"})["success"] is False


def test_same_standard_as_coding_agent():
    # Planning の「実装を始められる」は、coding の load_feature_spec と同じ基準
    spec = _spec(postconditions=[])
    assert P._analyze(_y(spec))["missing"] == C.validate_feature_spec(spec)["missing"]


# ─── 保存 ────────────────────────────────────────────────────────────────────

def test_save_ok_and_does_not_overwrite(specs_dir):
    r = P.save_feature_spec_draft.invoke({"feature": "reward-point-grant", "spec_yaml": _y(_spec())})
    assert r["success"] and (specs_dir / "reward-point-grant.yaml").is_file()
    assert r["ready_to_implement"] is True
    again = P.save_feature_spec_draft.invoke({"feature": "reward-point-grant", "spec_yaml": _y(_spec())})
    assert again["success"] is False and "上書きはしません" in again["error"]


def test_save_keeps_open_questions_but_reports_not_ready(specs_dir):
    r = P.save_feature_spec_draft.invoke({"feature": "reward-point-grant", "spec_yaml": _y(_spec(open_questions=["q"]))})
    assert r["success"] and r["ready_to_implement"] is False and r["questions"] == ["q"]


def test_save_refuses_missing_sections(specs_dir):
    r = P.save_feature_spec_draft.invoke({"feature": "reward-point-grant", "spec_yaml": _y(_spec(postconditions=[]))})
    assert r["success"] is False and r["missing"]
    assert not specs_dir.exists() or not list(specs_dir.glob("*.yaml"))


@pytest.mark.parametrize("name", ["../evil", "A/b", "x y", "", "-a", "a" * 65, "reward_point"])
def test_save_rejects_bad_feature_names(specs_dir, name):
    r = P.save_feature_spec_draft.invoke({"feature": name, "spec_yaml": _y(_spec())})
    assert r["success"] is False


def test_save_requires_feature_name_match(specs_dir):
    r = P.save_feature_spec_draft.invoke({"feature": "other-feature", "spec_yaml": _y(_spec())})
    assert r["success"] is False and "一致しません" in r["error"]


def test_save_refuses_outside_allowed_dir(monkeypatch, specs_dir):
    monkeypatch.setattr(P, "_resolve_safe", lambda p: (False, Path(p)))
    r = P.save_feature_spec_draft.invoke({"feature": "reward-point-grant", "spec_yaml": _y(_spec())})
    assert r["success"] is False and "許可されていない" in r["error"]


def test_list_feature_specs(specs_dir):
    P.save_feature_spec_draft.invoke({"feature": "reward-point-grant", "spec_yaml": _y(_spec(open_questions=["q"]))})
    items = P.list_feature_specs.invoke({})["specs"]
    assert items == [{"feature": "reward-point-grant", "summary": "s", "open_questions": 1}]


def test_list_feature_specs_when_dir_missing(specs_dir):
    assert P.list_feature_specs.invoke({})["specs"] == []


# ─── 雛形 ────────────────────────────────────────────────────────────────────

def test_template_is_valid_yaml_and_detected_as_unfilled():
    r = P.get_feature_spec_template.invoke({})
    assert r["success"]
    tmpl = yaml.safe_load(r["template"])
    v = C.validate_feature_spec(tmpl)
    assert v["missing"], "雛形のままなら、未記入として検出される"
