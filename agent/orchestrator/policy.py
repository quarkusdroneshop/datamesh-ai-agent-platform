"""ツール実行の認可 (ポリシー)。ツールを呼ぶ直前に、本人のロールで許されるかを判定する。

OPA (Rego) と同じ考え方 (ポリシーを、コードの外のデータとして持つ) だが、別プロセスは増やさず、
プロセス内で評価する。将来 OPA に置き換える場合も、authorize() の中身だけを差し替えればよい。

既定のポリシー (POLICY_FILE に JSON を置くと、まるごと置き換え):
  admin_only : 破壊的・影響の大きいツール。admin ロールだけ実行できる
  deny       : だれも実行できない
  allow_roles: ツール名 -> 実行できるロール (admin_only より細かく指定したいとき)
POLICY_MODE=enforce|monitor|off (既定 enforce)。monitor は、拒否せず、監査に記録するだけ。
"""
from __future__ import annotations

import contextvars
import fnmatch
import json
import os
from dataclasses import dataclass

# いまのチャットの本人 (graph のツール実行まで、スレッドをまたがず伝わる。status キューと同じ方式)
actor_var: contextvars.ContextVar[tuple[str, tuple[str, ...]] | None] = contextvars.ContextVar("policy_actor", default=None)

# code-writer: Developer Hub のウィザードが Coding Agent を動かすためのロール。
# コードの書き込みと、リポジトリへの配達 (push / PR) だけを許す。admin の操作 (トピックの削除、
# マニフェストの適用、再起動・スケールなど) はできない。admin はこれまでどおり、すべて実行できる。
CODE_WRITER_ROLE = "code-writer"
CODE_WRITER_TOOLS = ["write_file", "git_commit", "git_clone_repo", "git_push_branch", "github_create_pull_request",
                     "github_merge_initial_pull_request"]

DEFAULT_POLICY = {
    # restart / scale は、これまで承認だけで、ロールは問われなかった。承認できるのは APPROVER_ROLES (既定 admin)
    # だけなので、挙動は変わらないが、code-writer に承認を許すため、admin だけに明示する。
    "admin_only": ["delete_kafka_topic", "apply_manifest", "restart_deployment", "scale_deployment",
                   "gpu_up", "gpu_extend", "gpu_down"],
    "deny": [],
    "allow_roles": {t: [CODE_WRITER_ROLE] for t in CODE_WRITER_TOOLS},
}


def set_actor(user: str, roles) -> None:
    actor_var.set((user, tuple(roles or [])))


_override: dict | None = None     # 設定画面から保存したポリシー (PostgreSQL にも保存する)


def set_override(p: dict | None) -> None:
    global _override
    _override = p


def mode() -> str:
    m = ((_override or {}).get("mode") or os.getenv("POLICY_MODE", "enforce")).lower()
    return m if m in ("enforce", "monitor", "off") else "enforce"


_NAME_OK = __import__("re").compile(r"^[A-Za-z0-9_*?\-]{1,64}$")
_ROLE_OK = __import__("re").compile(r"^[A-Za-z0-9_.:\-]{1,64}$")


def validate(p: dict) -> dict:
    """設定画面から来た値を検査し、正規化して返す (不正なら ValueError)。"""
    if not isinstance(p, dict):
        raise ValueError("ポリシーの形式が不正です")
    out = {"admin_only": [], "deny": [], "allow_roles": {}}
    for key in ("admin_only", "deny"):
        v = p.get(key, [])
        if not isinstance(v, list) or len(v) > 200 or not all(isinstance(x, str) and _NAME_OK.match(x) for x in v):
            raise ValueError(f"{key} は、ツール名 (英数字・_・-・*・?) の一覧にしてください")
        out[key] = sorted(set(v))
    ar = p.get("allow_roles", {})
    if not isinstance(ar, dict) or len(ar) > 200:
        raise ValueError("allow_roles の形式が不正です")
    for k, roles in ar.items():
        if not _NAME_OK.match(str(k)) or not isinstance(roles, list) or not roles or len(roles) > 20 \
                or not all(isinstance(r, str) and _ROLE_OK.match(r) for r in roles):
            raise ValueError(f"allow_roles[{k}] は、ロール名の一覧 (1 件以上) にしてください")
        out[("allow_roles")][k] = sorted(set(roles))
    m = p.get("mode")
    if m not in (None, "", "enforce", "monitor", "off"):
        raise ValueError("mode は enforce / monitor / off のいずれかです")
    if m:
        out["mode"] = m
    return out


def rule_of(tool: str, policy: dict | None = None) -> tuple[str, list[str]]:
    """ツールの現在の扱いを (all / admin / deny / roles, ロール一覧) で返す。authorize と同じ順序。"""
    p = policy or load_policy()
    if _match(tool, p.get("deny")):
        return "deny", []
    allow = {k: v for k, v in (p.get("allow_roles") or {}).items() if fnmatch.fnmatchcase(tool, k)}
    if allow:
        return "roles", sorted(set().union(*[set(v) for v in allow.values()]))
    if _match(tool, p.get("admin_only")):
        return "admin", []
    return "all", []


def from_tools(tools: dict, mode_: str | None = None) -> dict:
    """設定画面の「ツールごとの扱い」から、ポリシーを組み立てる。{名前: {"rule": all|admin|deny|roles, "roles": [...]}}"""
    p = {"admin_only": [], "deny": [], "allow_roles": {}}
    if not isinstance(tools, dict) or len(tools) > 200:
        raise ValueError("tools の形式が不正です")
    for name, t in tools.items():
        rule = (t or {}).get("rule", "all")
        if rule == "admin":
            p["admin_only"].append(name)
        elif rule == "deny":
            p["deny"].append(name)
        elif rule == "roles":
            p["allow_roles"][name] = list((t or {}).get("roles") or [])
        elif rule != "all":
            raise ValueError(f"{name}: rule は all / admin / deny / roles のいずれかです")
    if mode_:
        p["mode"] = mode_
    return validate(p)


def load_policy() -> dict:
    if _override is not None:
        return {**DEFAULT_POLICY, **_override}
    path = os.getenv("POLICY_FILE", "")
    if path:
        try:
            with open(path, encoding="utf-8") as f:
                p = json.load(f)
            return {**DEFAULT_POLICY, **p}
        except Exception:  # noqa: BLE001  (読めないときは、既定に戻す。拒否が空になる方向には動かさない)
            pass
    return DEFAULT_POLICY


def _match(name: str, patterns) -> bool:
    return any(fnmatch.fnmatchcase(name, p) for p in patterns or [])


@dataclass
class Decision:
    allowed: bool = True
    reason: str = ""
    rule: str = ""


def authorize(tool: str, roles=None, policy: dict | None = None) -> Decision:
    """roles が None のときは、actor_var から取る。本人が分からない (設定漏れ) ときは、拒否する側に倒す。"""
    p = policy or load_policy()
    if roles is None:
        a = actor_var.get()
        if a is None:
            roles = []
        else:
            roles = list(a[1])
    if _match(tool, p.get("deny")):
        return Decision(False, f"ツール {tool} は、ポリシーで禁止されています。", "deny")
    allow = {k: v for k, v in (p.get("allow_roles") or {}).items() if fnmatch.fnmatchcase(tool, k)}
    if allow:
        need = set().union(*[set(v) for v in allow.values()])
        if need & set(roles) or "admin" in roles:
            return Decision()
        return Decision(False, f"ツール {tool} の実行には、次のいずれかのロールが必要です: {', '.join(sorted(need))}", "allow_roles")
    if _match(tool, p.get("admin_only")) and "admin" not in roles:
        return Decision(False, f"ツール {tool} は、管理者 (admin) だけが実行できます。", "admin_only")
    return Decision()
