"""Workflow Agent — ランブックに従って複数ステップの作業を進めるエージェント。

責任範囲:
- 環境構築 / サービスのオンボーディング / クラスタ移行 / 障害対応の手順実行
- 各ステップの完了条件の検証 (コマンドの成功ではなく、状態で判定する)

設計原則:
- 手順は workflows/runbooks/*.yaml に定義し、プロンプトには書かない (Workflow Before Prompt)
- クラスターを変更するツールは承認 (Human-in-the-Loop) を必須にする
- 実行前にガバナンスの検査ツール (check_required_config) で現状を確認する
"""
from pathlib import Path

from langgraph.prebuilt import create_react_agent

from agent.common.llm import get_llm
from tools.governance import check_required_config
from tools.gpu import gpu_down, gpu_extend, gpu_status, gpu_up
from tools.openshift.openshift_tools import (
    apply_manifest,
    get_deployment_status,
    get_events,
    get_pod_logs,
    get_pods,
    list_namespaces,
    list_routes,
    list_services,
    restart_deployment,
    scale_deployment,
)
from tools.workflow import (
    check_connectivity_link_policies,
    get_runbook,
    list_runbooks,
    verify_deployment_ready,
)

SYSTEM_PROMPT = (Path(__file__).parent.parent.parent / "prompts/workflow/system.md").read_text()

# 読み取り専用 (自動実行可)
_READ_TOOLS = [
    list_runbooks,
    get_runbook,
    verify_deployment_ready,
    check_connectivity_link_policies,
    check_required_config,
    list_namespaces,
    get_pods,
    list_services,
    list_routes,
    get_pod_logs,
    get_deployment_status,
    get_events,
    gpu_status,
]

# クラスターを変更する (承認後に実行)
_WRITE_TOOLS = [restart_deployment, scale_deployment, apply_manifest, gpu_up, gpu_extend, gpu_down]

WORKFLOW_TOOLS = _READ_TOOLS + _WRITE_TOOLS

# 承認が必要なツール名
APPROVAL_REQUIRED_TOOLS = {t.name for t in _WRITE_TOOLS}


def create_workflow_agent(enable_thinking: bool = False, max_tokens: int = 1024):
    return create_react_agent(
        model=get_llm(enable_thinking=enable_thinking, max_tokens=max_tokens),
        tools=WORKFLOW_TOOLS,
        state_modifier=SYSTEM_PROMPT,
    )
