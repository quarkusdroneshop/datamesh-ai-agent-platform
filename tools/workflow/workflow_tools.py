"""Workflow Tool — ランブック (手順定義) の参照と、各ステップの完了条件の検証ツール群。

設計原則:
- 手順はプロンプトではなく YAML (workflows/runbooks/*.yaml) で定義する (Workflow Before Prompt)
- 完了条件は「コマンドが成功した」ではなく「状態が期待どおりになった」ことで判定する
- このモジュールのツールは読み取り専用。クラスターへの変更は openshift_tools の承認付きツールが担う
- Tool はエラーを dict で返し、例外を LLM に渡さない
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

import structlog
import yaml
from langchain_core.tools import tool

from tools.openshift.openshift_tools import _NAMESPACE, _run

log = structlog.get_logger(__name__)

_RUNBOOK_DIR = Path(os.getenv("RUNBOOK_DIR", str(Path(__file__).resolve().parents[2] / "workflows" / "runbooks")))
_NAME_OK = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")

# Connectivity Link (Kuadrant) の Policy。いずれも Accepted と Enforced が True であることを完了条件にする
_POLICY_KINDS = ["authpolicies.kuadrant.io", "ratelimitpolicies.kuadrant.io", "dnspolicies.kuadrant.io", "tlspolicies.kuadrant.io"]
_REQUIRED_CONDITIONS = ("Accepted", "Enforced")


# ─── ランブック ──────────────────────────────────────────────────────────────

def validate_runbook(rb: Any) -> list[str]:
    """ランブックの形式を検査し、問題の一覧を返す (空なら正常)。"""
    errors: list[str] = []
    if not isinstance(rb, dict):
        return ["ランブックが YAML のマッピングではありません"]
    for key in ("name", "description", "steps"):
        if not rb.get(key):
            errors.append(f"{key} がありません")
    steps = rb.get("steps")
    if not isinstance(steps, list):
        return errors + ["steps は一覧にしてください"]
    seen: set[str] = set()
    for i, st in enumerate(steps, 1):
        if not isinstance(st, dict):
            errors.append(f"step {i}: マッピングではありません")
            continue
        sid = str(st.get("id", ""))
        if not sid:
            errors.append(f"step {i}: id がありません")
        elif sid in seen:
            errors.append(f"step {i}: id {sid} が重複しています")
        seen.add(sid)
        for key in ("title", "action", "done_when"):
            if not st.get(key):
                errors.append(f"step {sid or i}: {key} がありません (完了条件 done_when は必須)")
        if "requires_approval" in st and not isinstance(st["requires_approval"], bool):
            errors.append(f"step {sid or i}: requires_approval は true/false にしてください")
    return errors


def _load_runbook(name: str) -> tuple[dict[str, Any] | None, str]:
    if not _NAME_OK.match(name or ""):
        return None, "ランブック名は英小文字・数字・ハイフンのみ使えます"
    path = _RUNBOOK_DIR / f"{name}.yaml"
    if not path.is_file():
        return None, f"ランブック {name} が見つかりません"
    rb = yaml.safe_load(path.read_text(encoding="utf-8"))
    errs = validate_runbook(rb)
    if errs:
        return None, "ランブックの定義が不正です: " + " / ".join(errs)
    return rb, ""


@tool
def list_runbooks() -> dict[str, Any]:
    """実行できるランブック (手順定義) の一覧を返す (読み取り専用)。"""
    try:
        items = []
        for p in sorted(_RUNBOOK_DIR.glob("*.yaml")):
            rb = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
            items.append({"name": p.stem, "description": rb.get("description", ""), "steps": len(rb.get("steps") or [])})
        return {"success": True, "runbooks": items}
    except Exception as e:  # noqa: BLE001
        log.error("list_runbooks.failed", error=str(e))
        return {"success": False, "error": str(e)}


@tool
def get_runbook(name: str) -> dict[str, Any]:
    """ランブックの全ステップ (実行内容・完了条件・承認要否) を返す (読み取り専用)。

    Args:
        name: ランブック名 (list_runbooks の name)
    """
    try:
        rb, err = _load_runbook(name)
        if rb is None:
            return {"success": False, "error": err}
        return {"success": True, "runbook": rb}
    except Exception as e:  # noqa: BLE001
        log.error("get_runbook.failed", name=name, error=str(e))
        return {"success": False, "error": str(e)}


# ─── 完了条件の検証 ──────────────────────────────────────────────────────────

def analyze_rollout(deployment: dict[str, Any]) -> dict[str, Any]:
    """Deployment のロールアウトが完了しているかを判定する。"""
    spec_replicas = deployment.get("spec", {}).get("replicas", 1)
    st = deployment.get("status", {}) or {}
    ready, available, updated = st.get("readyReplicas", 0) or 0, st.get("availableReplicas", 0) or 0, st.get("updatedReplicas", 0) or 0
    gen_ok = (st.get("observedGeneration") or 0) >= deployment.get("metadata", {}).get("generation", 0)
    done = spec_replicas > 0 and ready == spec_replicas and available == spec_replicas and updated == spec_replicas and gen_ok
    return {"done": done, "desired": spec_replicas, "ready": ready, "available": available, "updated": updated,
            "generation_observed": gen_ok}


@tool
def verify_deployment_ready(deployment_name: str, namespace: str = "") -> dict[str, Any]:
    """Deployment が期待どおり Ready (全レプリカが更新済みで利用可能) かを検証する。ステップの完了条件の確認に使う (読み取り専用)。

    Args:
        deployment_name: Deployment 名
        namespace: 対象 Namespace (空なら既定)
    """
    ns = namespace or _NAMESPACE
    try:
        ok, out = _run(["get", "deployment", deployment_name, "-n", ns, "-o", "json"])
        if not ok:
            return {"success": False, "error": out}
        result = analyze_rollout(json.loads(out))
        return {"success": True, "deployment": deployment_name, "namespace": ns, **result}
    except Exception as e:  # noqa: BLE001
        log.error("verify_deployment_ready.failed", deployment=deployment_name, error=str(e))
        return {"success": False, "error": str(e)}


def analyze_policy_status(kind: str, items: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Kuadrant Policy の status.conditions を見て、Accepted / Enforced が True でないものを返す。"""
    problems = []
    for it in items:
        name = it.get("metadata", {}).get("name", "?")
        conds = {c.get("type"): c for c in (it.get("status", {}) or {}).get("conditions", []) or []}
        for need in _REQUIRED_CONDITIONS:
            c = conds.get(need)
            if c is None:
                problems.append({"kind": kind, "name": name, "condition": need, "status": "missing", "message": "status に条件がありません"})
            elif c.get("status") != "True":
                problems.append({"kind": kind, "name": name, "condition": need, "status": str(c.get("status")),
                                 "message": str(c.get("message", ""))[:200]})
    return problems


@tool
def check_connectivity_link_policies(namespace: str = "") -> dict[str, Any]:
    """Connectivity Link (Kuadrant) の AuthPolicy / RateLimitPolicy / DNSPolicy / TLSPolicy が Accepted かつ Enforced かを検証する (読み取り専用)。

    Args:
        namespace: 対象 Namespace (空なら既定)
    """
    ns = namespace or _NAMESPACE
    try:
        problems: list[dict[str, str]] = []
        checked: dict[str, int] = {}
        unavailable: list[str] = []
        for kind in _POLICY_KINDS:
            ok, out = _run(["get", kind, "-n", ns, "-o", "json"])
            if not ok:
                unavailable.append(f"{kind}: {out[:120]}")
                continue
            items = json.loads(out).get("items", [])
            checked[kind] = len(items)
            problems += analyze_policy_status(kind, items)
        verdict = "UNKNOWN" if unavailable and not checked else ("FAIL" if problems else "PASS")
        return {"success": True, "namespace": ns, "verdict": verdict, "checked": checked,
                "problems": problems, "unavailable": unavailable}
    except Exception as e:  # noqa: BLE001
        log.error("check_connectivity_link_policies.failed", namespace=ns, error=str(e))
        return {"success": False, "error": str(e)}
