"""ビルドの確認の記録 (PR の前に、そのコードで Maven のテストが通ったことを要求するため)。

Coding Agent は、プロンプトの手順を飛ばすことがある (run_maven を呼ばずに PR を作り、壊れたコードがマージされた)。
手順をプロンプトに頼らず、コードで強制する。記録は、ソースの内容の指紋 (変えると無効になる)。
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path

_SKIP_DIRS = {".git", "target", ".idea", ".mvn", "node_modules"}
_verified: dict[str, str] = {}


def required() -> bool:
    return os.getenv("CODING_REQUIRE_BUILD", "1") != "0"


def fingerprint(repo: Path) -> str:
    """リポジトリの、ソースの内容の指紋 (.git と target を除く)。"""
    h = hashlib.sha256()
    for p in sorted(repo.rglob("*")):
        rel = p.relative_to(repo)
        if any(part in _SKIP_DIRS for part in rel.parts) or not p.is_file():
            continue
        h.update(str(rel).encode())
        try:
            h.update(p.read_bytes())
        except OSError:
            continue
    return h.hexdigest()


def mark_passed(repo: Path) -> None:
    _verified[str(repo.resolve())] = fingerprint(repo)


def check(repo: Path) -> str | None:
    """PR を作ってよければ None。だめなら、理由 (LLM への指示) を返す。pom.xml が無い・ディレクトリが無いときは確認しない。"""
    if not required() or not repo.is_dir() or not (repo / "pom.xml").is_file():
        return None
    if _verified.get(str(repo.resolve())) == fingerprint(repo):
        return None
    return (f"PR の前に、このコードでビルドとテストが通ったことの確認が必要です。run_maven で repo_path={repo} の test を実行し、"
            "失敗したら直して、通ってから PR を作ってください (最後に直したあとの、run_maven が必要です)。")
