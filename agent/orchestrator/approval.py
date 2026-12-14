"""承認 (/api/v1/approve) の応答の組み立て。"""
from typing import Any


def approval_reply(result: Any, fallback: Any = None) -> tuple[str, bool]:
    """承認後のグラフの結果から、(最後の応答の文章, さらに承認が必要か) を取り出す。
    LangGraph の invoke は、承認待ちで止まる/他の実行と重なるなどで、None や messages の無い結果を返すことがある。
    そのときは fallback (保存済みの状態) を見る。どちらにも無ければ、空の応答で、承認は不要とする (落とさない)。"""
    for src in (result, fallback):
        if not isinstance(src, dict):
            continue
        msgs = src.get("messages") or []
        if msgs:
            last = msgs[-1]
            text = last.content if hasattr(last, "content") else str(last)
            return text if isinstance(text, str) else str(text), bool(src.get("requires_approval", False))
    return "", False
