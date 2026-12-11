"""Governance Agent — 規約・ポリシーの検査と判定を行う読み取り専用エージェント。

責任範囲:
- 必須設定 (ConfigMap / Secret) の漏れ検査
- RHDH catalog-info.yaml / Topology / Tekton アノテーションの検査
- 機能仕様 (前提条件・事後条件) とテストの対応検査
- OpenMetadata 上のメタデータ・リネージ・品質の確認

設計原則:
- 検査と判定だけ。変更系のツールは持たない (承認フロー不要)
- 判定は Tool の結果を根拠にする
"""
from pathlib import Path

from langgraph.prebuilt import create_react_agent

from agent.common.llm import get_llm
from tools.governance import check_catalog_info, check_required_config, check_spec_coverage
from tools.openmetadata import get_data_lineage, get_quality_metrics, search_data_assets

SYSTEM_PROMPT = (Path(__file__).parent.parent.parent / "prompts/governance/system.md").read_text()

GOVERNANCE_TOOLS = [
    check_required_config,
    check_catalog_info,
    check_spec_coverage,
    search_data_assets,
    get_data_lineage,
    get_quality_metrics,
]

# 読み取り専用のため、承認が必要なツールは無い
APPROVAL_REQUIRED_TOOLS: set[str] = set()


def create_governance_agent(enable_thinking: bool = False, max_tokens: int = 1024):
    return create_react_agent(
        model=get_llm(enable_thinking=enable_thinking, max_tokens=max_tokens),
        tools=GOVERNANCE_TOOLS,
        state_modifier=SYSTEM_PROMPT,
    )
