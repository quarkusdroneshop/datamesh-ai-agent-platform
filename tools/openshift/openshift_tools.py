"""OpenShift Tool — kubectl/oc 経由でクラスター操作を行うツール群。

設計原則:
- AI は直接クラスターリソースを変更しない → ツール経由で操作する
- 破壊的操作 (delete/scale-to-zero) は requires_approval=True のメタデータを付与
- 全ての操作は structlog で記録し Audit 証跡を残す
"""
from __future__ import annotations

import os
import shutil
import subprocess
from typing import Any

import httpx
import structlog
from langchain_core.tools import tool

log = structlog.get_logger(__name__)

_OC_CMD = os.getenv("OC_CMD", "oc")       # oc または kubectl
_NAMESPACE = os.getenv("OPENSHIFT_NAMESPACE", "ai-agent-platform")

# A/B/C サイト(quarkusdroneshop-demo が動いている各 OpenShift クラスター)向け。
# tools/kafka/admin_tools.py の _mm2_api_config と同じパターンで、
# <SITE>_K8S_API_SERVER / <SITE>_K8S_TOKEN 環境変数からサイトごとの
# Kubernetes API サーバーアドレスと閲覧用トークンを読む。
# (MM2一時停止用のトークンは kafkamirrormaker2 リソースのみに絞られた
# スコープであり、Namespace/Pod/Service/Route の閲覧には使えないため、
# 別途 view 権限のトークンをこの環境変数名で用意する必要がある)
_SITES = ["asite", "bsite", "csite"]
_SITE_DISPLAY_NAMES = {"asite": "Aサイト", "bsite": "Bサイト", "csite": "Cサイト"}
_API_TIMEOUT_SECONDS = 15


def _run(args: list[str], timeout: int = 30) -> tuple[bool, str]:
    """oc/kubectl コマンドを実行し (success, output) を返す。
    「自身のドメイン」(このAI Agentが動いているクラスター)向け。"""
    cmd = [_OC_CMD, *args]
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, check=False
        )
        if result.returncode == 0:
            return True, result.stdout.strip()
        return False, result.stderr.strip()
    except subprocess.TimeoutExpired:
        return False, f"コマンドタイムアウト ({timeout}s): {' '.join(cmd)}"
    except FileNotFoundError:
        return False, f"コマンドが見つかりません: {_OC_CMD}"


_SA_DIR = "/var/run/secrets/kubernetes.io/serviceaccount"


def _oc_available() -> bool:
    """oc / kubectl がこのコンテナにあるか。オーケストレーターのイメージには入っていない。"""
    return shutil.which(_OC_CMD) is not None


def _site_k8s_config(site: str) -> tuple[str, str] | None:
    """<site>_K8S_API_SERVER / <site>_K8S_TOKEN 環境変数から接続情報を返す。
    未設定の場合は None (呼び出し元でエラーとして返す)。
    site が "self" のときは、このPodのサービスアカウント (自身のドメイン) の接続情報を返す。"""
    if site == "self":
        try:
            with open(f"{_SA_DIR}/token") as f:
                token = f.read().strip()
        except OSError:
            return None
        host = os.environ.get("KUBERNETES_SERVICE_HOST", "kubernetes.default.svc")
        return f"https://{host}:{os.environ.get('KUBERNETES_SERVICE_PORT', '443')}", token
    api_server = os.environ.get(f"{site.upper()}_K8S_API_SERVER")
    token = os.environ.get(f"{site.upper()}_K8S_TOKEN")
    if not api_server or not token:
        return None
    return api_server, token


def _site_api_get(site: str, path: str) -> tuple[bool, Any]:
    """指定サイトの Kubernetes/OpenShift REST API に GET リクエストを送る。
    戻り値は (success, json または エラーメッセージ)。"""
    config = _site_k8s_config(site)
    if config is None:
        return False, (
            f"{site} のAPI接続情報が未設定です "
            f"({site.upper()}_K8S_API_SERVER / {site.upper()}_K8S_TOKEN 環境変数が必要)"
        )
    api_server, token = config
    try:
        resp = httpx.get(
            f"{api_server}{path}",
            headers={"Authorization": f"Bearer {token}"},
            # NOTE: 各サイトのKubernetes APIサーバー証明書はサイトごとのクラスタ内CAが
            # 発行しており、このコンテナイメージにCAバンドルを同梱していないため
            # 検証をスキップする(tools/kafka/admin_tools.py の _set_mm2_pause と同じ理由)。
            verify=(f"{_SA_DIR}/ca.crt" if site == "self" and os.path.exists(f"{_SA_DIR}/ca.crt") else False),
            timeout=_API_TIMEOUT_SECONDS,
        )
        if resp.status_code == 403 and site == "self":
            return False, (f"権限がありません (403): このAI Agent のサービスアカウントに、{path} の読み取り権限がありません。"
                           "クラスターの管理者に、view 相当の権限を付けてもらってください")
        resp.raise_for_status()
        ctype = resp.headers.get("content-type", "")
        return True, (resp.json() if "json" in ctype else resp.text)
    except Exception as e:
        return False, str(e)


def _validate_site(site: str) -> str | None:
    """site が空文字(自身のドメイン)または既知のサイト名であることを確認する。
    不正な場合はエラーメッセージを返し、問題なければ None を返す。"""
    if site and site not in _SITES:
        return f"未知の site: {site}。空文字(自身のドメイン)または {_SITES} のいずれかを指定してください。"
    return None


# ─── Read 系 ──────────────────────────────────────────────────────────────────

@tool
def list_sites() -> dict[str, Any]:
    """問い合わせ可能なサイト一覧を返す。「自身のドメイン」(このAI Agentが
    動いているクラスター、site を指定しない場合)と、A/B/Cサイト(それぞれ
    <SITE>_K8S_API_SERVER / <SITE>_K8S_TOKEN 環境変数が設定されていれば
    問い合わせ可能)を区別して報告する際に使うこと。"""
    configured = [s for s in _SITES if _site_k8s_config(s) is not None]
    return {
        "self": "site 引数を空にすると、このAI Agentが動いているクラスター(自身のドメイン)を問い合わせる",
        "sites": _SITES,
        "configured_sites": configured,
        "unconfigured_sites": [s for s in _SITES if s not in configured],
        "success": True,
    }


@tool
def list_namespaces(site: str = "") -> dict[str, Any]:
    """Namespace 一覧を取得する。

    Args:
        site: "asite"/"bsite"/"csite" のいずれか。空文字の場合は
            このAI Agentが動いているクラスター(自身のドメイン)を対象にする。
    """
    if (err := _validate_site(site)) is not None:
        return {"error": err, "success": False}

    if not site and _oc_available():
        ok, output = _run(["get", "namespaces"])
        if not ok:
            return {"error": output, "success": False}
        return {"site": "self", "namespaces": output, "success": True}
    site = site or "self"

    ok, data = _site_api_get(site, "/api/v1/namespaces")
    if not ok and "403" in str(data) and site != "self":
        # 各サイトの閲覧用トークンは、アプリの Namespace だけの view 権限で、クラスター全体の Namespace 一覧は読めない (仕様)
        known = [n for n in os.getenv("SITE_NAMESPACES", "quarkusdroneshop-demo").split(",") if n]
        return {"site": site, "namespaces": [{"name": n, "status": "readable"} for n in known], "success": True,
                "note": "このトークンはクラスター全体の Namespace 一覧を読めません。上の Namespace を、get_pods(namespace=...) で調べてください。"}
    if not ok:
        log.error("list_namespaces.failed", site=site, error=data)
        return {"error": f"Namespace一覧取得エラー ({_SITE_DISPLAY_NAMES.get(site, site)}): {data}", "success": False}

    namespaces = [
        {
            "name": item["metadata"]["name"],
            "status": item.get("status", {}).get("phase", "unknown"),
        }
        for item in data.get("items", [])
    ]
    return {"site": site, "namespaces": namespaces, "success": True}


@tool
def get_pods(namespace: str = "", label_selector: str = "", site: str = "") -> dict[str, Any]:
    """指定 Namespace の Pod 一覧を取得する。

    Args:
        namespace: 対象 Namespace (空の場合はデフォルト Namespace を使用)
        label_selector: ラベルセレクタ例 "app=ai-agent-orchestrator"
        site: "asite"/"bsite"/"csite" のいずれか。空文字の場合は
            このAI Agentが動いているクラスター(自身のドメイン)を対象にする。
    """
    if (err := _validate_site(site)) is not None:
        return {"error": err, "success": False}

    if not site and _oc_available():
        ns = namespace or _NAMESPACE
        args = ["get", "pods", "-n", ns, "-o", "wide"]
        if label_selector:
            args += ["-l", label_selector]

        ok, output = _run(args)
        if not ok:
            log.error("get_pods.failed", namespace=ns, error=output)
            return {"error": output, "success": False}

        log.info("get_pods.success", namespace=ns)
        return {"site": "self", "namespace": ns, "pods": output, "success": True}

    if not site:
        site, namespace = "self", namespace or _NAMESPACE
    if not namespace:
        return {"error": "site を指定する場合、namespace も指定してください。", "success": False}

    path = f"/api/v1/namespaces/{namespace}/pods"
    if label_selector:
        path += f"?labelSelector={label_selector}"

    ok, data = _site_api_get(site, path)
    if not ok:
        log.error("get_pods.failed", site=site, namespace=namespace, error=data)
        return {"error": f"Pod一覧取得エラー ({_SITE_DISPLAY_NAMES.get(site, site)}): {data}", "success": False}

    def _reason(item: dict) -> str:
        """コンテナの待機・異常終了の理由 (CrashLoopBackOff / ImagePullBackOff / OOMKilled / Error など)。正常なら空。"""
        out = []
        for c in item.get("status", {}).get("initContainerStatuses", []) + item.get("status", {}).get("containerStatuses", []):
            st = c.get("state", {})
            w = (st.get("waiting") or {}).get("reason")
            t = (st.get("terminated") or {})
            last = (c.get("lastState", {}).get("terminated") or {}).get("reason")
            if w and w not in ("PodInitializing", "ContainerCreating"):
                out.append(w + (f" (直前: {last})" if last else ""))
            elif t.get("reason") not in (None, "Completed"):
                out.append(t["reason"])
        return ", ".join(dict.fromkeys(out))

    pods = [
        {
            "name": item["metadata"]["name"],
            "app": (item["metadata"].get("labels") or {}).get("app")
                   or (item["metadata"].get("labels") or {}).get("app.kubernetes.io/name", ""),
            "problem": _reason(item),
            "phase": item.get("status", {}).get("phase", "unknown"),
            "ready": all(
                c.get("ready", False)
                for c in item.get("status", {}).get("containerStatuses", [])
            ) if item.get("status", {}).get("containerStatuses") else False,
            "restarts": sum(
                c.get("restartCount", 0)
                for c in item.get("status", {}).get("containerStatuses", [])
            ),
        }
        for item in data.get("items", [])
    ]
    return {"site": site, "namespace": namespace, "pods": pods, "success": True}


@tool
def find_unhealthy_pods(site: str = "", namespaces: str = "") -> dict[str, Any]:
    """異常な Pod (CrashLoopBackOff / Error / ImagePullBackOff / OOMKilled / 起動していない) を、まとめて探す。
    「AサイトでCrashLoopBackOffやErrorのDeploymentは?」のように、サイトやクラスターの Pod / Deployment の
    異常を聞かれたときに、最初に使う (OpsManager の状態 get_ops_status ではなく、クラスターの実際の Pod を見る)。

    Args:
        site: "asite"/"bsite"/"csite"。空文字なら自身のドメイン (このAI Agentが動いているクラスター)。
        namespaces: 調べる Namespace をカンマ区切りで (空なら、サイトは quarkusdroneshop-demo だけ。サイトの閲覧用トークンは、この Namespace の view 権限だけを持つ。
            自身のドメインは、読める主な Namespace)。
    """
    if (err := _validate_site(site)) is not None:
        return {"error": err, "success": False}
    if namespaces:
        targets = [n.strip() for n in namespaces.split(",") if n.strip()]
    elif site:
        targets = [n for n in os.getenv("SITE_NAMESPACES", "quarkusdroneshop-demo").split(",") if n]
    else:
        targets = [n for n in os.getenv(
            "SELF_NAMESPACES",
            "ai-agent-platform,ai-model-serving,datamesh-console,openmetadata,quarkusdroneshop-rhdh,keycloak").split(",") if n]
    bad: list[dict] = []
    errors: list[str] = []
    not_readable: list[str] = []
    checked = 0
    for ns in targets:
        r = get_pods.invoke({"namespace": ns, "site": site})
        if not r.get("success") or not isinstance(r.get("pods"), list):
            if "403" in str(r.get("error", "")):
                # 閲覧用トークンの権限の範囲外 (設計どおり)。故障やトークンの不具合ではない
                not_readable.append(ns)
            else:
                errors.append(f"{ns}: {str(r.get('error', '不明'))[:120]}")
            continue
        for pod in r["pods"]:
            checked += 1
            if pod.get("phase") == "Succeeded":
                continue          # 完了した Job / Build の Pod
            if pod.get("problem") or not pod.get("ready") or pod.get("phase") in ("Failed", "Pending", "Unknown"):
                bad.append({"namespace": ns, "pod": pod["name"], "app": pod.get("app", ""), "phase": pod.get("phase"),
                            "problem": pod.get("problem") or "", "ready": pod.get("ready"), "restarts": pod.get("restarts", 0)})
    by_app: dict[str, list[str]] = {}
    for b in bad:
        by_app.setdefault(f"{b['namespace']}/{b['app'] or b['pod']}", []).append(b["problem"] or b["phase"] or "not ready")
    return {"site": site or "self", "checked_pods": checked, "namespaces": targets, "unhealthy": bad[:50],
            "unhealthy_count": len(bad), "by_app": {k: sorted(set(v)) for k, v in by_app.items()},
            "errors": errors, "not_readable_namespaces": not_readable,
            **({"note": "not_readable_namespaces は、このトークンの権限の範囲外 (設計どおり) で、読めなかった Namespace。"
                        "権限の不具合ではなく、これらの Pod の状態は未確認。"} if not_readable else {}),
            "success": True}


@tool
def list_services(namespace: str, site: str = "") -> dict[str, Any]:
    """指定 Namespace の Service 一覧を取得する。

    Args:
        namespace: 対象 Namespace
        site: "asite"/"bsite"/"csite" のいずれか。空文字の場合は
            このAI Agentが動いているクラスター(自身のドメイン)を対象にする。
    """
    if (err := _validate_site(site)) is not None:
        return {"error": err, "success": False}

    if not site and _oc_available():
        ok, output = _run(["get", "services", "-n", namespace, "-o", "wide"])
        if not ok:
            return {"error": output, "success": False}
        return {"site": "self", "namespace": namespace, "services": output, "success": True}
    site = site or "self"

    ok, data = _site_api_get(site, f"/api/v1/namespaces/{namespace}/services")
    if not ok:
        log.error("list_services.failed", site=site, namespace=namespace, error=data)
        return {"error": f"Service一覧取得エラー ({_SITE_DISPLAY_NAMES.get(site, site)}): {data}", "success": False}

    services = [
        {
            "name": item["metadata"]["name"],
            "type": item.get("spec", {}).get("type", "ClusterIP"),
            "cluster_ip": item.get("spec", {}).get("clusterIP", ""),
            "ports": [
                f"{p.get('port')}:{p.get('targetPort')}/{p.get('protocol', 'TCP')}"
                for p in item.get("spec", {}).get("ports", [])
            ],
        }
        for item in data.get("items", [])
    ]
    return {"site": site, "namespace": namespace, "services": services, "success": True}


@tool
def list_routes(namespace: str, site: str = "") -> dict[str, Any]:
    """指定 Namespace の Route (OpenShift の外部公開URL) 一覧を取得する。

    Args:
        namespace: 対象 Namespace
        site: "asite"/"bsite"/"csite" のいずれか。空文字の場合は
            このAI Agentが動いているクラスター(自身のドメイン)を対象にする。
    """
    if (err := _validate_site(site)) is not None:
        return {"error": err, "success": False}

    if not site and _oc_available():
        ok, output = _run(["get", "routes", "-n", namespace, "-o", "wide"])
        if not ok:
            return {"error": output, "success": False}
        return {"site": "self", "namespace": namespace, "routes": output, "success": True}
    site = site or "self"

    ok, data = _site_api_get(
        site, f"/apis/route.openshift.io/v1/namespaces/{namespace}/routes"
    )
    if not ok:
        log.error("list_routes.failed", site=site, namespace=namespace, error=data)
        return {"error": f"Route一覧取得エラー ({_SITE_DISPLAY_NAMES.get(site, site)}): {data}", "success": False}

    routes = [
        {
            "name": item["metadata"]["name"],
            "host": item.get("spec", {}).get("host", ""),
            "to_service": item.get("spec", {}).get("to", {}).get("name", ""),
            "tls": item.get("spec", {}).get("tls", {}).get("termination", "") if item.get("spec", {}).get("tls") else "",
        }
        for item in data.get("items", [])
    ]
    return {"site": site, "namespace": namespace, "routes": routes, "success": True}


@tool
def get_pod_logs(pod_name: str, namespace: str = "", tail_lines: int = 100) -> dict[str, Any]:
    """Pod のログを取得する。

    Args:
        pod_name: Pod 名
        namespace: 対象 Namespace
        tail_lines: 取得する末尾行数 (デフォルト 100)
    """
    ns = namespace or _NAMESPACE
    if not _oc_available():
        ok, text = _site_api_get("self", f"/api/v1/namespaces/{ns}/pods/{pod_name}/log?tailLines={int(tail_lines)}")
        if not ok:
            return {"error": str(text), "success": False}
        return {"pod": pod_name, "namespace": ns, "logs": str(text).strip(), "success": True}
    args = ["logs", pod_name, "-n", ns, f"--tail={tail_lines}"]

    ok, output = _run(args, timeout=15)
    if not ok:
        log.error("get_pod_logs.failed", pod=pod_name, namespace=ns, error=output)
        return {"error": output, "success": False}

    log.info("get_pod_logs.success", pod=pod_name, namespace=ns, lines=tail_lines)
    return {"pod": pod_name, "namespace": ns, "logs": output, "success": True}


@tool
def get_deployment_status(deployment_name: str, namespace: str = "") -> dict[str, Any]:
    """Deployment の状態 (replicas/ready/available) を取得する。

    Args:
        deployment_name: Deployment 名
        namespace: 対象 Namespace
    """
    ns = namespace or _NAMESPACE
    if not _oc_available():
        ok, d = _site_api_get("self", f"/apis/apps/v1/namespaces/{ns}/deployments/{deployment_name}")
        if not ok:
            return {"error": str(d), "success": False}
        st = d.get("status", {})
        return {"deployment": deployment_name, "namespace": ns, "replicas": st.get("replicas", 0),
                "ready": st.get("readyReplicas", 0), "available": st.get("availableReplicas", 0), "success": True}
    args = [
        "get", "deployment", deployment_name, "-n", ns,
        "-o", "jsonpath={.status.replicas}/{.status.readyReplicas}/{.status.availableReplicas}"
    ]

    ok, output = _run(args)
    if not ok:
        log.error("get_deployment_status.failed", deployment=deployment_name, error=output)
        return {"error": output, "success": False}

    parts = output.split("/")
    replicas, ready, available = parts[0], parts[1] if len(parts) > 1 else "?", parts[2] if len(parts) > 2 else "?"
    return {
        "deployment": deployment_name,
        "namespace": ns,
        "replicas": replicas,
        "ready": ready,
        "available": available,
        "success": True,
    }


@tool
def get_events(namespace: str = "", resource_name: str = "") -> dict[str, Any]:
    """Namespace の Event 一覧を取得する。障害調査に使用。

    Args:
        namespace: 対象 Namespace
        resource_name: 特定リソース名でフィルタ (任意)
    """
    ns = namespace or _NAMESPACE
    if not _oc_available():
        path = f"/api/v1/namespaces/{ns}/events"
        if resource_name:
            path += f"?fieldSelector=involvedObject.name%3D{resource_name}"
        ok, data = _site_api_get("self", path)
        if not ok:
            return {"error": str(data), "success": False}
        items = sorted(data.get("items", []), key=lambda e: e.get("lastTimestamp") or e.get("eventTime") or "")[-50:]
        events = [{"time": e.get("lastTimestamp") or e.get("eventTime") or "", "type": e.get("type", ""), "reason": e.get("reason", ""),
                   "object": f"{e.get('involvedObject', {}).get('kind', '')}/{e.get('involvedObject', {}).get('name', '')}",
                   "message": (e.get("message") or "")[:300]} for e in items]
        return {"namespace": ns, "events": events, "success": True}
    args = ["get", "events", "-n", ns, "--sort-by=.lastTimestamp"]
    if resource_name:
        args += ["--field-selector", f"involvedObject.name={resource_name}"]

    ok, output = _run(args)
    if not ok:
        return {"error": output, "success": False}

    return {"namespace": ns, "events": output, "success": True}


# ─── Write 系 (requires_approval メタデータ付き) ────────────────────────────

@tool
def restart_deployment(deployment_name: str, namespace: str = "") -> dict[str, Any]:
    """Deployment をローリング再起動する。

    ⚠️ この操作は実行中の Pod を順次再起動します。承認が必要です。

    Args:
        deployment_name: 再起動する Deployment 名
        namespace: 対象 Namespace
    """
    ns = namespace or _NAMESPACE
    args = ["rollout", "restart", f"deployment/{deployment_name}", "-n", ns]

    ok, output = _run(args)
    if not ok:
        log.error("restart_deployment.failed", deployment=deployment_name, error=output)
        return {"error": output, "success": False}

    log.warning("restart_deployment.executed", deployment=deployment_name, namespace=ns)
    return {
        "deployment": deployment_name,
        "namespace": ns,
        "message": f"Deployment {deployment_name} のローリング再起動を開始しました",
        "success": True,
    }


@tool
def scale_deployment(deployment_name: str, replicas: int, namespace: str = "") -> dict[str, Any]:
    """Deployment のレプリカ数を変更する。

    ⚠️ replicas=0 にするとサービスが停止します。承認が必要です。

    Args:
        deployment_name: Deployment 名
        replicas: 目標レプリカ数 (0〜20)
        namespace: 対象 Namespace
    """
    if replicas < 0 or replicas > 20:
        return {"error": "replicas は 0〜20 の範囲で指定してください", "success": False}

    ns = namespace or _NAMESPACE
    args = ["scale", f"deployment/{deployment_name}", f"--replicas={replicas}", "-n", ns]

    ok, output = _run(args)
    if not ok:
        log.error("scale_deployment.failed", deployment=deployment_name, error=output)
        return {"error": output, "success": False}

    log.warning("scale_deployment.executed", deployment=deployment_name, replicas=replicas, namespace=ns)
    return {
        "deployment": deployment_name,
        "namespace": ns,
        "replicas": replicas,
        "message": f"Deployment {deployment_name} を {replicas} レプリカに変更しました",
        "success": True,
    }


@tool
def apply_manifest(yaml_content: str, namespace: str = "") -> dict[str, Any]:
    """YAML マニフェストを OpenShift に適用する (oc apply -f)。

    ⚠️ クラスター上のリソースが変更されます。承認が必要です。

    Args:
        yaml_content: 適用する YAML 文字列
        namespace: 対象 Namespace (YAML 内の namespace より優先)
    """
    import pathlib
    import tempfile

    ns = namespace or _NAMESPACE
    with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
        f.write(yaml_content)
        tmp_path = f.name

    try:
        args = ["apply", "-f", tmp_path, "-n", ns]
        ok, output = _run(args, timeout=60)
    finally:
        pathlib.Path(tmp_path).unlink(missing_ok=True)

    if not ok:
        log.error("apply_manifest.failed", namespace=ns, error=output)
        return {"error": output, "success": False}

    log.warning("apply_manifest.executed", namespace=ns, output=output)
    return {"namespace": ns, "output": output, "success": True}
