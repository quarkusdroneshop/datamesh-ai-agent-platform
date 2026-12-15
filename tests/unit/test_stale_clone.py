"""消して作り直したリポジトリに、前の実行のクローンが残っていると、履歴がつながらず PR が作れない。"""
import subprocess
from pathlib import Path

from tools.git import delivery_tools as D


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t.invalid", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@t.invalid", "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin", "HOME": str(cwd)})


def _repo(path: Path, msg: str) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "main")
    (path / "f.txt").write_text(msg)
    _git(path, "add", ".")
    _git(path, "commit", "-q", "-m", msg)
    return path


def test_same_history_is_not_stale(tmp_path):
    origin = _repo(tmp_path / "origin", "one")
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", str(origin), str(clone))
    assert D._is_stale_clone(clone, "") is False


def test_recreated_origin_makes_old_clone_stale(tmp_path):
    old = _repo(tmp_path / "old", "initial")
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", str(old), str(clone))
    # 「リポジトリを消して作り直した」: 同じ場所に、別の履歴 (別の根のコミット) を作る
    import shutil
    shutil.rmtree(old)
    _repo(old, "initial-again")
    assert D._is_stale_clone(clone, "") is True


def test_unreachable_origin_is_not_stale(tmp_path):
    old = _repo(tmp_path / "old", "initial")
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", str(old), str(clone))
    import shutil
    shutil.rmtree(old)
    assert D._is_stale_clone(clone, "") is False       # 確かめられないときは、今のクローンを使う
