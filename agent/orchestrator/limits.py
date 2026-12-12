"""レート制限とコスト (トークン) 上限。ユーザーごとに、1 分あたりの回数・同時実行数・1 日のトークン量を制限する。

環境変数 (0 は無制限):
  LIMIT_MODE=enforce|monitor|off   既定 enforce (monitor は監査に残すだけ)
  LIMIT_REQ_PER_MIN=20             1 ユーザーの 1 分あたりのチャット回数
  LIMIT_CONCURRENT=3               1 ユーザーの同時実行数
  LIMIT_TOKENS_PER_DAY=500000      1 ユーザーの 1 日 (UTC) のトークン量
  LIMIT_ADMIN_EXEMPT=true          admin ロールは対象外
状態はプロセス内に持つ (Pod 再起動で戻る。複数レプリカでは、レプリカごとの上限になる)。
"""
from __future__ import annotations

import os
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass

_LOCK = threading.Lock()
_REQS: dict[str, deque] = defaultdict(deque)
_ACTIVE: dict[str, list] = defaultdict(list)
_ACTIVE_TTL = 600  # 秒。release されなかった (接続断など) 実行を、数え続けない
_TOKENS: dict[str, list] = {}  # user -> [日付, 量]


_override: dict | None = None     # 設定画面から保存した値 (PostgreSQL にも保存する)
_KEYS = {"LIMIT_REQ_PER_MIN": ("req_per_min", 20, 10000), "LIMIT_CONCURRENT": ("concurrent", 3, 100),
         "LIMIT_TOKENS_PER_DAY": ("tokens_per_day", 500000, 1_000_000_000)}


def set_override(o: dict | None) -> None:
    global _override
    _override = o


def mode() -> str:
    m = str((_override or {}).get("mode") or os.getenv("LIMIT_MODE", "enforce")).lower()
    return m if m in ("enforce", "monitor", "off") else "enforce"


def _int(name: str, default: int) -> int:
    key = _KEYS.get(name, (None,))[0]
    if _override is not None and key in _override:
        return max(0, int(_override[key]))
    try:
        return max(0, int(os.getenv(name, str(default))))
    except ValueError:
        return default


def validate(o: dict) -> dict:
    """設定画面から来た値を検査して返す (不正なら ValueError)。"""
    if not isinstance(o, dict):
        raise ValueError("形式が不正です")
    out: dict = {}
    for _env, (key, _d, mx) in _KEYS.items():
        if key in o:
            v = o[key]
            if isinstance(v, bool) or not isinstance(v, int) or v < 0 or v > mx:
                raise ValueError(f"{key} は 0 から {mx} の整数にしてください (0 は無制限)")
            out[key] = v
    if "admin_exempt" in o:
        if not isinstance(o["admin_exempt"], bool):
            raise ValueError("admin_exempt は true / false にしてください")
        out["admin_exempt"] = o["admin_exempt"]
    if o.get("mode") not in (None, "", "enforce", "monitor", "off"):
        raise ValueError("mode は enforce / monitor / off のいずれかです")
    if o.get("mode"):
        out["mode"] = o["mode"]
    return out


def current() -> dict:
    """いま効いている値 (設定画面の表示用)。"""
    return {"mode": mode(), "req_per_min": _int("LIMIT_REQ_PER_MIN", 20), "concurrent": _int("LIMIT_CONCURRENT", 3),
            "tokens_per_day": _int("LIMIT_TOKENS_PER_DAY", 500000), "admin_exempt": _admin_exempt(),
            "saved": _override is not None}


def _today() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


@dataclass
class Verdict:
    allowed: bool = True
    reason: str = ""
    code: str = ""          # rate / concurrent / tokens
    retry_after: int = 0


def _admin_exempt() -> bool:
    if _override is not None and "admin_exempt" in _override:
        return bool(_override["admin_exempt"])
    return os.getenv("LIMIT_ADMIN_EXEMPT", "true").lower() == "true"


def _exempt(roles) -> bool:
    return _admin_exempt() and "admin" in (roles or [])


def _live(user: str, now: float) -> list:
    lst = [t for t in _ACTIVE.get(user, []) if now - t < _ACTIVE_TTL]
    if lst:
        _ACTIVE[user] = lst
    else:
        _ACTIVE.pop(user, None)
    return lst


def acquire(user: str, roles=None, now: float | None = None) -> Verdict:
    """チャットの開始前に呼ぶ。allowed=True なら release() を必ず呼ぶ (許可しない場合は、数えない)。
    monitor モードでは、上限を超えても allowed=True で返し、code に超えた種類を入れる (呼び出し側が記録する)。"""
    now = time.time() if now is None else now
    if mode() == "off" or _exempt(roles):
        with _LOCK:
            _ACTIVE[user].append(now)
        return Verdict()
    per_min, conc, per_day = _int("LIMIT_REQ_PER_MIN", 20), _int("LIMIT_CONCURRENT", 3), _int("LIMIT_TOKENS_PER_DAY", 500000)
    bad: Verdict | None = None
    with _LOCK:
        q = _REQS[user]
        while q and now - q[0] >= 60:
            q.popleft()
        used = _TOKENS.get(user)
        if per_day and used and used[0] == _today() and used[1] >= per_day:
            bad = Verdict(False, "本日のトークン上限に達しました。明日 (UTC 0 時) 以降に、もう一度お試しください。", "tokens", 3600)
        elif per_min and len(q) >= per_min:
            bad = Verdict(False, f"短時間に、リクエストが多すぎます (1 分あたり {per_min} 回まで)。少し待ってから、お試しください。",
                          "rate", max(1, int(60 - (now - q[0])) + 1))
        elif conc and len(_live(user, now)) >= conc:
            bad = Verdict(False, f"同時に実行できるのは {conc} 件までです。実行中の処理が終わってから、お試しください。", "concurrent", 5)
        if bad and mode() == "enforce":
            return bad
        q.append(now)
        _ACTIVE[user].append(now)
    if bad:  # monitor: 通すが、超えたことを返す
        bad.allowed = True
        return bad
    return Verdict()


def release(user: str) -> None:
    with _LOCK:
        lst = _ACTIVE.get(user)
        if lst:
            lst.pop(0)
        if not lst:
            _ACTIVE.pop(user, None)


def add_tokens(user: str, n: int) -> int:
    """使ったトークンを加算して、本日の合計を返す。"""
    if not n or n < 0:
        return 0
    with _LOCK:
        t = _today()
        cur = _TOKENS.get(user)
        if not cur or cur[0] != t:
            cur = [t, 0]
        cur[1] += int(n)
        _TOKENS[user] = cur
        if len(_TOKENS) > 5000:  # 古い日付を捨てる
            for k in [k for k, v in _TOKENS.items() if v[0] != t]:
                _TOKENS.pop(k, None)
        return cur[1]


def snapshot(user: str) -> dict:
    with _LOCK:
        u = _TOKENS.get(user)
        return {"tokens_today": u[1] if u and u[0] == _today() else 0, "active": len(_ACTIVE.get(user, []))}


def reset() -> None:  # テスト用
    with _LOCK:
        _REQS.clear()
        _ACTIVE.clear()
        _TOKENS.clear()
