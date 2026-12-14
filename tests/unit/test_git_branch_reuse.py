"""同じ名前のブランチが既にあるときは、そのブランチに移って成功を返す (-v2 を増やさない)。"""
from tools.git import git_tools as G


def test_existing_branch_is_reused(monkeypatch, tmp_path):
    monkeypatch.setattr(G, "_validate_repo_path", lambda p: (True, str(tmp_path)))
    calls = []

    def fake(args, cwd=None):
        calls.append(args)
        if args[:2] == ["checkout", "-b"]:
            return False, "fatal: a branch named 'feature/x' already exists"
        return True, ""

    monkeypatch.setattr(G, "_run_git", fake)
    r = G.git_create_branch.invoke({"repo_path": str(tmp_path), "branch_name": "feature/x"})
    assert r["success"] is True and r["reused"] is True
    assert ["checkout", "feature/x"] in calls


def test_other_errors_still_fail(monkeypatch, tmp_path):
    monkeypatch.setattr(G, "_validate_repo_path", lambda p: (True, str(tmp_path)))
    monkeypatch.setattr(G, "_run_git", lambda args, cwd=None: (False, "fatal: not a git repository"))
    r = G.git_create_branch.invoke({"repo_path": str(tmp_path), "branch_name": "feature/x"})
    assert r["success"] is False
