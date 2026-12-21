"""Coding Tool — 機能仕様の読み込みと検証、ビルド/テストの実行ツール群。

設計原則:
- 仕様 (前提条件・事後条件・機能要件) が揃っていることを、実装の前に機械的に確認する
- 空欄や未決事項があれば、実装せず質問として返す (仮定で埋めない)
- ビルドは許可リストの Maven ゴール (compile / test / verify) だけを、許可ディレクトリ内で実行する
- Tool はエラーを dict で返し、例外を LLM に渡さない
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any

import structlog
import yaml
from langchain_core.tools import tool

from tools.coding import build_gate
from tools.filesystem.filesystem_tools import _MAX_FILE_SIZE_BYTES, _resolve_safe

log = structlog.get_logger(__name__)

_REQUIRED_SECTIONS = ("functional_requirements", "preconditions", "postconditions", "acceptance_examples")
_ALLOWED_MAVEN_GOALS = {"compile", "test", "verify"}
_MAVEN_TIMEOUT_SECONDS = int(os.getenv("MAVEN_TIMEOUT_SECONDS", "600"))
_OUTPUT_TAIL_CHARS = 4000


def _has_placeholder(value: Any) -> bool:
    """雛形の `<...>` が残っている文字列を未記入とみなす。"""
    return isinstance(value, str) and value.strip().startswith("<") and value.strip().endswith(">")


def validate_feature_spec(spec: Any) -> dict[str, list[str]]:
    """機能仕様を検査する。missing (実装を始められない欠落) と questions (決めるべき未決事項) を返す。"""
    missing: list[str] = []
    questions: list[str] = []
    if not isinstance(spec, dict):
        return {"missing": ["仕様が YAML のマッピングではありません"], "questions": []}
    if not spec.get("feature") or _has_placeholder(spec.get("feature")):
        missing.append("feature (機能名) が未記入です")
    if not spec.get("target_service") or _has_placeholder(spec.get("target_service")):
        missing.append("target_service (対象サービス) が未記入です")
    for section in _REQUIRED_SECTIONS:
        items = spec.get(section)
        if not items:
            missing.append(f"{section} が空です")
            continue
        for item in items if isinstance(items, list) else [items]:
            if isinstance(item, dict):
                if section in ("functional_requirements", "preconditions", "postconditions"):
                    if not item.get("id"):
                        missing.append(f"{section}: id がない項目があります")
                    if not item.get("text") or _has_placeholder(item.get("text")):
                        missing.append(f"{section} {item.get('id', '?')}: text が未記入です")
                else:
                    for k in ("given", "when", "then"):
                        if not item.get(k) or _has_placeholder(item.get(k)):
                            missing.append(f"{section}: {k} が未記入の例があります")
    for q in spec.get("open_questions") or []:
        questions.append(str(q))
    return {"missing": missing, "questions": questions}


@tool
def load_feature_spec(spec_path: str) -> dict[str, Any]:
    """機能仕様 YAML を読み込み、実装を始めてよいかを判定する (読み取り専用)。

    missing が 1 件でもある場合、または questions がある場合は、実装せずユーザーに質問すること。

    Args:
        spec_path: 機能仕様 YAML のパス (specs/<機能名>.yaml、許可ディレクトリ内)
    """
    try:
        allowed, p = _resolve_safe(spec_path)
        if not allowed:
            return {"success": False, "error": f"許可されていないパスです: {spec_path}"}
        if not p.is_file() or p.stat().st_size > _MAX_FILE_SIZE_BYTES:
            return {"success": False, "error": f"読み取れないファイルです: {spec_path}"}
        spec = yaml.safe_load(p.read_text(encoding="utf-8"))
        result = validate_feature_spec(spec)
        return {"success": True, "spec_path": spec_path, "ready_to_implement": not result["missing"] and not result["questions"],
                "missing": result["missing"], "questions": result["questions"], "spec": spec}
    except Exception as e:  # noqa: BLE001
        log.error("load_feature_spec.failed", spec=spec_path, error=str(e))
        return {"success": False, "error": str(e)}


def build_maven_command(repo: Path, goal: str) -> list[str]:
    """許可リストのゴールだけから Maven のコマンドを組み立てる (不正なゴールは ValueError)。"""
    if goal not in _ALLOWED_MAVEN_GOALS:
        raise ValueError(f"許可されていないゴールです: {goal} (使えるのは {', '.join(sorted(_ALLOWED_MAVEN_GOALS))})")
    exe = str(repo / "mvnw") if (repo / "mvnw").is_file() else "mvn"
    # 依存の保存先は、書き込める /workspace の下 (OpenShift の任意 UID では、ホームに書けない)。
    local_repo = os.getenv("MAVEN_REPO_LOCAL", "/workspace/.m2/repository")
    return [exe, "-B", "-ntp", f"-Dmaven.repo.local={local_repo}", goal]


_MAVEN_ERR_LINE = re.compile(r"^\[ERROR\]\s+(?P<file>/\S+\.java):\[(?P<line>\d+),(?P<col>\d+)\]\s*(?P<msg>.*)$")
_MAVEN_DETAIL = re.compile(r"^\[ERROR\]\s+(symbol|location|required|found|reason):\s*(.*)$")
_MAVEN_TEST_FAIL = re.compile(r"^\[ERROR\]\s+(?:Failures|Errors):\s*$|^\[ERROR\]\s+(\S+\.\w+(?:\.\w+)?:\d+.*)$")


def summarize_maven_errors(output: str, limit: int = 8) -> list[str]:
    """Maven の出力から、コンパイルエラー (ファイル:行:列、メッセージ、symbol / location) と、失敗したテストを、短い一覧にする。

    Agent が、出力の末尾を読み違えて、手当たり次第に検索するのを防ぐ (reward で、存在しない Strategy.PROCESSING を直せず、検索を 153 回呼んだ)。
    """
    found: list[str] = []
    lines = output.splitlines()
    for i, raw in enumerate(lines):
        line = re.sub(r"\x1b\[[0-9;]*m", "", raw).strip()
        m = _MAVEN_ERR_LINE.match(line)
        if m:
            entry = f"{m['file'].rsplit('/', 1)[-1]}:{m['line']}:{m['col']} {m['msg']}".strip()
            for nxt in lines[i + 1:i + 4]:
                d = _MAVEN_DETAIL.match(re.sub(r"\x1b\[[0-9;]*m", "", nxt).strip())
                if not d:
                    break
                entry += f" / {d.group(1)}: {d.group(2)}"
            if entry not in found:
                found.append(entry)
        else:
            t = _MAVEN_TEST_FAIL.match(line)
            if t and t.group(2) and t.group(2) not in found:
                found.append("テスト失敗: " + t.group(2))
        if len(found) >= limit:
            break
    return found


@tool
def run_maven(repo_path: str, goal: str = "test") -> dict[str, Any]:
    """リポジトリで Maven のビルド/テストを実行する。ゴールは compile / test / verify のみ。

    実装の完了条件の確認 (全ての事後条件のテストが通ること) に使う。

    Args:
        repo_path: pom.xml があるリポジトリのパス (許可ディレクトリ内)
        goal: compile / test / verify のいずれか
    """
    try:
        allowed, repo = _resolve_safe(repo_path)
        if not allowed:
            return {"success": False, "error": f"許可されていないパスです: {repo_path}"}
        if not (repo / "pom.xml").is_file():
            return {"success": False, "error": f"pom.xml がありません: {repo_path}"}
        cmd = build_maven_command(repo, goal)
        r = subprocess.run(cmd, cwd=repo, capture_output=True, text=True, timeout=_MAVEN_TIMEOUT_SECONDS, check=False)
        out = (r.stdout + "\n" + r.stderr).strip()
        if r.returncode == 0 and goal in ("test", "verify"):
            build_gate.mark_passed(repo)
        result = {"success": True, "goal": goal, "passed": r.returncode == 0, "exit_code": r.returncode,
                  "output_tail": out[-_OUTPUT_TAIL_CHARS:]}
        if r.returncode != 0:
            errors = summarize_maven_errors(out)
            if errors:
                # 先に読む。エラーに出たクラス・メソッドだけを調べ、pom.xml や、無関係な検索に回数を使わない
                result["errors"] = errors
        return result
    except subprocess.TimeoutExpired:
        return {"success": False, "error": f"タイムアウト ({_MAVEN_TIMEOUT_SECONDS}s)"}
    except ValueError as e:
        return {"success": False, "error": str(e)}
    except Exception as e:  # noqa: BLE001
        log.error("run_maven.failed", repo=repo_path, error=str(e))
        return {"success": False, "error": str(e)}
