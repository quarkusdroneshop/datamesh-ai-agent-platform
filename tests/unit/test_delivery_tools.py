"""Git Delivery Tool (clone / push / PR) の単体テスト。外部との通信は、すべて差し替える。"""
import base64
import os
import subprocess

import pytest

from tools.git import delivery_tools as D

TOKEN = "ghp_SECRETTOKEN123"


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("GIT_ALLOWED_OWNERS", "quarkusdroneshop, Acme")
    monkeypatch.setenv("CODING_GITHUB_TOKEN", TOKEN)
    monkeypatch.setenv("GIT_ALLOWED_ROOTS", str(tmp_path))
    monkeypatch.setattr("tools.git.git_tools._ALLOWED_ROOTS", [str(tmp_path)])


# ─── 純粋関数 ────────────────────────────────────────────────────────────────

def test_target_allowlist():
    assert D.validate_target("quarkusdroneshop", "app") is None
    assert D.validate_target("QuarkusDroneShop", "app") is None          # 大文字小文字は区別しない
    assert D.validate_target("acme", "x.y_z-1") is None
    assert "許可されていません" in D.validate_target("evil", "app")


def test_target_requires_configuration(monkeypatch):
    monkeypatch.delenv("GIT_ALLOWED_OWNERS")
    assert "未設定" in D.validate_target("quarkusdroneshop", "app")


@pytest.mark.parametrize("owner,repo", [
    ("quarkusdroneshop", "../x"), ("quarkusdroneshop", "a/b"), ("quarkusdroneshop", ".."), ("quarkusdroneshop", ""),
    ("quarkusdroneshop", "app.git"), ("quarkusdroneshop/x", "app"), ("", "app"), ("-bad", "app"),
])
def test_target_rejects_malformed(owner, repo):
    assert D.validate_target(owner, repo) is not None


@pytest.mark.parametrize("b", ["feature/reward", "feat/x-1", "coding-agent/rewards_v2"])
def test_branch_ok(b):
    assert D.validate_branch(b) is None


@pytest.mark.parametrize("b", [
    "main", "MASTER", "develop", "release/1.0", "hotfix/x", "HEAD", "production",    # 保護ブランチ
    "", "a..b", "a b", "-rf", "a/", "x.lock", "a//b", "a;rm", "feat/$(x)",           # 不正な名前
])
def test_branch_rejected(b):
    assert D.validate_branch(b) is not None


def test_parse_remote():
    assert D.parse_github_remote("https://github.com/quarkusdroneshop/app.git") == ("quarkusdroneshop", "app")
    assert D.parse_github_remote("https://github.com/quarkusdroneshop/app") == ("quarkusdroneshop", "app")
    for bad in ["git@github.com:o/r.git", "https://evil.com/o/r.git", "https://user:pw@github.com/o/r.git",
                "https://github.com/o", "https://github.com/o/r/extra", "", "http://github.com/o/r"]:
        assert D.parse_github_remote(bad) is None, bad


def test_auth_header_and_scrub():
    h = D.auth_header_value("tok")
    assert base64.b64decode(h.split()[-1]).decode() == "x-access-token:tok"
    enc = base64.b64encode(b"x-access-token:tok").decode()
    assert D.scrub(f"fatal tok and {enc}", "tok") == "fatal *** and ***"


def test_git_env_passes_token_by_env_not_argv(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_COUNT", "5")
    env = D._git_env(TOKEN)
    assert env["GIT_CONFIG_COUNT"] == "1" and env["GIT_CONFIG_KEY_0"] == "http.extraheader"
    assert "CODING_GITHUB_TOKEN" not in env            # 元の環境変数は、子プロセスに渡さない
    assert env["GIT_TERMINAL_PROMPT"] == "0"


# ─── clone ───────────────────────────────────────────────────────────────────

class _Run:
    def __init__(self, calls, fail_on=None, stdout=""):
        self.calls, self.fail_on, self.stdout = calls, fail_on, stdout

    def __call__(self, cmd, cwd=None, env=None, **kw):
        self.calls.append({"cmd": cmd, "cwd": cwd, "env": env})
        if self.fail_on and self.fail_on in cmd:
            return subprocess.CompletedProcess(cmd, 1, "", f"fatal: {TOKEN} denied")
        if cmd[:2] == ["git", "clone"]:
            os.makedirs(cmd[-1], exist_ok=True)          # 本物の clone と同じく、宛先を作る
        return subprocess.CompletedProcess(cmd, 0, self.stdout, "")


def test_clone_runs_git_with_token_only_in_env(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(D.subprocess, "run", _Run(calls))
    r = D.git_clone_repo.invoke({"owner": "quarkusdroneshop", "repo": "app"})
    assert r["success"] and r["repo_path"] == str(tmp_path / "app")
    clone = calls[0]
    assert clone["cmd"][:2] == ["git", "clone"]
    assert TOKEN not in " ".join(clone["cmd"])                                  # argv に出ない
    assert "https://github.com/quarkusdroneshop/app.git" in clone["cmd"]
    assert TOKEN in base64.b64decode(clone["env"]["GIT_CONFIG_VALUE_0"].split()[-1]).decode()
    assert any(c["cmd"][:3] == ["git", "config", "user.name"] for c in calls)


def test_clone_rejects_unlisted_owner_and_existing_dir(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(D.subprocess, "run", _Run(calls))
    assert D.git_clone_repo.invoke({"owner": "evil", "repo": "app"})["success"] is False
    (tmp_path / "app").mkdir()
    r = D.git_clone_repo.invoke({"owner": "quarkusdroneshop", "repo": "app"})
    # 既にある clone は、失敗にしない (承認のやり直しで、手順を最初から繰り返させないため)
    assert r["success"] is True and r["already_cloned"] is True and "続きの手順" in r["message"]
    assert not any(c["cmd"][:2] == ["git", "clone"] for c in calls)      # clone はやり直さない (履歴の確認の fetch だけ)


def test_unlisted_owner_error_names_allowed_owner_and_cloned_repos(monkeypatch, tmp_path):
    monkeypatch.setattr(D, "_workspace_root", lambda: tmp_path)
    (tmp_path / "quarkusdroneshop-reward").mkdir()
    r = D.git_clone_repo.invoke({"owner": "datamesh-ai", "repo": "quarkusdroneshop"})
    assert r["success"] is False
    assert "quarkusdroneshop" in r["error"] and "quarkusdroneshop-reward" in r["error"]


def test_clone_requires_token(monkeypatch):
    monkeypatch.delenv("CODING_GITHUB_TOKEN")
    r = D.git_clone_repo.invoke({"owner": "quarkusdroneshop", "repo": "app"})
    assert r["success"] is False and "CODING_GITHUB_TOKEN" in r["error"]


def test_failure_does_not_leak_token(monkeypatch):
    monkeypatch.setattr(D.subprocess, "run", _Run([], fail_on="clone"))
    r = D.git_clone_repo.invoke({"owner": "quarkusdroneshop", "repo": "app"})
    assert r["success"] is False and TOKEN not in r["error"] and "***" in r["error"]


# ─── push ────────────────────────────────────────────────────────────────────

def _repo(tmp_path):
    p = tmp_path / "app"
    p.mkdir()
    return str(p)


def test_push_only_work_branch_without_force(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(D.subprocess, "run", _Run(calls, stdout="https://github.com/quarkusdroneshop/app.git"))
    r = D.git_push_branch.invoke({"repo_path": _repo(tmp_path), "branch": "feature/reward"})
    assert r["success"] and r["owner"] == "quarkusdroneshop"
    push = [c for c in calls if c["cmd"][1] == "push"][0]["cmd"]
    assert push[-1] == "refs/heads/feature/reward:refs/heads/feature/reward"
    assert not any(a.startswith("--force") or a == "-f" or a.startswith("+") for a in push)


@pytest.mark.parametrize("branch", ["main", "master", "release/1.0", "a..b", ""])
def test_push_refuses_protected_or_invalid(monkeypatch, tmp_path, branch):
    calls = []
    monkeypatch.setattr(D.subprocess, "run", _Run(calls))
    r = D.git_push_branch.invoke({"repo_path": _repo(tmp_path), "branch": branch})
    assert r["success"] is False and calls == []


def test_push_refuses_foreign_remote(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(D.subprocess, "run", _Run(calls, stdout="https://github.com/evil/app.git"))
    r = D.git_push_branch.invoke({"repo_path": _repo(tmp_path), "branch": "feature/x"})
    assert r["success"] is False and not any(c["cmd"][1] == "push" for c in calls)
    calls.clear()
    monkeypatch.setattr(D.subprocess, "run", _Run(calls, stdout="https://gitlab.com/quarkusdroneshop/app.git"))
    assert D.git_push_branch.invoke({"repo_path": _repo(tmp_path) if False else str(tmp_path / "app"), "branch": "feature/x"})["success"] is False


def test_push_refuses_path_outside_workspace(monkeypatch):
    monkeypatch.setattr(D.subprocess, "run", _Run([]))
    assert D.git_push_branch.invoke({"repo_path": "/etc", "branch": "feature/x"})["success"] is False


# ─── PR ──────────────────────────────────────────────────────────────────────

class _Resp:
    def __init__(self, status, data):
        self.status_code, self._d = status, data

    def json(self):
        return self._d


@pytest.fixture(autouse=True)
def _no_open_pr(monkeypatch):
    """既定では、開いた PR は無いものとする (個別のテストで上書きする)。"""
    monkeypatch.setattr(D, "_open_pull_request", lambda owner, repo, token: None)


def test_second_pr_is_refused_and_points_to_merge(monkeypatch):
    posted = []
    monkeypatch.setattr(D, "_open_pull_request", lambda o, r, t: {"number": 1, "url": "https://github.com/quarkusdroneshop/app/pull/1"})
    monkeypatch.setattr(D.httpx, "post", lambda *a, **k: posted.append(1))
    r = D.github_create_pull_request.invoke({"owner": "quarkusdroneshop", "repo": "app", "head": "feature/second",
                                             "title": "feat: second", "body": "x"})
    assert r["success"] is False and not posted
    assert "#1" in r["error"] and "github_merge_initial_pull_request" in r["error"] and "number=1" in r["error"]


def test_created_pr_tells_the_agent_to_merge_next(monkeypatch):
    monkeypatch.setattr(D.httpx, "post", lambda *a, **k: _Resp(201, {"html_url": "u", "number": 7}))
    r = D.github_create_pull_request.invoke({"owner": "quarkusdroneshop", "repo": "app", "head": "feature/a",
                                             "title": "feat: a", "body": "x"})
    assert r["success"] and "number=7" in r["next"]


def test_pr_posts_to_pulls_and_never_merges(monkeypatch):
    seen = {}

    def post(url, headers, json, timeout, follow_redirects):
        seen.update(url=url, headers=headers, json=json, follow=follow_redirects)
        return _Resp(201, {"html_url": "https://github.com/quarkusdroneshop/app/pull/3", "number": 3})

    monkeypatch.setattr(D.httpx, "post", post)
    r = D.github_create_pull_request.invoke({"owner": "quarkusdroneshop", "repo": "app", "head": "feature/reward",
                                             "title": "feat: reward", "body": "POST-1 を満たす"})
    assert r["success"] and r["number"] == 3 and r["url"].endswith("/pull/3")
    assert seen["url"] == "https://api.github.com/repos/quarkusdroneshop/app/pulls"
    assert seen["json"]["base"] == "main" and seen["json"]["head"] == "feature/reward"
    assert seen["follow"] is False


def test_pr_rejects_bad_input_without_calling(monkeypatch):
    called = []
    monkeypatch.setattr(D.httpx, "post", lambda *a, **k: called.append(1))
    base = {"owner": "quarkusdroneshop", "repo": "app", "head": "feature/x", "title": "t"}
    for bad in [{"owner": "evil"}, {"head": "main"}, {"title": " "}, {"title": "x" * 201}, {"base": "a..b"}, {"body": "x" * 20001}]:
        assert D.github_create_pull_request.invoke({**base, **bad})["success"] is False, bad
    assert called == []


def test_pr_error_does_not_leak_token(monkeypatch):
    monkeypatch.setattr(D.httpx, "post", lambda *a, **k: _Resp(422, {"message": f"bad {TOKEN}"}))
    r = D.github_create_pull_request.invoke({"owner": "quarkusdroneshop", "repo": "app", "head": "feature/x", "title": "t"})
    assert r["success"] is False and TOKEN not in r["error"] and "422" in r["error"]


def test_pr_handles_exceptions(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError(f"net {TOKEN}")

    monkeypatch.setattr(D.httpx, "post", boom)
    r = D.github_create_pull_request.invoke({"owner": "quarkusdroneshop", "repo": "app", "head": "feature/x", "title": "t"})
    assert r["success"] is False and TOKEN not in r["error"]


# ─── 初期段階の PR のマージ ──────────────────────────────────────────────────

def test_is_initial_pr_rules():
    first = [{"number": 1, "state": "open", "merged_at": None}]
    assert D.is_initial_pr(first, 1) is None
    assert D.is_initial_pr(first, 2) is not None                                            # 別の PR の番号
    assert D.is_initial_pr(first + [{"number": 2, "state": "open"}], 1) is not None         # 他にも PR がある
    assert D.is_initial_pr([], 1) is not None
    assert D.is_initial_pr([{"number": 1, "state": "closed", "merged_at": None}], 1) is not None
    assert D.is_initial_pr([{"number": 1, "state": "open", "merged_at": "2026-01-01"}], 1) is not None
    assert D.is_initial_pr({"message": "x"}, 1) is not None


def _merge_env(monkeypatch, pulls, put_status=200):
    seen = {"put": None}
    monkeypatch.setattr(D.httpx, "get", lambda url, headers, params, timeout, follow_redirects: _Resp(200, pulls))

    def put(url, headers, json, timeout, follow_redirects):
        seen["put"] = {"url": url, "json": json}
        return _Resp(put_status, {"sha": "abc", "message": f"no {TOKEN}"})

    monkeypatch.setattr(D.httpx, "put", put)
    return seen


def test_merge_initial_pr_squash(monkeypatch):
    seen = _merge_env(monkeypatch, [{"number": 1, "state": "open", "merged_at": None}])
    r = D.github_merge_initial_pull_request.invoke({"owner": "quarkusdroneshop", "repo": "app", "number": 1})
    assert r["success"] and r["merged"] and r["sha"] == "abc"
    assert seen["put"]["url"].endswith("/repos/quarkusdroneshop/app/pulls/1/merge")
    assert seen["put"]["json"] == {"merge_method": "squash"}


def test_merge_refused_when_not_initial(monkeypatch):
    seen = _merge_env(monkeypatch, [{"number": 2, "state": "open"}, {"number": 1, "state": "closed", "merged_at": "x"}])
    r = D.github_merge_initial_pull_request.invoke({"owner": "quarkusdroneshop", "repo": "app", "number": 2})
    assert r["success"] is False and "他の PR" in r["error"] and seen["put"] is None


def test_merge_refused_for_unlisted_owner_or_bad_number(monkeypatch):
    seen = _merge_env(monkeypatch, [{"number": 1, "state": "open"}])
    assert D.github_merge_initial_pull_request.invoke({"owner": "evil", "repo": "app", "number": 1})["success"] is False
    assert D.github_merge_initial_pull_request.invoke({"owner": "quarkusdroneshop", "repo": "app", "number": 0})["success"] is False
    assert seen["put"] is None


def test_merge_failure_reports_without_token(monkeypatch):
    _merge_env(monkeypatch, [{"number": 1, "state": "open", "merged_at": None}], put_status=405)
    r = D.github_merge_initial_pull_request.invoke({"owner": "quarkusdroneshop", "repo": "app", "number": 1})
    assert r["success"] is False and "405" in r["error"] and TOKEN not in r["error"]
