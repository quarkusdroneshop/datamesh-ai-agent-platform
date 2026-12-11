"""Validation Tool — 変更後の受け入れ検証 (実環境の観測) を支えるツール群 (すべて読み取り専用)。

設計原則:
- 仕様 (acceptance_examples / 事後条件) を、実環境で「観測できる確認」に落とし、結果を判定する
- 観測だけを行う。テストイベントの送信などの操作を伴う確認は、このモジュールでは行わない
  (操作は人または workflow エージェントが行い、validation は観測結果を判定する)
- HTTP の確認は GET のみ、許可リスト (VALIDATION_BASE_URLS) の URL だけ。リダイレクトは追わない
- スキーマの互換性は、Apicurio Registry (v2 API) の最新のスキーマと、Avro の後方互換の規則で判定する
- 判定ロジックは純粋関数に分け、単体テストできるようにする
- Tool はエラーを dict で返し、例外を LLM に渡さない
"""
from __future__ import annotations

import json
import os
import re
from typing import Any
from urllib.parse import urlparse

import httpx
import structlog
import yaml
from langchain_core.tools import tool

from tools.filesystem.filesystem_tools import _MAX_FILE_SIZE_BYTES, _resolve_safe

log = structlog.get_logger(__name__)

_HTTP_TIMEOUT_SECONDS = 10
_BODY_PREVIEW_CHARS = 500
_SITES = ("", "asite", "bsite", "csite")
_ID_OK = re.compile(r"^[A-Za-z0-9._\-]{1,128}$")


# ─── 1. 受け入れ確認の計画 ───────────────────────────────────────────────────

def build_validation_plan(spec: Any) -> dict[str, Any]:
    """仕様から、実環境で確かめる項目の一覧を作る。観測できる項目 (GET の API) と、操作が要る項目を分ける。"""
    if not isinstance(spec, dict):
        return {"checks": [], "observable_endpoints": [], "notes": ["仕様が YAML のマッピングではありません"]}
    apis = (spec.get("contracts") or {}).get("apis") or ""
    endpoints = [m.group(1) for m in re.finditer(r"GET\s+(\S+)", str(apis))]
    checks: list[dict[str, Any]] = []
    for i, ex in enumerate(spec.get("acceptance_examples") or [], 1):
        if isinstance(ex, dict):
            checks.append({"id": f"AC-{i}", "kind": "acceptance_example", "given": ex.get("given"),
                           "when": ex.get("when"), "then": ex.get("then"), "needs_action": True})
    for item in spec.get("postconditions") or []:
        if isinstance(item, dict):
            checks.append({"id": item.get("id", "?"), "kind": "postcondition", "text": item.get("text"),
                           "needs_action": False})
    notes = []
    if not endpoints:
        notes.append("観測に使える GET の API が contracts.apis にありません。結果の観測方法を人に確認してください")
    return {"feature": spec.get("feature"), "checks": checks, "observable_endpoints": endpoints, "notes": notes}


@tool
def plan_acceptance_checks(spec_path: str) -> dict[str, Any]:
    """機能仕様から、実環境で確かめる項目 (受け入れ例と事後条件) と、観測に使える GET の API を整理する (読み取り専用)。

    needs_action が true の項目は、テストデータの投入など操作が要る。操作は人または workflow エージェントが行う。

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
        return {"success": True, "spec_path": spec_path, **build_validation_plan(spec)}
    except Exception as e:  # noqa: BLE001
        log.error("plan_acceptance_checks.failed", spec=spec_path, error=str(e))
        return {"success": False, "error": str(e)}


# ─── 2. HTTP での観測 (GET のみ・許可リスト) ─────────────────────────────────

def is_allowed_url(url: str, bases: list[str]) -> bool:
    """URL が、許可リストのいずれかと同じオリジンで、そのパス配下にあるかを判定する。"""
    try:
        u = urlparse(url)
        if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password:
            return False
        for b in bases:
            bu = urlparse(b.strip())
            if not bu.hostname or bu.scheme != u.scheme or bu.hostname != u.hostname:
                continue
            if (bu.port or (443 if bu.scheme == "https" else 80)) != (u.port or (443 if u.scheme == "https" else 80)):
                continue
            base_path = bu.path.rstrip("/")
            if u.path == base_path or u.path.startswith(base_path + "/") or base_path == "":
                return True
        return False
    except Exception:  # noqa: BLE001
        return False


_PATH_TOKEN = re.compile(r"[^.\[\]]+|\[\d+\]")


def json_path_get(obj: Any, path: str) -> tuple[bool, Any]:
    """`a.b[0].c` の形のパスで JSON の値を取り出す。(見つかったか, 値)。"""
    cur = obj
    for tok in _PATH_TOKEN.findall(path or ""):
        if tok.startswith("["):
            idx = int(tok[1:-1])
            if not isinstance(cur, list) or idx >= len(cur):
                return False, None
            cur = cur[idx]
        else:
            if not isinstance(cur, dict) or tok not in cur:
                return False, None
            cur = cur[tok]
    return True, cur


def evaluate_http_result(status: int, body_text: str, expect_status: int = 200, json_path: str = "",
                         equals: str = "") -> dict[str, Any]:
    """HTTP の応答が期待どおりかを判定する。"""
    reasons: list[str] = []
    if status != expect_status:
        reasons.append(f"ステータスが {status} (期待: {expect_status})")
    actual: Any = None
    if json_path:
        try:
            ok, actual = json_path_get(json.loads(body_text), json_path)
        except (ValueError, TypeError):
            ok = False
            reasons.append("本文が JSON ではありません")
        else:
            if not ok:
                reasons.append(f"{json_path} が応答にありません")
            elif equals != "":
                try:
                    want = json.loads(equals)
                except ValueError:
                    want = equals
                if isinstance(actual, bool) != isinstance(want, bool) or actual != want:
                    reasons.append(f"{json_path} が {actual!r} (期待: {want!r})")
    return {"passed": not reasons, "reasons": reasons, "actual": actual}


@tool
def check_http_endpoint(url: str, expect_status: int = 200, expect_json_path: str = "",
                        expect_equals: str = "") -> dict[str, Any]:
    """許可された環境の API を GET で呼び、応答が期待どおりかを判定する (読み取り専用)。

    許可する URL は環境変数 VALIDATION_BASE_URLS (カンマ区切り) で指定する。未設定なら実行しない。
    例: url=http://counter:8080/rewards/CUST-1, expect_json_path=balance, expect_equals=10

    Args:
        url: 呼び出す URL (許可リスト内)
        expect_status: 期待する HTTP ステータス
        expect_json_path: 応答 JSON から取り出す値のパス (例: balance, items[0].name)。空なら確認しない
        expect_equals: expect_json_path の値の期待値 (JSON として読める場合は JSON で比較)
    """
    try:
        bases = [b for b in os.getenv("VALIDATION_BASE_URLS", "").split(",") if b.strip()]
        if not bases:
            return {"success": False, "error": "VALIDATION_BASE_URLS が未設定です (検証してよい環境の URL を設定してください)"}
        if not is_allowed_url(url, bases):
            return {"success": False, "error": "許可されていない URL です (VALIDATION_BASE_URLS の配下のみ)"}
        r = httpx.get(url, timeout=_HTTP_TIMEOUT_SECONDS, follow_redirects=False)
        result = evaluate_http_result(r.status_code, r.text, expect_status, expect_json_path, expect_equals)
        return {"success": True, "url": url, "status": r.status_code, **result, "body_preview": r.text[:_BODY_PREVIEW_CHARS]}
    except Exception as e:  # noqa: BLE001
        log.error("check_http_endpoint.failed", url=url, error=str(e))
        return {"success": False, "error": str(e)}


# ─── 3. Avro スキーマの後方互換 ──────────────────────────────────────────────

_PROMOTIONS = {
    "int": {"int", "long", "float", "double"},
    "long": {"long", "float", "double"},
    "float": {"float", "double"},
    "double": {"double"},
    "string": {"string", "bytes"},
    "bytes": {"bytes", "string"},
}
_PRIMITIVES = {"null", "boolean", "int", "long", "float", "double", "bytes", "string"}


def _kind(t: Any) -> str:
    if isinstance(t, list):
        return "union"
    if isinstance(t, str):
        return t if t in _PRIMITIVES else "named"
    if isinstance(t, dict):
        k = t.get("type")
        if isinstance(k, (dict, list)):
            return _kind(k)
        return str(k)   # record / enum / array / map / fixed / (論理型は基底の型)
    return "?"


def _readable(writer: Any, reader: Any, path: str, problems: list[str]) -> None:
    """writer (旧) で書かれたデータを reader (新) で読めるか。読めない箇所を problems に追加する。"""
    if isinstance(writer, list):                                  # 旧が union: 全ての枝が読めること
        for i, w in enumerate(writer):
            _readable(w, reader, f"{path}|{i}", problems)
        return
    if isinstance(reader, list):                                  # 新が union: いずれかの枝が読めること
        for r in reader:
            sub: list[str] = []
            _readable(writer, r, path, sub)
            if not sub:
                return
        problems.append(f"{path}: 新しい union のどの型でも、旧い型 {writer!r} を読めません")
        return
    wk, rk = _kind(writer), _kind(reader)
    if wk in _PROMOTIONS and rk in _PROMOTIONS.get(wk, set()):
        return
    if wk in _PRIMITIVES or rk in _PRIMITIVES:
        if wk != rk:
            problems.append(f"{path}: 型が {wk} から {rk} に変わっています (読めません)")
        return
    if wk != rk:
        problems.append(f"{path}: 型が {wk} から {rk} に変わっています")
        return
    if wk == "named":
        if writer != reader:
            problems.append(f"{path}: 参照する型が {writer} から {reader} に変わっています")
    elif wk == "record":
        if writer.get("name") != reader.get("name"):
            problems.append(f"{path}: レコード名が {writer.get('name')} から {reader.get('name')} に変わっています")
        old = {f["name"]: f for f in writer.get("fields", [])}
        for f in reader.get("fields", []):
            if f["name"] in old:
                _readable(old[f["name"]]["type"], f["type"], f"{path}.{f['name']}", problems)
            elif "default" not in f:
                problems.append(f"{path}.{f['name']}: 追加されたフィールドに default がありません (旧データを読めません)")
    elif wk == "enum":
        missing = set(writer.get("symbols", [])) - set(reader.get("symbols", []))
        if missing and "default" not in reader:
            problems.append(f"{path}: enum から {sorted(missing)} が無くなり、default もありません")
    elif wk == "array":
        _readable(writer.get("items"), reader.get("items"), f"{path}[]", problems)
    elif wk == "map":
        _readable(writer.get("values"), reader.get("values"), f"{path}{{}}", problems)
    elif wk == "fixed":
        if writer.get("size") != reader.get("size") or writer.get("name") != reader.get("name"):
            problems.append(f"{path}: fixed の名前またはサイズが変わっています")


def avro_backward_problems(old_schema: Any, new_schema: Any) -> list[str]:
    """新しいスキーマで、旧いスキーマで書かれたデータを読めるか (後方互換)。読めない点の一覧を返す (空なら互換)。"""
    problems: list[str] = []
    _readable(old_schema, new_schema, "$", problems)
    return problems


@tool
def compare_avro_schemas(old_schema_json: str, new_schema_json: str) -> dict[str, Any]:
    """2 つの Avro スキーマ (JSON 文字列) を比べ、新しいスキーマで旧いデータを読めるか (後方互換) を判定する (読み取り専用・通信なし)。

    Args:
        old_schema_json: 旧いスキーマ
        new_schema_json: 新しいスキーマ
    """
    try:
        problems = avro_backward_problems(json.loads(old_schema_json), json.loads(new_schema_json))
        return {"success": True, "compatible": not problems, "problems": problems}
    except ValueError as e:
        return {"success": False, "error": f"JSON として読めません: {e}"}
    except Exception as e:  # noqa: BLE001
        log.error("compare_avro_schemas.failed", error=str(e))
        return {"success": False, "error": str(e)}


@tool
def check_event_schema_compat(artifact_id: str, new_schema_json: str, site: str = "", group: str = "default") -> dict[str, Any]:
    """Apicurio Registry に登録済みの最新のスキーマと、新しいスキーマの後方互換を判定する (読み取り専用)。

    レジストリはサイトごとに独立している。site が空なら APICURIO_REGISTRY_URL、
    asite / bsite / csite なら <SITE>_APICURIO_REGISTRY_URL を使う。

    Args:
        artifact_id: Apicurio 上のスキーマの ID (例: dataproduct-assembly-line-qdca10)
        new_schema_json: 新しいスキーマ (Avro の JSON 文字列)
        site: 空 / asite / bsite / csite
        group: Apicurio のグループ ID (既定: default)
    """
    try:
        if site not in _SITES:
            return {"success": False, "error": f"site は {', '.join(repr(s) for s in _SITES)} のいずれかです"}
        if not _ID_OK.match(artifact_id or "") or not _ID_OK.match(group or ""):
            return {"success": False, "error": "artifact_id と group は英数字・._- のみ (128 文字以内) にしてください"}
        env = f"{site.upper()}_APICURIO_REGISTRY_URL" if site else "APICURIO_REGISTRY_URL"
        base = os.getenv(env, "").strip().rstrip("/")
        if not base:
            return {"success": False, "error": f"{env} が未設定です"}
        new_schema = json.loads(new_schema_json)
        r = httpx.get(f"{base}/apis/registry/v2/groups/{group}/artifacts/{artifact_id}",
                      timeout=_HTTP_TIMEOUT_SECONDS, follow_redirects=False)
        if r.status_code == 404:
            return {"success": True, "registered": False, "compatible": True,
                    "note": f"{artifact_id} は未登録です (初回の登録なので、互換性の問題はありません)"}
        if r.status_code != 200:
            return {"success": False, "error": f"レジストリがステータス {r.status_code} を返しました"}
        problems = avro_backward_problems(r.json(), new_schema)
        return {"success": True, "registered": True, "site": site or "(自身のドメイン)", "artifact_id": artifact_id,
                "compatible": not problems, "problems": problems}
    except ValueError as e:
        return {"success": False, "error": f"JSON として読めません: {e}"}
    except Exception as e:  # noqa: BLE001
        log.error("check_event_schema_compat.failed", artifact=artifact_id, error=str(e))
        return {"success": False, "error": str(e)}
