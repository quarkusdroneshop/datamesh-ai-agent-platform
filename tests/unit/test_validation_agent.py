"""Validation Agent が読み取り専用であることと、構成の検査。"""
import importlib

import pytest

try:
    A = importlib.import_module("agent.validation-agent.agent")
except ImportError as e:  # 依存が壊れた環境 (openmetadata-ingestion の sqlfluff など) では検査できない
    pytest.skip(f"validation-agent を import できません: {e}", allow_module_level=True)

WRITE_TOOLS = {
    "restart_deployment", "scale_deployment", "apply_manifest",
    "write_file", "git_commit", "git_create_branch",
    "save_feature_spec_draft", "create_kafka_topic", "delete_kafka_topic",
}


def test_validation_agent_has_no_write_tools():
    names = {t.name for t in A.VALIDATION_TOOLS}
    assert names.isdisjoint(WRITE_TOOLS)
    assert A.APPROVAL_REQUIRED_TOOLS == set()


def test_tool_names_are_unique():
    names = [t.name for t in A.VALIDATION_TOOLS]
    assert len(names) == len(set(names))


def test_uses_its_own_prompt_not_the_registration_one():
    # prompts/validation/system.md は登録エージェント (データ登録の入力検証) 用
    assert "データ登録の専門" not in A.SYSTEM_PROMPT
    assert "検証エージェント" in A.SYSTEM_PROMPT


def test_prompt_does_not_act_and_points_to_other_agents():
    p = A.SYSTEM_PROMPT
    assert "操作が要る項目" in p and "自分では実行しない" in p
    assert "coding" in p and "workflow" in p
    assert "未確認" in p


def test_expected_tools_present():
    names = {t.name for t in A.VALIDATION_TOOLS}
    assert {"plan_acceptance_checks", "check_http_endpoint", "check_event_schema_compat",
            "compare_avro_schemas", "verify_deployment_ready"} <= names
