"""監査ログ (Audit Log)。

「誰が・いつ・何を・どうなったか」を、構造化された 1 行 JSON として残す。

- 出力先:
    1. 標準出力 (ロガー名 "audit"、先頭が `AUDIT {...}`)。クラスターのログ基盤が収集する。
    2. メモリ上のリングバッファ (直近 AUDIT_BUFFER_SIZE 件)。`GET /api/v1/audit` (admin) で読む。再起動で消える。
    3. AUDIT_LOG_FILE があれば、そのファイルに JSON Lines で追記する (PVC を付けたときの永続化用)。
       AUDIT_LOG_MAX_BYTES (既定 20MiB) を超えたら `.1` `.2` … に回転し、AUDIT_LOG_BACKUPS (既定 5) 世代だけ残す。
       起動時に、ファイルの末尾から直近分をバッファに読み戻すので、再起動しても `GET /api/v1/audit` で見える。
- 記録しないもの: Authorization ヘッダー、トークン、パスワードなどの秘密情報。
  利用者のメッセージ本文は、長さ・SHA-256 の先頭・先頭の一部 (AUDIT_PROMPT_PREVIEW 文字。0 で無効) だけを残す。
- 監査の失敗で、本来の処理を止めない (すべて握りつぶす)。
"""

from __future__ import annotations

import collections
import hashlib
import json
import logging
import os
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any

try:  # LangChain が無い環境 (単体テスト) でも import できるようにする
    from langchain_core.callbacks import BaseCallbackHandler
except Exception:  # noqa: BLE001
    BaseCallbackHandler = object  # type: ignore[assignment,misc]

_logger = logging.getLogger("audit")
if not _logger.handlers:
    _h = logging.StreamHandler()
    _h.setFormatter(logging.Formatter("AUDIT %(message)s"))
    _logger.addHandler(_h)
    _logger.setLevel(logging.INFO)
    _logger.propagate = False

_BUFFER: collections.deque = collections.deque(maxlen=int(os.getenv("AUDIT_BUFFER_SIZE", "2000")))
_LOCK = threading.Lock()

# 値を伏せるキー (ツール引数などに混ざった場合の保険)
_SECRET_KEY = re.compile(r"(token|secret|password|passwd|authorization|api[_-]?key|credential)", re.I)
_MAX_VALUE = 300


def _clip(v: Any, n: int = _MAX_VALUE) -> Any:
    if isinstance(v, str):
        return v if len(v) <= n else v[:n] + f"…(+{len(v) - n})"
    return v


def sanitize(obj: Any, depth: int = 0) -> Any:
    """ログに出して良い形にする: 秘密のキーは伏せ、長い文字列は切り詰める。"""
    if depth > 4:
        return "…"
    if isinstance(obj, dict):
        return {
            str(k): ("***" if _SECRET_KEY.search(str(k)) else sanitize(v, depth + 1))
            for k, v in list(obj.items())[:40]
        }
    if isinstance(obj, (list, tuple, set)):
        return [sanitize(v, depth + 1) for v in list(obj)[:20]]
    if isinstance(obj, (int, float, bool)) or obj is None:
        return obj
    return _clip(str(obj))


def describe_text(text: str) -> dict:
    """メッセージ本文は、長さ・ハッシュ・先頭の一部だけを記録する。"""
    text = text or ""
    d = {"len": len(text), "sha256": hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16]}
    n = int(os.getenv("AUDIT_PROMPT_PREVIEW", "120"))
    if n > 0:
        d["preview"] = _clip(text.replace("\n", " "), n)
    return d


def client_ip(request: Any) -> str:
    try:
        xff = request.headers.get("x-forwarded-for", "")
        if xff:
            return xff.split(",")[0].strip()
        return request.client.host if request.client else ""
    except Exception:  # noqa: BLE001
        return ""


def _rotate_if_needed(path: str) -> None:
    """サイズを超えたら path -> path.1 -> path.2 … と回転する。呼び出し側が _LOCK を持つこと。"""
    try:
        if os.path.getsize(path) < int(os.getenv("AUDIT_LOG_MAX_BYTES", str(20 * 1024 * 1024))):
            return
    except OSError:
        return
    keep = int(os.getenv("AUDIT_LOG_BACKUPS", "5"))
    for i in range(keep - 1, 0, -1):
        src, dst = f"{path}.{i}", f"{path}.{i + 1}"
        if os.path.exists(src):
            os.replace(src, dst)
    os.replace(path, f"{path}.1")


def load_from_file(path: str | None = None, limit: int | None = None) -> int:
    """ファイルの末尾から直近分をバッファに読み戻す。読み込んだ件数を返す。壊れた行は飛ばす。"""
    path = path or os.getenv("AUDIT_LOG_FILE", "")
    if not path:
        return 0
    limit = limit or _BUFFER.maxlen or 2000
    lines: list[str] = []
    try:
        for f in (f"{path}.1", path):          # 古い方から
            if os.path.exists(f):
                with open(f, encoding="utf-8", errors="replace") as fh:
                    lines.extend(fh.readlines()[-limit:])
        n = 0
        with _LOCK:
            for ln in lines[-limit:]:
                try:
                    rec = json.loads(ln)
                    if isinstance(rec, dict) and "event" in rec:
                        _BUFFER.append(rec)
                        n += 1
                except ValueError:
                    continue
        return n
    except Exception:  # noqa: BLE001
        return 0


def audit(event: str, actor: str = "", outcome: str = "ok", **fields: Any) -> None:
    """監査イベントを 1 件記録する。outcome は ok / denied / error など。"""
    try:
        rec = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "id": uuid.uuid4().hex[:12],
            "event": event,
            "actor": actor or "unknown",
            "outcome": outcome,
        }
        rec.update(sanitize({k: v for k, v in fields.items() if v not in (None, "")}))   # キー名で秘密を伏せる
        line = json.dumps(rec, ensure_ascii=False, separators=(",", ":"))
        with _LOCK:
            _BUFFER.append(rec)
        _logger.info(line)
        try:
            from agent.orchestrator import telemetry
            telemetry.count(event, outcome)
        except Exception:  # noqa: BLE001
            pass
        path = os.getenv("AUDIT_LOG_FILE", "")
        if path:
            with _LOCK:
                _rotate_if_needed(path)
                with open(path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
    except Exception:  # noqa: BLE001
        pass


def recent(limit: int = 100, actor: str = "", event: str = "", outcome: str = "") -> list[dict]:
    """新しい順に返す。"""
    with _LOCK:
        items = list(_BUFFER)
    out = []
    for r in reversed(items):
        if actor and r.get("actor") != actor:
            continue
        if event and r.get("event") != event:
            continue
        if outcome and r.get("outcome") != outcome:
            continue
        out.append(r)
        if len(out) >= max(1, min(limit, 1000)):
            break
    return out


class AuditToolCallback(BaseCallbackHandler):
    """LangChain / LangGraph のツール呼び出しを監査する。config["callbacks"] に渡すと、
    サブエージェントのツールにも伝播する (グラフのコードに手を入れない)。"""

    def __init__(self, actor: str, thread_id: str = "", roles: list[str] | None = None):
        self.actor = actor
        self.thread_id = thread_id
        self.roles = roles or []
        self._started: dict[Any, tuple[str, float]] = {}

    def on_tool_start(self, serialized, input_str, *, run_id, **kwargs):  # noqa: ANN001
        try:
            name = (serialized or {}).get("name") or kwargs.get("name") or "tool"
            self._started[run_id] = (name, time.monotonic())
            args = kwargs.get("inputs") if isinstance(kwargs.get("inputs"), dict) else input_str
            audit("tool_call", self.actor, "start", tool=name, thread_id=self.thread_id, args=args, roles=self.roles)
        except Exception:  # noqa: BLE001
            pass

    def on_tool_end(self, output, *, run_id, **kwargs):  # noqa: ANN001
        try:
            name, t0 = self._started.pop(run_id, ("tool", time.monotonic()))
            ok = True
            content = getattr(output, "content", output)
            if isinstance(content, dict) and content.get("success") is False:
                ok = False
            audit(
                "tool_call", self.actor, "ok" if ok else "error", tool=name, thread_id=self.thread_id,
                ms=int((time.monotonic() - t0) * 1000),
                error=(content.get("error") if isinstance(content, dict) and not ok else None),
            )
        except Exception:  # noqa: BLE001
            pass

    def on_tool_error(self, error, *, run_id, **kwargs):  # noqa: ANN001
        try:
            name, t0 = self._started.pop(run_id, ("tool", time.monotonic()))
            audit("tool_call", self.actor, "error", tool=name, thread_id=self.thread_id,
                  ms=int((time.monotonic() - t0) * 1000), error=str(error))
        except Exception:  # noqa: BLE001
            pass
