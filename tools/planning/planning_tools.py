"""Planning Tool — 機能仕様 (前提条件・事後条件・機能要件) のドラフト作成を支える検査・保存ツール群。

設計原則:
- 計画・仕様の「下書き」だけを扱う。実装やクラスターの変更はしない
- 人が決めるべき業務判断 (率、有効期限、取消時の扱いなど) は、仮定で埋めず open_questions に残す
- ドラフトの保存だけが書き込みで、承認 (Human-in-the-Loop) を要する。既存の仕様は上書きしない
- 検査の基準は coding エージェントの validate_feature_spec と同じにする (実装を始められる仕様かどうか)
- Tool はエラーを dict で返し、例外を LLM に渡さない
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

import structlog
import yaml
from langchain_core.tools import tool

from tools.coding.coding_tools import validate_feature_spec
from tools.filesystem.filesystem_tools import _MAX_FILE_SIZE_BYTES, _resolve_safe

log = structlog.get_logger(__name__)

_SPECS_DIR = Path(os.getenv("SPECS_DIR", "/workspace/specs"))
_TEMPLATE_PATH = Path(__file__).resolve().parents[2] / "specs" / "feature-spec.template.yaml"
_FEATURE_NAME_OK = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_ID_PREFIX = {"functional_requirements": "FR", "preconditions": "PRE", "postconditions": "POST"}


def lint_spec_draft(spec: Any) -> list[str]:
    """仕様ドラフトの品質上の注意点 (実装は始められるが、直したほうがよい点) を返す。"""
    warnings: list[str] = []
    if not isinstance(spec, dict):
        return warnings
    for section, prefix in _ID_PREFIX.items():
        seen: set[str] = set()
        for item in spec.get(section) or []:
            if not isinstance(item, dict):
                continue
            sid = str(item.get("id", ""))
            if sid and not re.fullmatch(rf"{prefix}-\d+", sid):
                warnings.append(f"{section}: id {sid} は {prefix}-<数字> の形にしてください")
            if sid in seen:
                warnings.append(f"{section}: id {sid} が重複しています")
            seen.add(sid)
    for item in spec.get("preconditions") or []:
        if isinstance(item, dict) and not item.get("on_violation"):
            warnings.append(f"preconditions {item.get('id', '?')}: 違反時の扱い (on_violation) がありません")
    if not spec.get("invariants"):
        warnings.append("invariants (常に成り立つこと) がありません。無ければ空であることを確認してください")
    ne = spec.get("non_functional") or {}
    for k in ("performance", "security", "observability"):
        if not ne.get(k):
            warnings.append(f"non_functional.{k} が未記入です (無い場合は「なし」と明記)")
    if not spec.get("contracts"):
        warnings.append("contracts (変更するイベント/API) が未記入です。無い場合は「なし」と明記してください")
    return warnings


def _analyze(spec_yaml: str) -> dict[str, Any]:
    try:
        spec = yaml.safe_load(spec_yaml)
    except yaml.YAMLError as e:
        return {"parsed": False, "error": f"YAML として読めません: {e}"}
    v = validate_feature_spec(spec)
    return {"parsed": True, "spec": spec, "missing": v["missing"], "questions": v["questions"],
            "warnings": lint_spec_draft(spec),
            "ready_to_implement": not v["missing"] and not v["questions"]}


@tool
def get_feature_spec_template() -> dict[str, Any]:
    """機能仕様の雛形 (YAML) を返す。ドラフトはこの構造に沿って書くこと (読み取り専用)。"""
    try:
        return {"success": True, "template": _TEMPLATE_PATH.read_text(encoding="utf-8")}
    except Exception as e:  # noqa: BLE001
        log.error("get_feature_spec_template.failed", error=str(e))
        return {"success": False, "error": str(e)}


@tool
def check_spec_draft(spec_yaml: str) -> dict[str, Any]:
    """仕様ドラフト (YAML 文字列) を保存せずに検査する (読み取り専用)。

    missing (実装を始められない欠落)、questions (人が決める未決事項)、warnings (品質上の注意) を返す。
    保存の前に、missing が空になるまで直すこと。

    Args:
        spec_yaml: 仕様の YAML 文字列
    """
    try:
        r = _analyze(spec_yaml)
        if not r["parsed"]:
            return {"success": False, "error": r["error"]}
        return {"success": True, "ready_to_implement": r["ready_to_implement"], "missing": r["missing"],
                "questions": r["questions"], "warnings": r["warnings"]}
    except Exception as e:  # noqa: BLE001
        log.error("check_spec_draft.failed", error=str(e))
        return {"success": False, "error": str(e)}


@tool
def list_feature_specs() -> dict[str, Any]:
    """保存済みの機能仕様の一覧を返す。似た仕様の再利用や、重複の確認に使う (読み取り専用)。"""
    try:
        if not _SPECS_DIR.is_dir():
            return {"success": True, "specs": []}
        items = []
        for p in sorted(_SPECS_DIR.glob("*.yaml")):
            try:
                spec = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
            except Exception:  # noqa: BLE001
                spec = {}
            items.append({"feature": p.stem, "summary": spec.get("summary", ""),
                          "open_questions": len(spec.get("open_questions") or [])})
        return {"success": True, "specs": items}
    except Exception as e:  # noqa: BLE001
        log.error("list_feature_specs.failed", error=str(e))
        return {"success": False, "error": str(e)}


@tool
def save_feature_spec_draft(feature: str, spec_yaml: str) -> dict[str, Any]:
    """仕様ドラフトを specs/<feature>.yaml に保存する (書き込み。承認が必要)。既存の仕様は上書きしない。

    missing が残るドラフトは保存しない。open_questions が残っていても保存できる
    (未決事項は人が決めるために残す)。

    Args:
        feature: 機能名 (英小文字・数字・ハイフン。例: reward-point-grant)
        spec_yaml: 仕様の YAML 文字列
    """
    try:
        if not _FEATURE_NAME_OK.match(feature or ""):
            return {"success": False, "error": "feature は英小文字・数字・ハイフンのみ (先頭は英数字、64 文字以内) にしてください"}
        r = _analyze(spec_yaml)
        if not r["parsed"]:
            return {"success": False, "error": r["error"]}
        if r["missing"]:
            return {"success": False, "error": "必須項目に欠落があるため保存しません", "missing": r["missing"]}
        if r["spec"].get("feature") != feature:
            return {"success": False, "error": f"仕様内の feature ({r['spec'].get('feature')!r}) が引数 {feature!r} と一致しません"}
        target = _SPECS_DIR / f"{feature}.yaml"
        allowed, resolved = _resolve_safe(str(target))
        if not allowed:
            return {"success": False, "error": f"許可されていないパスです: {target}"}
        if resolved.exists():
            return {"success": False, "error": f"{target.name} は既に存在します。上書きはしません (別名にするか、人が編集してください)"}
        if len(spec_yaml.encode("utf-8")) > _MAX_FILE_SIZE_BYTES:
            return {"success": False, "error": "ファイルが大きすぎます"}
        resolved.parent.mkdir(parents=True, exist_ok=True)
        resolved.write_text(spec_yaml if spec_yaml.endswith("\n") else spec_yaml + "\n", encoding="utf-8")
        log.info("save_feature_spec_draft.saved", feature=feature)
        return {"success": True, "path": str(resolved), "questions": r["questions"], "warnings": r["warnings"],
                "ready_to_implement": r["ready_to_implement"]}
    except Exception as e:  # noqa: BLE001
        log.error("save_feature_spec_draft.failed", feature=feature, error=str(e))
        return {"success": False, "error": str(e)}
