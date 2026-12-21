"""ウィザードからの実装依頼を、固定手順のパイプライン (tools/coding/implement_pipeline.py) で実行する。

モデルに、手順の管理まで任せると、PR まで届かない (検索の繰り返し・新しいパッケージの作成)。
手順はコードが握り、モデルには、ファイルの本文を書くことだけを任せる。無効にするときは CODING_PIPELINE=0 (従来の Agent に戻る)。
"""
from __future__ import annotations

import os
import re

import structlog

from agent.common.llm import coding_max_tokens, get_llm
from agent.orchestrator import policy
from agent.orchestrator.audit import audit
from tools.common.status import status_queue_var
from tools.coding import implement_pipeline as ip
from tools.coding.coding_tools import load_feature_spec, run_maven
from tools.filesystem.filesystem_tools import write_file
from tools.git.delivery_tools import (
    git_clone_repo,
    git_push_branch,
    github_create_pull_request,
    github_merge_initial_pull_request,
)
from tools.git.git_tools import git_commit, git_create_branch
from tools.governance import check_input_topic_format, check_spec_coverage, fetch_input_schemas

log = structlog.get_logger()


def enabled() -> bool:
    return os.getenv("CODING_PIPELINE", "1") != "0"


def _llm(system: str, user: str) -> str:
    from langchain_core.messages import HumanMessage, SystemMessage

    # 出力は、ファイルの全文なので、長い。上限は、専用の vLLM の文脈長に合わせて、get_llm が丸める
    llm = get_llm(enable_thinking=False, max_tokens=max(coding_max_tokens(), 12000), role="coding")
    content = llm.invoke([SystemMessage(content=system), HumanMessage(content=user)]).content
    if isinstance(content, list):
        content = "".join(b if isinstance(b, str) else (b.get("text", "") if isinstance(b, dict) else "") for b in content)
    return re.sub(r"<think>.*?</think>", "", content or "", flags=re.S)


def _call(tool):
    return lambda **kw: tool.invoke(kw)


def _authorize(tool: str) -> str | None:
    if policy.mode() == "off":
        return None
    d = policy.authorize(tool)
    return None if d.allowed else d.reason


def _record(event: str, outcome: str = "ok", **fields) -> None:
    actor = (policy.actor_var.get() or ("unknown", ()))[0]
    audit(event, actor, outcome, **fields)


def _progress(msg: str) -> None:
    q = status_queue_var.get()
    if q:
        q.put(msg)


def build() -> ip.Pipeline:
    t = ip.Tools(
        clone=_call(git_clone_repo), branch=_call(git_create_branch), load_spec=_call(load_feature_spec),
        fetch_schemas=_call(fetch_input_schemas), check_topics=_call(check_input_topic_format),
        check_coverage=_call(check_spec_coverage), maven=_call(run_maven), write=_call(write_file),
        commit=_call(git_commit), push=_call(git_push_branch), create_pr=_call(github_create_pull_request),
        merge_initial=_call(github_merge_initial_pull_request),
    )
    return ip.Pipeline(tools=t, llm=_llm, authorize=_authorize, progress=_progress, record=_record,
                       max_attempts=int(os.getenv("CODING_PIPELINE_ATTEMPTS", "4")))


def run_if_wizard_request(message_text: str) -> str | None:
    """ウィザードの実装依頼なら、パイプラインを実行して、返答の文章を返す。そうでなければ None (従来の Agent に任せる)。"""
    if not enabled():
        return None
    req = ip.parse_request(message_text)
    if req is None:
        return None
    log.info("coding_pipeline.start", repo=f"{req.owner}/{req.repo}", spec=req.spec_name)
    _record("coding_pipeline", "start", repo=f"{req.owner}/{req.repo}", spec=req.spec_name, initial=req.initial)
    try:
        return build().run(req)
    except Exception as e:  # noqa: BLE001
        log.error("coding_pipeline.failed", error=str(e))
        _record("coding_pipeline", "error", error=str(e)[:200])
        return f"実装できませんでした。パイプラインの実行で、予期しないエラーが起きました: {e}"
