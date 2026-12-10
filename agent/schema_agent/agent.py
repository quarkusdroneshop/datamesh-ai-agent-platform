from pathlib import Path

from langgraph.prebuilt import create_react_agent

from agent.common.llm import get_llm
from tools.datamesh.console_tools import DATAMESH_TOOLS
from tools.openshift.openshift_tools import list_routes, list_sites
from tools.github import (
    find_github_files_by_name,
    get_github_file_content,
    get_github_readme,
    list_github_org_repos,
)
from tools.kafka import (
    create_kafka_topic,
    delete_kafka_topic,
    list_managed_kafka_topics,
    topic_exists,
)
from tools.openmetadata import (
    add_data_lineage,
    create_quality_rule,
    get_database_schema,
    list_tables,
    register_glossary_term,
    register_table_metadata,
    register_topic_metadata,
    remove_data_lineage,
    update_column_description,
)

SYSTEM_PROMPT = (Path(__file__).parent.parent.parent / "prompts/schema/system.md").read_text()

SCHEMA_TOOLS = [
    get_database_schema,
    list_tables,
    register_table_metadata,
    register_topic_metadata,
    register_glossary_term,
    create_kafka_topic,
    delete_kafka_topic,
    list_managed_kafka_topics,
    topic_exists,
    update_column_description,
    create_quality_rule,
    find_github_files_by_name,
    get_github_file_content,
    get_github_readme,
    list_github_org_repos,
    add_data_lineage,
    remove_data_lineage,
    *DATAMESH_TOOLS,
    list_sites,
    list_routes,
]

# 実ブローカーへの書き込みを伴うため承認必須 (orchestrator の human_approval_node で参照)
APPROVAL_REQUIRED_TOOLS = {"create_kafka_topic", "delete_kafka_topic", "register_datamesh_app", "remove_datamesh_app"}


def create_schema_agent(enable_thinking: bool = False, max_tokens: int = 1024):
    return create_react_agent(
        model=get_llm(enable_thinking=enable_thinking, max_tokens=max_tokens),
        tools=SCHEMA_TOOLS,
        state_modifier=SYSTEM_PROMPT,
    )
