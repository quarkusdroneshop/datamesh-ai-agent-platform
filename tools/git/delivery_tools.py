"""Git Delivery Tool — Coding Agent が、実装をリポジトリに届けるためのツール群 (clone / push / PR)。

設計原則:
- 対象は、環境変数 GIT_ALLOWED_OWNERS (カンマ区切り) に載った組織・ユーザーのリポジトリだけ。未設定なら、何もしない
- リポジトリの作成・削除・設定変更はしない (リポジトリの作成は、ウィザードの publish:github の担当)。
  必要なのは contents:write と pull_requests:write だけで、administration は要らない
- push できるのは作業ブランチだけ。保護ブランチ (main / master など) への push と、force push はできない
- PR のマージは、初期段階 (そのリポジトリの最初の PR で、ほかに PR が無い) の 1 回だけ許す。判定は、Agent の申告ではなく
  GitHub の API の結果で行う。2 回目以降の変更は、人がマージする
- トークン (CODING_GITHUB_TOKEN) は、引数ではなく環境変数で git に渡す (プロセス一覧に出さない)。
  ログ・戻り値・エラーには出さない
- 3 つとも、リポジトリの外に影響するので、承認が必要 (APPROVAL_REQUIRED_TOOLS に入れる)
- 判定は純粋関数に分け、単体テストする。Tool は例外を投げず、dict で返す
"""
from __future__ import annotations

import base64
import os
import re
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
import structlog
from langchain_core.tools import tool

from tools.coding import build_gate
from tools.git.git_tools import _validate_repo_path

log = structlog.get_logger(__name__)

_GITHUB_HOST = "github.com"
_API_BASE = "https://api.github.com"
_OWNER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
_REPO_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9/_.-]{0,99}$")
_PROTECTED_BRANCHES = {"main", "master", "develop", "trunk", "production", "prod", "head"}
_PROTECTED_PREFIXES = ("release/", "releases/", "hotfix/")
_GIT_TIMEOUT_SECONDS = 120
_HTTP_TIMEOUT_SECONDS = 20
_MAX_TITLE = 200
_MAX_BODY = 20000


# ─── 純粋関数 ────────────────────────────────────────────────────────────────

def allowed_owners() -> list[str]:
    return [o.strip().lower() for o in os.getenv("GIT_ALLOWED_OWNERS", "").split(",") if o.strip()]


def validate_target(owner: str, repo: str, owners: list[str] | None = None) -> str | None:
    """対象のリポジトリが許可されているかを調べる。問題があれば、理由を返す (許可なら None)。"""
    owners = allowed_owners() if owners is None else owners
    if not owners:
        return "GIT_ALLOWED_OWNERS が未設定です (届けてよい組織・ユーザーを設定してください)"
    if not _OWNER_RE.match(owner or "") or not _REPO_RE.match(repo or "") or repo in (".", "..") or repo.endswith(".git"):
        return "owner / repo の形式が不正です"
    if owner.lower() not in owners:
        try:
            cloned = sorted(d.name for d in _workspace_root().iterdir() if d.is_dir())
        except OSError:
            cloned = []
        return (f"owner '{owner}' は許可されていません (GIT_ALLOWED_OWNERS)。使える owner: {', '.join(owners)}。"
                f"作業中のリポジトリ (clone 済み): {', '.join(cloned) or 'なし'}。依頼にあるリポジトリの名前を使い、名前を作らないでください。")
    return None


def validate_branch(branch: str) -> str | None:
    """push / PR に使ってよいブランチ名か。保護ブランチと不正な名前は、理由を返す。"""
    if not _BRANCH_RE.match(branch or "") or ".." in branch or branch.endswith(("/", ".lock", ".")) or "//" in branch:
        return f"ブランチ名が不正です: {branch!r}"
    low = branch.lower()
    if low in _PROTECTED_BRANCHES or low.startswith(_PROTECTED_PREFIXES):
        return f"保護ブランチ '{branch}' には push できません (作業ブランチを使ってください)"
    return None


def parse_github_remote(url: str) -> tuple[str, str] | None:
    """https://github.com/<owner>/<repo>(.git) から (owner, repo) を取り出す。GitHub 以外は None。"""
    try:
        u = urlparse((url or "").strip())
        if u.scheme != "https" or u.hostname != _GITHUB_HOST or u.username or u.password:
            return None
        parts = [p for p in u.path.split("/") if p]
        if len(parts) != 2:
            return None
        repo = parts[1][:-4] if parts[1].endswith(".git") else parts[1]
        return parts[0], repo
    except Exception:  # noqa: BLE001
        return None


def is_initial_pr(pulls: Any, number: int) -> str | None:
    """この PR が、リポジトリ初期段階の唯一の PR か。マージしてよくなければ、理由を返す (よければ None)。

    pulls は、GET /repos/{owner}/{repo}/pulls?state=all の結果 (PR の一覧)。
    """
    if not isinstance(pulls, list):
        return "PR の一覧を取得できませんでした"
    if len(pulls) != 1 or pulls[0].get("number") != number:
        return "このリポジトリには他の PR があるため、初期段階ではありません。人がマージしてください"
    if pulls[0].get("state") != "open" or pulls[0].get("merged_at"):
        return "PR が open ではありません"
    return None


def auth_header_value(token: str) -> str:
    """git の http.extraheader に渡す値 (GitHub の HTTPS は、Basic 認証の x-access-token)。"""
    return "Authorization: Basic " + base64.b64encode(f"x-access-token:{token}".encode()).decode()


def scrub(text: str, token: str) -> str:
    """エラー文などから、トークンと、その Basic 形式を取り除く。"""
    if not token:
        return text
    enc = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return text.replace(token, "***").replace(enc, "***")


# ─── 実行の補助 ──────────────────────────────────────────────────────────────

def _token() -> str:
    return os.getenv("CODING_GITHUB_TOKEN", "").strip()


def _git_env(token: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in ("GIT_CONFIG_COUNT",) and not k.startswith("GIT_CONFIG_KEY_")
           and not k.startswith("GIT_CONFIG_VALUE_") and k != "CODING_GITHUB_TOKEN"}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_CONFIG_COUNT"] = "1"
    env["GIT_CONFIG_KEY_0"] = "http.extraheader"
    env["GIT_CONFIG_VALUE_0"] = auth_header_value(token)
    return env


def _git(args: list[str], cwd: str | None, token: str) -> tuple[bool, str]:
    if cwd and not os.path.isdir(cwd):
        return False, (f"リポジトリのディレクトリ '{cwd}' がありません。先に git_clone_repo で clone し、"
                       "その結果に出た path をそのまま使ってください (git が無いのではありません)")
    try:
        r = subprocess.run(["git", *args], cwd=cwd, env=_git_env(token), capture_output=True, text=True,
                           timeout=_GIT_TIMEOUT_SECONDS, check=False)
        out = (r.stdout if r.returncode == 0 else r.stderr).strip()
        return r.returncode == 0, scrub(out, token)
    except subprocess.TimeoutExpired:
        return False, f"git コマンドがタイムアウトしました ({_GIT_TIMEOUT_SECONDS}s)"
    except FileNotFoundError:
        return False, "git コマンドが見つかりません"


def _workspace_root() -> Path:
    roots = [p for p in os.getenv("GIT_ALLOWED_ROOTS", "/workspace").split(",") if p]
    return Path(roots[0]).resolve()


# ─── Tools (すべて承認が必要) ────────────────────────────────────────────────

def _is_stale_clone(dest: Path, token: str) -> bool:
    """既にあるクローンが、今の GitHub のリポジトリと別の履歴か (根のコミットが 1 つも共通しないか)。
    確かめられないとき (ネットワーク失敗など) は、False (今のクローンを使う)。"""
    ok, _ = _git(["fetch", "--quiet", "origin", "HEAD"], str(dest), token)
    if not ok:
        return False
    ok_r, remote_roots = _git(["rev-list", "--max-parents=0", "FETCH_HEAD"], str(dest), token)
    ok_l, local_roots = _git(["rev-list", "--max-parents=0", "HEAD"], str(dest), token)
    if not (ok_r and ok_l) or not remote_roots.split() or not local_roots.split():
        return False
    return not (set(remote_roots.split()) & set(local_roots.split()))


@tool
def git_clone_repo(owner: str, repo: str) -> dict[str, Any]:
    """許可された組織のリポジトリを、作業ディレクトリ (/workspace/<repo>) に clone する。

    ⚠️ 認証付きでネットワークに出るため、承認が必要です。

    Args:
        owner: GitHub の組織またはユーザー (GIT_ALLOWED_OWNERS に載っているもの)
        repo: リポジトリ名
    """
    try:
        problem = validate_target(owner, repo)
        if problem:
            return {"success": False, "error": problem}
        token = _token()
        if not token:
            return {"success": False, "error": "CODING_GITHUB_TOKEN が未設定です"}
        dest = _workspace_root() / repo
        ok, path = _validate_repo_path(str(dest))
        if not ok:
            return {"success": False, "error": path}
        if dest.exists():
            if _is_stale_clone(dest, token):
                # リポジトリを消して作り直したあと、前の実行のクローンが残っていると、履歴がつながらず PR が作れない
                import shutil
                log.warning("git_clone_repo.stale_removed", owner=owner, repo=repo, dest=str(dest))
                shutil.rmtree(dest, ignore_errors=True)
            else:
                return {"success": True, "already_cloned": True, "path": str(dest),
                        "message": f"{dest} は clone 済みです。clone や仕様の読み込みをやり直さず、そのディレクトリで続きの手順に進んでください"}
        dest.parent.mkdir(parents=True, exist_ok=True)
        ok, out = _git(["clone", f"https://{_GITHUB_HOST}/{owner}/{repo}.git", str(dest)], None, token)
        if not ok:
            return {"success": False, "error": f"clone に失敗しました: {out}"}
        # コミットの作者 (未設定だとコミットが失敗する)。トークンは .git/config に残さない
        # NOTE: <名前>@users.noreply.github.com は、その名前の GitHub アカウントに結びつく (実在する別人の
        # coding-agent のものとして、コミットが表示された)。結びつかないよう、予約済みの .invalid ドメインを使う。
        name = os.getenv("CODING_GIT_AUTHOR_NAME", "Datamesh Coding Agent")
        email = os.getenv("CODING_GIT_AUTHOR_EMAIL", "coding-agent@quarkusdroneshop.invalid")
        _git(["config", "user.name", name], str(dest), token)
        _git(["config", "user.email", email], str(dest), token)
        log.warning("git_clone_repo.executed", owner=owner, repo=repo, dest=str(dest))
        return {"success": True, "repo_path": str(dest), "owner": owner, "repo": repo}
    except Exception as e:  # noqa: BLE001
        log.error("git_clone_repo.failed", error=scrub(str(e), _token()))
        return {"success": False, "error": scrub(str(e), _token())}


@tool
def git_push_branch(repo_path: str, branch: str) -> dict[str, Any]:
    """作業ブランチを origin に push する (force はしない)。main / master などの保護ブランチへは push できない。

    ⚠️ 外部のリポジトリを変更するため、承認が必要です。

    Args:
        repo_path: git_clone_repo で作ったリポジトリのパス
        branch: push する作業ブランチ名
    """
    try:
        ok, path = _validate_repo_path(repo_path)
        if not ok:
            return {"success": False, "error": path}
        problem = validate_branch(branch)
        if problem:
            return {"success": False, "error": problem}
        token = _token()
        if not token:
            return {"success": False, "error": "CODING_GITHUB_TOKEN が未設定です"}
        ok, url = _git(["remote", "get-url", "origin"], path, token)
        parsed = parse_github_remote(url) if ok else None
        if not parsed:
            return {"success": False, "error": "origin が GitHub の HTTPS リポジトリではありません"}
        problem = validate_target(*parsed)
        if problem:
            return {"success": False, "error": problem}
        ok, out = _git(["push", "origin", f"refs/heads/{branch}:refs/heads/{branch}"], path, token)
        if not ok:
            return {"success": False, "error": f"push に失敗しました: {out}"}
        log.warning("git_push_branch.executed", owner=parsed[0], repo=parsed[1], branch=branch)
        return {"success": True, "owner": parsed[0], "repo": parsed[1], "branch": branch}
    except Exception as e:  # noqa: BLE001
        log.error("git_push_branch.failed", error=scrub(str(e), _token()))
        return {"success": False, "error": scrub(str(e), _token())}


def _open_pull_request(owner: str, repo: str, token: str) -> dict[str, Any] | None:
    """開いた PR があれば、その番号と URL を返す。一覧を取れないときは、None (作成を止めない)。"""
    try:
        lst = httpx.get(f"{_API_BASE}/repos/{owner}/{repo}/pulls",
                        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                                 "X-GitHub-Api-Version": "2022-11-28"},
                        params={"state": "open", "per_page": 5}, timeout=_HTTP_TIMEOUT_SECONDS, follow_redirects=False)
        if lst.status_code != 200:
            return None
        items = lst.json()
        if isinstance(items, list) and items:
            return {"number": items[0].get("number"), "url": items[0].get("html_url")}
    except Exception:  # noqa: BLE001
        return None
    return None


@tool
def github_create_pull_request(owner: str, repo: str, head: str, title: str, body: str = "",
                               base: str = "main") -> dict[str, Any]:
    """作業ブランチから、PR を作る。PR のマージはしない (人が確認してマージする)。

    ⚠️ 外部のリポジトリを変更するため、承認が必要です。

    Args:
        owner: GitHub の組織またはユーザー (許可されたもの)
        repo: リポジトリ名
        head: PR の元になる作業ブランチ (push 済みであること)
        title: PR のタイトル
        body: PR の説明 (仕様のどの条件を満たしたか、確認した内容)
        base: マージ先のブランチ (既定: main)
    """
    try:
        problem = validate_target(owner, repo)
        if problem:
            return {"success": False, "error": problem}
        problem = validate_branch(head)
        if problem:
            return {"success": False, "error": problem}
        if not _BRANCH_RE.match(base or "") or ".." in base:
            return {"success": False, "error": f"base ブランチ名が不正です: {base!r}"}
        if not title.strip() or len(title) > _MAX_TITLE or len(body) > _MAX_BODY:
            return {"success": False, "error": f"title は 1〜{_MAX_TITLE} 文字、body は {_MAX_BODY} 文字以内にしてください"}
        # 壊れたコードの PR を作らない。そのコードで、Maven のテストが通ったことを要求する
        not_built = build_gate.check(_workspace_root() / repo)
        if not_built:
            return {"success": False, "error": not_built}
        token = _token()
        if not token:
            return {"success": False, "error": "CODING_GITHUB_TOKEN が未設定です"}
        # 1 回の依頼で作る PR は 1 つ。開いた PR が既にあるなら、2 つ目を作らず、そのマージへ導く
        # (2 つ目を作ると、「唯一の PR」ではなくなり、初期段階のマージ github_merge_initial_pull_request が拒否される)
        existing = _open_pull_request(owner, repo, token)
        if existing:
            return {"success": False, "error": (
                f"このリポジトリには、開いた PR #{existing['number']} ({existing['url']}) が既にあります。"
                "2 つ目の PR は作りません。ウィザードが作ったばかりのリポジトリなら、"
                f"github_merge_initial_pull_request(owner, repo, number={existing['number']}) でマージして、報告して終わってください。"
                "コードを直したいときは、同じブランチへ、コミットして push してください (PR に反映されます)。")}
        r = httpx.post(
            f"{_API_BASE}/repos/{owner}/{repo}/pulls",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28"},
            json={"title": title.strip(), "head": head, "base": base, "body": body},
            timeout=_HTTP_TIMEOUT_SECONDS, follow_redirects=False,
        )
        if r.status_code != 201:
            msg = ""
            try:
                body = r.json()
                msg = str(body.get("message", ""))
                # 422 (Validation Failed) の本当の理由は errors[] にある (例: 「共通の祖先がない」「差分がない」)
                details = [str(e.get("message") or e.get("code") or "") for e in (body.get("errors") or []) if isinstance(e, dict)]
                details = [d for d in details if d]
                if details:
                    msg += " / " + " / ".join(details)
            except Exception:  # noqa: BLE001
                pass
            hint = ""
            if r.status_code == 422:
                hint = (" 同じ引数で何度も呼ばないでください。理由が「差分がない」「共通の祖先がない」なら、clone し直したか、"
                        "作業ブランチが今のリポジトリの履歴とつながっているかを、git_log などで確かめてください。")
            if r.status_code == 404:
                try:
                    cloned = sorted(d.name for d in _workspace_root().iterdir() if d.is_dir())
                except OSError:
                    cloned = []
                hint = (f" リポジトリ {owner}/{repo} は存在しません。PR を作れるのは、clone したリポジトリだけです"
                        f" (clone 済み: {', '.join(cloned) or 'なし'})。別のリポジトリへ PR を作ろうとしないでください。")
            return {"success": False, "error": f"PR の作成に失敗しました (HTTP {r.status_code}): {scrub(msg, token)}{hint}"}
        data = r.json()
        log.warning("github_create_pull_request.executed", owner=owner, repo=repo, head=head, number=data.get("number"))
        return {"success": True, "url": data.get("html_url"), "number": data.get("number"),
                "next": (f"次に、ウィザードが作ったばかりのリポジトリなら github_merge_initial_pull_request(number={data.get('number')}) "
                         "でマージして、報告して終わってください。2 つ目の PR は作らないでください。")}
    except Exception as e:  # noqa: BLE001
        log.error("github_create_pull_request.failed", error=scrub(str(e), _token()))
        return {"success": False, "error": scrub(str(e), _token())}


@tool
def github_merge_initial_pull_request(owner: str, repo: str, number: int) -> dict[str, Any]:
    """初期段階の PR をマージする。そのリポジトリで唯一の PR (ほかに PR が無い) のときだけ実行できる。

    ウィザードが作ったばかりのリポジトリへの、最初の実装を取り込むための操作。2 回目以降の変更は、
    このツールではマージできない (人が確認してマージする)。

    ⚠️ 外部のリポジトリを変更するため、承認が必要です。

    Args:
        owner: GitHub の組織またはユーザー (許可されたもの)
        repo: リポジトリ名
        number: github_create_pull_request が返した PR の番号
    """
    try:
        problem = validate_target(owner, repo)
        if problem:
            return {"success": False, "error": problem}
        if not isinstance(number, int) or number < 1:
            return {"success": False, "error": "PR の番号が不正です"}
        token = _token()
        if not token:
            return {"success": False, "error": "CODING_GITHUB_TOKEN が未設定です"}
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                   "X-GitHub-Api-Version": "2022-11-28"}
        lst = httpx.get(f"{_API_BASE}/repos/{owner}/{repo}/pulls", headers=headers,
                        params={"state": "all", "per_page": 5}, timeout=_HTTP_TIMEOUT_SECONDS, follow_redirects=False)
        if lst.status_code != 200:
            return {"success": False, "error": f"PR の一覧を取得できませんでした (HTTP {lst.status_code})"}
        problem = is_initial_pr(lst.json(), number)
        if problem:
            return {"success": False, "error": problem}
        r = httpx.put(f"{_API_BASE}/repos/{owner}/{repo}/pulls/{number}/merge", headers=headers,
                      json={"merge_method": "squash"}, timeout=_HTTP_TIMEOUT_SECONDS, follow_redirects=False)
        if r.status_code != 200:
            msg = ""
            try:
                msg = str(r.json().get("message", ""))
            except Exception:  # noqa: BLE001
                pass
            hint = ""
            if r.status_code in (405, 409):
                hint = (" ブランチ保護で、レビューの承認などが必要なため、自動ではマージできません。PR は作成済みです。"
                        "人が承認してマージしてください。マージを再試行しないで、PR の URL を伝えて終わってください。")
            return {"success": False, "error": f"マージに失敗しました (HTTP {r.status_code}): {scrub(msg, token)}{hint}"}
        log.warning("github_merge_initial_pull_request.executed", owner=owner, repo=repo, number=number)
        return {"success": True, "merged": True, "sha": r.json().get("sha"), "number": number,
                "message": "最初の PR をマージしました。これで実装は完了です。ほかのリポジトリや追加の PR は作らず、"
                           "PR の URL と実装した内容を伝えて、終わってください。"}
    except Exception as e:  # noqa: BLE001
        log.error("github_merge_initial_pull_request.failed", error=scrub(str(e), _token()))
        return {"success": False, "error": scrub(str(e), _token())}
