"""Validation Agent — 変更が仕様どおりに動いているかを、実環境の観測で確かめ、合否を判定する。

責任範囲:
- 仕様の受け入れ例・事後条件を、観測できる確認 (GET の API、ログ、スキーマ、品質の結果) に落として判定する
- イベントのスキーマの後方互換を、サイトごとの Apicurio Registry に対して確認する
- 操作が要る確認 (テストデータの投入など) は自分では実行せず、必要な操作を示して、実施後に観測する

設計原則:
- 読み取り専用。クラスターやデータを変更するツールは持たない (承認フローは通らない)
- 判定はツールの結果だけを根拠にする。観測していない項目は「未確認」とする
- governance は静的な規約の検査、operations は稼働状態の確認、validation は仕様どおりの振る舞いの確認
"""
from pathlib import Path

from langgraph.prebuilt import create_react_agent

from agent.common.llm import get_llm
from tools.governance import check_spec_coverage
from tools.openmetadata import get_data_quality_overview, get_quality_metrics
from tools.openshift.openshift_tools import get_pod_logs
from tools.validation import (
    check_event_schema_compat,
    check_http_endpoint,
    compare_avro_schemas,
    plan_acceptance_checks,
)
from tools.workflow import verify_deployment_ready

# NOTE: prompts/validation/system.md は登録エージェントの入力検証用なので、別のファイルを使う
SYSTEM_PROMPT = (Path(__file__).parent.parent.parent / "prompts/validation/acceptance.md").read_text()

VALIDATION_TOOLS = [
    plan_acceptance_checks,
    verify_deployment_ready,
    check_http_endpoint,
    check_event_schema_compat,
    compare_avro_schemas,
    check_spec_coverage,
    get_quality_metrics,
    get_data_quality_overview,
    get_pod_logs,
]

# 読み取り専用のため、承認が必要なツールは無い
APPROVAL_REQUIRED_TOOLS: set[str] = set()


def create_validation_agent(enable_thinking: bool = False, max_tokens: int = 1024):
    return create_react_agent(
        model=get_llm(enable_thinking=enable_thinking, max_tokens=max_tokens),
        tools=VALIDATION_TOOLS,
        state_modifier=SYSTEM_PROMPT,
    )
