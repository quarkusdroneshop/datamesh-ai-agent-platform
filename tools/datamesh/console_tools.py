"""Datamesh Console (データメッシュのマップ) にアプリを登録・削除するツール。

マップのノードは Datamesh Console の products.json (組み込み) + 実行時登録アプリで構成される。
実行時登録は Console の POST /api/apps (X-Console-Token 必須) で行い、Console の再デプロイは不要。
検知は list_routes / get_pods (読み取り) で行い、登録は register_datamesh_app (承認必須) で行う。
"""
from __future__ import annotations

import os
from typing import Any

import httpx
import structlog
from langchain_core.tools import tool

log = structlog.get_logger()

_DEFAULT_URL = "http://datamesh-console.datamesh-console.svc.cluster.local:8080"


def _base() -> str:
    return os.getenv("DATAMESH_CONSOLE_URL", _DEFAULT_URL).rstrip("/")


def _headers() -> dict[str, str]:
    return {"X-Console-Token": os.getenv("DATAMESH_CONSOLE_TOKEN", "")}


def _call(method: str, path: str, **kw: Any) -> tuple[bool, Any]:
    try:
        r = httpx.request(method, _base() + path, headers=_headers(), timeout=10, **kw)
        try:
            body = r.json()
        except Exception:
            body = r.text[:300]
        if r.status_code >= 400:
            msg = body.get("error") if isinstance(body, dict) else body
            return False, f"HTTP {r.status_code}: {msg}"
        return True, body
    except Exception as e:  # noqa: BLE001
        return False, f"Datamesh Console に接続できません: {e}"


@tool
def list_datamesh_apps() -> dict[str, Any]:
    """データメッシュのマップに載っているアプリ一覧と、アプリが consumes/produces に指定できる
    トピック名(データプロダクトの出力トピック)を返す。登録前に、既に載っているかの確認に使うこと。"""
    ok, cat = _call("GET", "/api/catalog")
    if not ok:
        return {"success": False, "error": cat}
    apps = [
        {k: a.get(k) for k in ("id", "name", "type", "domain", "consumes", "produces", "feeds")}
        | {"registered_at_runtime": bool(a.get("added"))}
        for a in cat.get("apps", [])
    ]
    topics = sorted({t for p in cat.get("products", []) for t in p.get("outputs", []) if t.startswith("dataproduct-")})
    return {
        "success": True,
        "apps": apps,
        "data_product_output_topics": topics,
        "domains": [d["id"] for d in cat.get("domains", [])],
    }


@tool
def register_datamesh_app(
    app_id: str,
    name: str,
    consumes: list[str] | None = None,
    produces: list[str] | None = None,
    feeds: list[str] | None = None,
    domain: str = "homeoffice",
    app_type: str = "consumer",
    url: str = "",
) -> dict[str, Any]:
    """データメッシュのマップにアプリ(UI/サービス)を追加、または登録済みアプリを更新する。
    実行前にユーザーの承認が必要(承認という語を含めて内容を確認すること)。

    Args:
        app_id: 英小文字・数字・ハイフンのみ (例: homecustomer-ui)。組み込みアプリの id は使えない。
        name: 表示名 (例: Customer UI)
        consumes: 読み取るデータプロダクトのトピック (例: ["dataproduct-customer-360"])。
            list_datamesh_apps の data_product_output_topics から選ぶこと。
        produces: 書き込むトピック(通常は空)
        feeds: このアプリが画面/データを渡す先のアプリ id (通常は空)
        domain: sales / fulfillment / inventory / homeoffice
        app_type: consumer など
        url: アプリの URL (任意)
    """
    body = {
        "id": app_id, "name": name, "consumes": consumes or [], "produces": produces or [],
        "feeds": feeds or [], "domain": domain, "type": app_type, "url": url,
    }
    ok, res = _call("POST", "/api/apps", json=body)
    if not ok:
        log.error("register_datamesh_app.failed", app_id=app_id, error=res)
        return {"success": False, "error": res}
    return {"success": True, "app": res.get("app"), "note": "マップに反映済み (Console の再デプロイは不要)"}


@tool
def remove_datamesh_app(app_id: str) -> dict[str, Any]:
    """実行時に登録したアプリをマップから削除する (組み込みアプリは削除できない)。承認必須。"""
    ok, res = _call("DELETE", f"/api/apps/{app_id}")
    return {"success": True, **res} if ok else {"success": False, "error": res}


@tool
def get_ops_status() -> dict[str, Any]:
    """OpsManager (Datamesh Console) が画面に出している、いまの運用状態を、問題のある箇所に絞って返す (読み取り専用)。
    「いま運用上の問題はあるか」「異常な箇所は」「システムの状況は」のような質問には、最初にこのツールを呼ぶこと。
    基盤 (Kafka・Flink・Apicurio・Lakekeeper・MinIO・Trino・Skupper・Debezium・PostgreSQL)、データプロダクトの Flink ジョブ、
    出力トピックの鮮度、スキーマ、承認待ちの件数を含む。結果の problems は、異常 (down) を先に、注意 (warn) を後に並べてある。"""
    ok, res = _call("GET", "/api/ops-summary")
    return {"success": True, **res} if ok else {"success": False, "error": res}


DATAMESH_TOOLS = [list_datamesh_apps, register_datamesh_app, remove_datamesh_app]
# 読み取り専用 (運用エージェント用)
DATAMESH_READ_TOOLS = [get_ops_status]
