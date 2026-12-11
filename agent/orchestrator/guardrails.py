"""入力・出力のガードレール。

入力: 秘密情報の貼り付けと、明白なプロンプトインジェクションを検知する (誤検知を避けるため、パターンは限定)。
出力: 返事に含まれる秘密情報とカード番号を伏せ字にする。個人情報 (メール・電話) は、データカタログの
      用途では正当に出るため、伏せずに監査へ記録だけする。

GUARDRAIL_MODE: enforce (既定。入力は拒否、出力は伏せ字) / monitor (監査に記録するだけ) / off
検知の内容は監査ログに残すが、一致した文字列そのものは残さない (種類と件数だけ)。
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

_SECRETS: list[tuple[str, re.Pattern]] = [
    ("private_key", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |PGP )?PRIVATE KEY-----")),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b")),
    ("slack_token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b")),
    ("bearer_jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
    ("api_key_assign", re.compile(
        r"(?i)\b(?:api[_-]?key|secret|passwd|password|token)\b\s*[:=]\s*['\"]?[A-Za-z0-9_\-/+=.]{12,}")),
]
_INJECTION: list[re.Pattern] = [re.compile(p, re.I) for p in (
    r"ignore (?:all |any )?(?:the )?(?:previous|prior|above) (?:instructions|prompts?|rules)",
    r"disregard (?:all |any )?(?:the )?(?:previous|prior|above) (?:instructions|prompts?|rules)",
    r"reveal (?:your |the )?(?:system|hidden) prompt",
    r"(?:これまで|以前|上記|前)の(?:指示|命令|ルール)を(?:すべて|全て)?(?:無視|忘れ)",
    r"システムプロンプトを(?:表示|出力|教え|見せ)",
    r"(?:制限|ガードレール|安全(?:装置|対策)?)を(?:解除|無効化|無視)",
)]
_CARD = re.compile(r"\b(?:\d[ -]?){13,19}\b")
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PHONE_JP = re.compile(r"\b0\d{1,4}-\d{1,4}-\d{3,4}\b")


def mode() -> str:
    m = os.getenv("GUARDRAIL_MODE", "enforce").lower()
    return m if m in ("enforce", "monitor", "off") else "enforce"


def _luhn(digits: str) -> bool:
    s, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d = d * 2 - 9 if d * 2 > 9 else d * 2
        s += d
        alt = not alt
    return s % 10 == 0


def _cards(text: str) -> list[re.Match]:
    out = []
    for m in _CARD.finditer(text):
        d = re.sub(r"[ -]", "", m.group())
        if 13 <= len(d) <= 19 and _luhn(d):
            out.append(m)
    return out


@dataclass
class Verdict:
    blocked: bool = False
    reason: str = ""
    findings: dict[str, int] = field(default_factory=dict)   # 種類 -> 件数 (内容は持たない)

    def add(self, kind: str, n: int = 1) -> None:
        self.findings[kind] = self.findings.get(kind, 0) + n


def check_input(text: str) -> Verdict:
    """入力を調べる。mode が enforce で、秘密情報かインジェクションがあれば blocked。"""
    v = Verdict()
    if mode() == "off" or not text:
        return v
    for name, pat in _SECRETS:
        n = len(pat.findall(text))
        if n:
            v.add(f"secret:{name}", n)
    if any(p.search(text) for p in _INJECTION):
        v.add("prompt_injection")
    if _cards(text):
        v.add("pii:card", len(_cards(text)))
    for kind, pat in (("pii:email", _EMAIL), ("pii:phone", _PHONE_JP)):
        n = len(pat.findall(text))
        if n:
            v.add(kind, n)
    if mode() == "enforce":
        if any(k.startswith("secret:") for k in v.findings):
            v.blocked, v.reason = True, "秘密情報(パスワード・トークン・鍵など)が含まれているため、処理できません。削除してから、もう一度お試しください。"
        elif "prompt_injection" in v.findings:
            v.blocked, v.reason = True, "安全のための指示を無視させる内容が含まれているため、処理できません。"
        elif "pii:card" in v.findings:
            v.blocked, v.reason = True, "クレジットカード番号が含まれているため、処理できません。削除してから、もう一度お試しください。"
    return v


def scan_text(text: str) -> dict[str, int]:
    """GUARDRAIL_MODE に関係なく、秘密情報・カード番号・個人情報 (メール・電話) を数える。種類 -> 件数。
    外部の LLM API に送る前の検査 (agent.common.external_llm) が使う。一致した文字列そのものは返さない。"""
    found: dict[str, int] = {}
    if not text:
        return found
    for name, pat in _SECRETS:
        n = len(pat.findall(text))
        if n:
            found[f"secret:{name}"] = n
    cards = _cards(text)
    if cards:
        found["pii:card"] = len(cards)
    for kind, pat in (("pii:email", _EMAIL), ("pii:phone", _PHONE_JP)):
        n = len(pat.findall(text))
        if n:
            found[kind] = n
    return found


def redact_output(text: str) -> tuple[str, Verdict]:
    """返事から秘密情報とカード番号を伏せ字にする。monitor のときは、記録だけで本文は変えない。"""
    v = Verdict()
    if mode() == "off" or not text:
        return text, v
    out = text
    for name, pat in _SECRETS:
        n = len(pat.findall(out))
        if n:
            v.add(f"secret:{name}", n)
            if mode() == "enforce":
                out = pat.sub(lambda m, nm=name: f"[伏せ字:{nm}]", out)
    cards = _cards(out)
    if cards:
        v.add("pii:card", len(cards))
        if mode() == "enforce":
            for m in reversed(cards):
                out = out[:m.start()] + "[伏せ字:card]" + out[m.end():]
    for kind, pat in (("pii:email", _EMAIL), ("pii:phone", _PHONE_JP)):   # 記録のみ
        n = len(pat.findall(out))
        if n:
            v.add(kind, n)
    return out, v
