"""Coding Agent — 機能仕様 (前提条件・事後条件・機能要件) から実装とテストを行うエージェント。

責任範囲:
- 仕様の検証 (空欄・未決事項があれば実装せず質問として返す)
- コードの調査、実装、テストの追加
- ビルド/テストの実行と、事後条件に対応するテストの網羅確認

設計原則:
- 変更系のツール (git_clone_repo / write_file / git_create_branch / git_commit / git_push_branch /
  github_create_pull_request) は承認 (Human-in-the-Loop) を必須にする
- リポジトリの作成はしない (ウィザードの publish:github の担当)。マージは、初期段階 (最初の PR) だけ
  github_merge_initial_pull_request で行う。2 回目以降は PR を作るまでで、マージは人が行う
- クラスターへは触れない (適用は workflow エージェントの担当)
"""
from pathlib import Path

from langgraph.prebuilt import create_react_agent

from agent.common.llm import get_llm
from tools.coding import load_feature_spec, run_maven
from tools.filesystem.filesystem_tools import list_directory, read_file, search_files, write_file
from tools.git.delivery_tools import (
    git_clone_repo,
    git_push_branch,
    github_create_pull_request,
    github_merge_initial_pull_request,
)
from tools.git.git_tools import git_commit, git_create_branch, git_read_file, git_search_source
from tools.governance import check_input_topic_format, check_spec_coverage, fetch_input_schemas

SYSTEM_PROMPT = (Path(__file__).parent.parent.parent / "prompts/coding/system.md").read_text()

_READ_TOOLS = [
    load_feature_spec,
    check_spec_coverage,
    fetch_input_schemas,
    check_input_topic_format,
    git_search_source,
    git_read_file,
    read_file,
    search_files,
    list_directory,
    run_maven,
]

_WRITE_TOOLS = [git_clone_repo, write_file, git_create_branch, git_commit, git_push_branch, github_create_pull_request,
               github_merge_initial_pull_request]

CODING_TOOLS = _READ_TOOLS + _WRITE_TOOLS

# 承認が必要なツール名
APPROVAL_REQUIRED_TOOLS = {t.name for t in _WRITE_TOOLS}


def create_coding_agent(enable_thinking: bool = False, max_tokens: int = 1024):
    return create_react_agent(
        model=get_llm(enable_thinking=enable_thinking, max_tokens=max_tokens),
        tools=CODING_TOOLS,
        state_modifier=SYSTEM_PROMPT,
    )
