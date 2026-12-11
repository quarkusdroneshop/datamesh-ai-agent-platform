"""外部の LLM API (Claude) を呼ぶ共通の入口。送る前の検査と、監査 (ADR-0007)。

- 検査: 送る内容に、秘密情報 (鍵・トークン・パスワード形式) かカード番号があれば、送らずに止める (ExternalLLMBlocked)。
  メール・電話は、コミットの作者などに普通に現れるため、止めずに記録だけする。
  検査は GUARDRAIL_MODE に依存しない (off にしても、外部送信の検査は止めない)。
- 監査: 呼ぶたびに external_llm_call を残す。残すのは、宛先・モデル・文字数・ハッシュ・検知した種類と件数だけ。
  送った本文と、一致した文字列は、残さない。
- 監査の失敗で、本来の処理を止めない。ただし、検査で見つかったときは、必ず止める。
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

from agent.orchestrator import guardrails
from agent.orchestrator.audit import audit

# これに当たったら送らない。個人情報 (メール・電話) は、記録だけ
_BLOCKING_PREFIXES = ("secret:", "pii:card")


class ExternalLLMBlocked(Exception):
    """外部の LLM API に送る内容に、送ってはいけないものが含まれていた。メッセージは、そのまま利用者に見せてよい。"""


def blocking_findings(found: dict[str, int]) -> dict[str, int]:
    return {k: v for k, v in found.items() if k.startswith(_BLOCKING_PREFIXES)}


def _format(found: dict[str, int]) -> str:
    return ",".join(f"{k.split(':', 1)[-1] if k.startswith('secret:') else k}={v}" for k, v in sorted(found.items()))


def check_and_audit(text: str, *, actor: str, destination: str = "anthropic", model: str = "",
                    purpose: str = "", thread_id: str = "") -> None:
    """外部の LLM API に送る前に呼ぶ。送ってはいけないものがあれば ExternalLLMBlocked を投げる。"""
    found = guardrails.scan_text(text)
    blocked = blocking_findings(found)
    audit(
        "external_llm_call", actor, "denied" if blocked else "ok",
        destination=destination, model=model, purpose=purpose, thread_id=thread_id,
        chars=len(text), sha256=hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16],
        detected=_format(found),
    )
    if blocked:
        kinds = ", ".join(sorted({k.split(":", 1)[-1] for k in blocked}))
        raise ExternalLLMBlocked(
            f"外部の AI サービスに送る内容に、秘密情報またはカード番号 ({kinds}) が含まれていたため、送信を止めました。"
            "該当の値をコードや出力から取り除いてから、もう一度お試しください。"
        )


def messages_to_text(messages: list[Any]) -> str:
    """LangChain のメッセージ一覧を、検査用の 1 つの文字列にする (本文、ブロック、ツール呼び出しの引数)。"""
    parts: list[str] = []
    for m in messages:
        c = getattr(m, "content", "")
        if isinstance(c, str):
            parts.append(c)
        elif isinstance(c, list):
            for b in c:
                parts.append(b if isinstance(b, str) else json.dumps(b, ensure_ascii=False, default=str))
        for tc in getattr(m, "tool_calls", None) or []:
            parts.append(json.dumps(tc.get("args", {}), ensure_ascii=False, default=str))
    return "\n".join(parts)
