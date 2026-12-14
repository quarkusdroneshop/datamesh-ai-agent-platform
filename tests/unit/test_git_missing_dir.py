"""作業ディレクトリが無いとき、「git が無い」と誤解させないメッセージを返す。"""
from tools.git import delivery_tools, git_tools


def test_run_git_missing_dir_message(tmp_path):
    ok, msg = git_tools._run_git(["status"], cwd=str(tmp_path / "nope"))
    assert not ok and "git_clone_repo" in msg and "見つかりません" not in msg


def test_delivery_git_missing_dir_message(tmp_path):
    ok, msg = delivery_tools._git(["status"], cwd=str(tmp_path / "nope"), token="")
    assert not ok and "git_clone_repo" in msg
