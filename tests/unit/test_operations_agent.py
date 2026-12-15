"""Operations Agent が読み取り専用であることの検査 (変更系ツールを持たないこと)。"""
import importlib

A = importlib.import_module("agent.operations-agent.agent")
W = importlib.import_module("agent.workflow-agent.agent")
C = importlib.import_module("agent.coding-agent.agent")

# クラスター・ファイル・Git を変更するツール
WRITE_TOOLS = {
    "restart_deployment", "scale_deployment", "apply_manifest",
    "write_file", "git_commit", "git_create_branch",
}


def _names(tools):
    return {t.name for t in tools}


def test_operations_agent_has_no_write_tools():
    assert _names(A.OPERATIONS_TOOLS).isdisjoint(WRITE_TOOLS)
    assert A.APPROVAL_REQUIRED_TOOLS == set()


def test_tool_names_are_unique():
    names = [t.name for t in A.OPERATIONS_TOOLS]
    assert len(names) == len(set(names))


def test_write_tools_live_only_in_approval_agents():
    # 変更系ツールは、承認付きの workflow / coding にだけある
    assert {"restart_deployment", "scale_deployment", "apply_manifest"} <= W.APPROVAL_REQUIRED_TOOLS
    assert {"write_file", "git_commit", "git_create_branch"} <= C.APPROVAL_REQUIRED_TOOLS


def test_prompt_points_to_other_agents_for_changes():
    p = A.SYSTEM_PROMPT
    assert "ワークフローエージェント" in p and "コーディングエージェント" in p
    assert "読み取り" in p


def test_operations_agent_reads_ops_status_first():
    # 「いま運用上の問題はあるか」は、OpsManager の状態 (get_ops_status) を最初に読んで答える。対象を聞き返さない
    assert "get_ops_status" in _names(A.OPERATIONS_TOOLS)
    p = A.SYSTEM_PROMPT
    assert "get_ops_status" in p and "最初に" in p and "聞き返" in p


def test_operations_agent_looks_at_real_pods_for_site_questions():
    # 「AサイトのCrashLoopBackOffのDeploymentは?」は、OpsManager の状態ではなく、そのクラスターの実際の Pod で答える
    assert "find_unhealthy_pods" in _names(A.OPERATIONS_TOOLS)
    p = A.SYSTEM_PROMPT
    assert "find_unhealthy_pods" in p and "get_ops_status を使わない" in p
