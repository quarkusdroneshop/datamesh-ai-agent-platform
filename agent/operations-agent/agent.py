"""Operations Agent — 稼働状態を読み取り、原因を絞り込む読み取り専用のエージェント。

旧 Platform Ops Agent の読み取りツールを引き継いだもの。

責任範囲:
- OpenShift クラスターの状態確認 (自身のドメインと A/B/C サイト)
- Pod ログ・Event・Deployment の状態からの原因の絞り込み
- ソースコード・ファイルの読み取り (原因調査のため)
- 原因が見えたら、証拠を添えて workflow エージェントのランブックへ引き継ぐ

設計原則:
- **読み取り専用。** クラスターやファイルを変更するツールは持たない。
  変更 (restart / scale / apply) は workflow エージェント、コードの変更は coding エージェントが、
  それぞれ承認 (Human-in-the-Loop) 付きで担当する (ツールの重複と承認経路の分散を避ける)
- 判断はツールの結果を根拠にする
"""
from pathlib import Path

from langgraph.prebuilt import create_react_agent

from agent.common.llm import get_llm
from tools.filesystem.filesystem_tools import list_directory, read_file, search_files
from tools.git.git_tools import git_list_branches, git_log, git_read_file, git_search_source
from tools.datamesh.console_tools import get_ops_status
from tools.governance import check_required_config
from tools.openshift.openshift_tools import (
    find_unhealthy_pods,
    get_deployment_status,
    get_events,
    get_pod_logs,
    get_pods,
    list_namespaces,
    list_routes,
    list_services,
    list_sites,
)
from tools.workflow import list_runbooks, verify_deployment_ready

SYSTEM_PROMPT = (Path(__file__).parent.parent.parent / "prompts/operations/system.md").read_text()

OPERATIONS_TOOLS = [
    get_ops_status,
    list_sites,
    list_namespaces,
    get_pods,
    find_unhealthy_pods,
    list_services,
    list_routes,
    get_pod_logs,
    get_deployment_status,
    get_events,
    verify_deployment_ready,
    check_required_config,
    list_runbooks,
    git_search_source,
    git_read_file,
    git_log,
    git_list_branches,
    read_file,
    search_files,
    list_directory,
]

# 読み取り専用のため、承認が必要なツールは無い
APPROVAL_REQUIRED_TOOLS: set[str] = set()


def create_operations_agent(enable_thinking: bool = False, max_tokens: int = 1024):
    return create_react_agent(
        model=get_llm(enable_thinking=enable_thinking, max_tokens=max_tokens),
        tools=OPERATIONS_TOOLS,
        state_modifier=SYSTEM_PROMPT,
    )
