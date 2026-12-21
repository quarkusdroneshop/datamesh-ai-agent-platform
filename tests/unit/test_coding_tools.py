"""Coding Tool (仕様の検証・Maven コマンド) の単体テスト。"""
import importlib
from pathlib import Path

import pytest
import yaml

C = importlib.import_module("tools.coding.coding_tools")


def _spec(**over):
    s = {
        "feature": "reward-point-grant",
        "target_service": "quarkusdroneshop-counter",
        "functional_requirements": [{"id": "FR-1", "text": "付与する"}],
        "preconditions": [{"id": "PRE-1", "text": "orderId がある"}],
        "postconditions": [{"id": "POST-1", "text": "残高が増える"}],
        "acceptance_examples": [{"given": "g", "when": "w", "then": "t"}],
        "open_questions": [],
    }
    s.update(over)
    return s


def test_complete_spec_is_ready():
    r = C.validate_feature_spec(_spec())
    assert r == {"missing": [], "questions": []}


@pytest.mark.parametrize("section", ["functional_requirements", "preconditions", "postconditions", "acceptance_examples"])
def test_empty_section_is_missing(section):
    r = C.validate_feature_spec(_spec(**{section: []}))
    assert any(section in m for m in r["missing"])


def test_template_placeholders_are_unfilled():
    r = C.validate_feature_spec(_spec(feature="<機能名>", target_service="<サービス>",
                                      postconditions=[{"id": "POST-1", "text": "<処理後の状態>"}]))
    assert len(r["missing"]) == 3


def test_open_questions_are_returned_as_questions():
    r = C.validate_feature_spec(_spec(open_questions=["取消時は?"]))
    assert r["questions"] == ["取消時は?"] and r["missing"] == []


def test_incomplete_acceptance_example():
    r = C.validate_feature_spec(_spec(acceptance_examples=[{"given": "g", "when": "w"}]))
    assert any("then" in m for m in r["missing"])


def test_not_a_mapping():
    assert C.validate_feature_spec("x")["missing"]


def test_unfilled_template_is_detected():
    # 雛形 (プレースホルダ "<...>" のまま) は、未記入として検出される
    tmpl = {
        "feature": "<機能名 (kebab-case)>",
        "target_service": "<例: quarkusdroneshop-counter>",
        "functional_requirements": [{"id": "FR-1", "text": "<何を実現するか>"}],
        "preconditions": [{"id": "PRE-1", "text": "<処理を始めてよい状態>"}],
        "postconditions": [{"id": "POST-1", "text": "<処理後に必ず成り立つ状態>"}],
        "acceptance_examples": [{"given": "<初期状態>", "when": "<操作>", "then": "<結果>"}],
        "open_questions": [],
    }
    r = C.validate_feature_spec(tmpl)
    assert len(r["missing"]) == 2 + 3 + 3  # feature, target_service, FR/PRE/POST の text, 例の given/when/then


# ─── Maven ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("goal", ["compile", "test", "verify"])
def test_allowed_goals(tmp_path, goal):
    cmd = C.build_maven_command(tmp_path, goal)
    assert cmd[-1] == goal and cmd[0] == "mvn"


def test_mvnw_is_preferred(tmp_path):
    (tmp_path / "mvnw").write_text("#!/bin/sh\n")
    assert C.build_maven_command(tmp_path, "test")[0].endswith("mvnw")


@pytest.mark.parametrize("goal", ["deploy", "clean install", "test; rm -rf /", "exec:exec", ""])
def test_disallowed_goals(tmp_path, goal):
    with pytest.raises(ValueError):
        C.build_maven_command(tmp_path, goal)


def test_run_maven_rejects_goal_and_path(monkeypatch, tmp_path):
    monkeypatch.setattr(C, "_resolve_safe", lambda p: (True, Path(p)))
    (tmp_path / "pom.xml").write_text("<project/>")
    r = C.run_maven.invoke({"repo_path": str(tmp_path), "goal": "deploy"})
    assert r["success"] is False and "許可されていない" in r["error"]
    monkeypatch.setattr(C, "_resolve_safe", lambda p: (False, Path(p)))
    assert C.run_maven.invoke({"repo_path": str(tmp_path), "goal": "test"})["success"] is False


def test_run_maven_requires_pom(monkeypatch, tmp_path):
    monkeypatch.setattr(C, "_resolve_safe", lambda p: (True, Path(p)))
    r = C.run_maven.invoke({"repo_path": str(tmp_path), "goal": "test"})
    assert r["success"] is False and "pom.xml" in r["error"]


def test_load_feature_spec_reads_file(monkeypatch, tmp_path):
    monkeypatch.setattr(C, "_resolve_safe", lambda p: (True, Path(p)))
    f = tmp_path / "s.yaml"
    f.write_text(yaml.safe_dump(_spec()), encoding="utf-8")
    r = C.load_feature_spec.invoke({"spec_path": str(f)})
    assert r["success"] and r["ready_to_implement"] is True
    f.write_text(yaml.safe_dump(_spec(open_questions=["q"])), encoding="utf-8")
    assert C.load_feature_spec.invoke({"spec_path": str(f)})["ready_to_implement"] is False


def test_summarize_maven_errors_reads_compile_error_with_symbol():
    from tools.coding.coding_tools import summarize_maven_errors

    out = (
        "[INFO] BUILD FAILURE\n"
        "[\x1b[1;31mERROR\x1b[m] /workspace/r/src/main/java/io/x/KafkaService.java:[37,44] cannot find symbol\n"
        "[ERROR]   symbol:   variable PROCESSING\n"
        "[ERROR]   location: class org.eclipse.microprofile.reactive.messaging.Acknowledgment.Strategy\n"
        "[ERROR] -> [Help 1]\n"
    )
    got = summarize_maven_errors(out)
    assert got == [
        "KafkaService.java:37:44 cannot find symbol / symbol: variable PROCESSING / location: "
        "class org.eclipse.microprofile.reactive.messaging.Acknowledgment.Strategy"
    ]


def test_summarize_maven_errors_empty_when_no_java_error():
    from tools.coding.coding_tools import summarize_maven_errors

    assert summarize_maven_errors("[INFO] BUILD SUCCESS\n") == []
