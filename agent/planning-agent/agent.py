"""Planning Agent — 曖昧な機能依頼を、実装を始められる機能仕様 (前提条件・事後条件・機能要件) のドラフトに整える。

責任範囲:
- 依頼と既存コード・リネージから、仕様のドラフトを作る
- 人が決めるべき業務判断を open_questions として列挙する (仮定で埋めない)
- ドラフトの検査 (coding エージェントが実装を始められる状態か) と、承認後の保存

設計原則:
- 計画・仕様の下書きだけ。実装やクラスターの変更はしない
- 書き込みは save_feature_spec_draft のみで、承認 (Human-in-the-Loop) を必須にする
"""
from pathlib import Path

from langgraph.prebuilt import create_react_agent

from agent.common.llm import get_llm
from tools.filesystem.filesystem_tools import list_directory, read_file, search_files
from tools.git.git_tools import git_read_file, git_search_source
from tools.openmetadata import get_data_lineage, search_data_assets
from tools.planning import (
    check_spec_draft,
    get_feature_spec_template,
    list_feature_specs,
    save_feature_spec_draft,
)

SYSTEM_PROMPT = (Path(__file__).parent.parent.parent / "prompts/planning/system.md").read_text()

_READ_TOOLS = [
    get_feature_spec_template,
    check_spec_draft,
    list_feature_specs,
    search_data_assets,
    get_data_lineage,
    git_search_source,
    git_read_file,
    read_file,
    search_files,
    list_directory,
]

_WRITE_TOOLS = [save_feature_spec_draft]

PLANNING_TOOLS = _READ_TOOLS + _WRITE_TOOLS

# 承認が必要なツール名
APPROVAL_REQUIRED_TOOLS = {t.name for t in _WRITE_TOOLS}


def create_planning_agent(enable_thinking: bool = False, max_tokens: int = 1024):
    return create_react_agent(
        model=get_llm(enable_thinking=enable_thinking, max_tokens=max_tokens),
        tools=PLANNING_TOOLS,
        state_modifier=SYSTEM_PROMPT,
    )
