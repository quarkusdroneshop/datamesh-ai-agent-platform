"""GPU Tool — Qwen4 用の GPU ノードの状態確認・確保・延長・停止 (チャットから)。

設計: docs/implementation/gpu-provisioning-tool-design.md
- 確保は、watcher の ensure Job (coding_gpu.request_up) が行う。チャットの切断や Orchestrator の再起動に影響されない。
  ensure Job は、GPU_TARGETS の順 (安い順) に試し、全て容量不足なら、待って再試行する。
- 確保・延長・停止は、費用が発生する/止まる操作なので、承認が必要 (admin のみ)。
- MachineSet は、GPU_TARGETS に載っているものだけを扱う (GPU 1 枚の -gpu は載せない)。ワイルドカードは使わない。
- 所有者が ensure (coding-ensure) のものだけを、延長・停止する。人が手で増やしたものは、触らない。
- Tool はエラーを dict で返し、例外を LLM に渡さない。
"""
from __future__ import annotations

import time
from typing import Any

import httpx
import structlog
from langchain_core.tools import tool

from agent.common import gpu_remote
from agent.orchestrator import coding_gpu as G

log = structlog.get_logger(__name__)

_MAPI_NS = "openshift-machine-api"
_MS_PATH = "/apis/machine.openshift.io/v1beta1/namespaces/" + _MAPI_NS + "/machinesets/{ms}"
_DEP_PATH = "/apis/apps/v1/namespaces/{ns}/deployments/{dep}"
EXPIRES = "datamesh-watcher/expires-at"
OWNER = "datamesh-watcher/owner"
ENSURE_OWNER = "coding-ensure"


def _call(method: str, path: str, body: dict | None = None) -> tuple[bool, Any]:
    """Kubernetes API (Pod の ServiceAccount)。PATCH は merge-patch。"""
    try:
        token = open(f"{G._SA}/token").read().strip()
        headers = {"Authorization": f"Bearer {token}"}
        if method == "PATCH":
            headers["Content-Type"] = "application/merge-patch+json"
        r = httpx.request(method, "https://kubernetes.default.svc" + path, headers=headers, json=body,
                          verify=f"{G._SA}/ca.crt", timeout=20)
        if r.status_code >= 400:
            return False, f"HTTP {r.status_code}: {r.text[:200]}"
        return True, r.json()
    except Exception as e:  # noqa: BLE001
        return False, str(e)


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _check_hours(hours: float) -> str | None:
    if not (0 < float(hours) <= G.MAX_HOURS):
        return f"hours は 0 より大きく、{G.MAX_HOURS:g} 以下にしてください (自動停止の上限)"
    return None


def _machinesets() -> list[dict]:
    """GPU_TARGETS の MachineSet の状態。"""
    out = []
    for ms, dep in G._targets():
        ok, cur = _call("GET", _MS_PATH.format(ms=ms))
        if not ok:
            out.append({"machineset": ms, "deployment": dep, "error": str(cur)})
            continue
        ann = cur.get("metadata", {}).get("annotations", {}) or {}
        out.append({
            "machineset": ms, "deployment": dep,
            "instanceType": cur.get("spec", {}).get("template", {}).get("spec", {}).get("providerSpec", {})
                               .get("value", {}).get("instanceType"),
            "replicas": int(cur.get("spec", {}).get("replicas", 0) or 0),
            "ready": int(cur.get("status", {}).get("readyReplicas", 0) or 0),
            "owner": ann.get(OWNER), "expiresAt": ann.get(EXPIRES),
        })
    return out


def _active(mss: list[dict]) -> list[dict]:
    return [m for m in mss if m.get("replicas", 0) >= 1]


@tool
def gpu_status() -> dict[str, Any]:
    """Qwen4 (Coding Agent の LLM) の GPU の状態を返す (読み取り専用)。

    起動中/停止中、確保している MachineSet (インスタンスの種類、所有者、自動停止の期限)、
    確保の Job の状態 (試行の回数、失敗の理由) を含む。
    """
    try:
        mss = _machinesets()
        active = _active(mss)
        remote = gpu_remote.summary(gpu_remote.read_remote())       # APAC の EC2 (キーは含めない)
        msg = ("GPU を確保しています。自動停止の期限: " + ", ".join(f"{a['machineset']}: {a.get('expiresAt')}" for a in active)) \
            if active else "GPU は確保していません (課金は発生していません)"
        if remote:
            msg = f"APAC ({remote['region']}) の EC2 ({remote['instance_type']}) で確保しています。自動終了の期限: {remote['expires_at']} UTC (課金が発生しています)"
        return {
            "success": True,
            "coding_llm": G.status(),
            "active": active,
            "remote": remote,
            "candidates": [f"{m['machineset']} ({m.get('instanceType')})" for m in mss],
            "message": msg,
        }
    except Exception as e:  # noqa: BLE001
        return {"success": False, "error": str(e)}


@tool
def gpu_up(hours: float = 4.0) -> dict[str, Any]:
    """Qwen4 用の GPU ノードを確保する。10〜40 分かかる。容量不足なら、待って再試行する。

    ⚠️ 課金が始まります (確保できたインスタンスの料金。失敗している間は発生しない)。承認が必要です。
    候補は GPU_TARGETS の順 (g6e.12xlarge → g6e.24xlarge → p4d.24xlarge)。確保できるまで、再試行する。
    すぐに返る (確保は ensure Job が行う)。進捗は gpu_status で見る。

    Args:
        hours: 確保したあと、自動停止するまでの時間 (上限は ENSURE_MAX_HOURS、既定 12)
    """
    try:
        problem = _check_hours(hours)
        if problem:
            return {"success": False, "error": problem}
        res = G.request_up(float(hours))
        log.warning("gpu_up.requested", hours=hours, state=res.get("state"))
        return {"success": res.get("state") != "failed", **res,
                "note": f"確保できたあと {hours:g} 時間で自動停止します。確保できるまで課金は発生しません。進捗は gpu_status で確認できます。"}
    except Exception as e:  # noqa: BLE001
        return {"success": False, "error": str(e)}


@tool
def gpu_extend(hours: float) -> dict[str, Any]:
    """確保している GPU の自動停止の期限を、いまから hours 時間後に変える。

    ⚠️ 課金が延びます。承認が必要です。確保している (ensure が所有する) MachineSet だけが対象です。

    Args:
        hours: いまから何時間後に止めるか (上限は ENSURE_MAX_HOURS、既定 12)
    """
    try:
        problem = _check_hours(hours)
        if problem:
            return {"success": False, "error": problem}
        mine = [m for m in _active(_machinesets()) if m.get("owner") == ENSURE_OWNER]
        if not mine:
            return {"success": False, "error": "延長できる GPU がありません (ensure が確保したものが無い。人が手で増やしたものは、触りません)"}
        new = _iso(time.time() + float(hours) * 3600)
        done = []
        for m in mine:
            ok, out = _call("PATCH", _MS_PATH.format(ms=m["machineset"]), {"metadata": {"annotations": {EXPIRES: new}}})
            if not ok:
                return {"success": False, "error": f"{m['machineset']} の期限を変更できません: {out}", "extended": done}
            done.append(m["machineset"])
        log.warning("gpu_extend.executed", machinesets=done, expires=new)
        return {"success": True, "extended": done, "expiresAt": new,
                "message": f"自動停止の期限を {new} (UTC) にしました"}
    except Exception as e:  # noqa: BLE001
        return {"success": False, "error": str(e)}


@tool
def gpu_down() -> dict[str, Any]:
    """確保している GPU を、期限を待たずに停止する (モデルを 0 → MachineSet を 0)。課金が止まる。

    ⚠️ Qwen4 が使えなくなります (Coding Agent が動かなくなる)。承認が必要です。
    ensure が確保したものだけが対象です。人が手で増やしたものは、触りません。
    """
    try:
        mss = _machinesets()
        mine = [m for m in _active(mss) if m.get("owner") == ENSURE_OWNER]
        others = [m["machineset"] for m in _active(mss) if m.get("owner") != ENSURE_OWNER]
        stopped, errors = [], []
        for m in mine:
            ok_d, out_d = _call("PATCH", _DEP_PATH.format(ns=G.MODEL_NS, dep=m["deployment"]) + "/scale", {"spec": {"replicas": 0}})
            if not ok_d:
                errors.append(f"{m['deployment']}: {out_d}")
            ok_m, out_m = _call("PATCH", _MS_PATH.format(ms=m["machineset"]) + "/scale", {"spec": {"replicas": 0}})
            if not ok_m:
                errors.append(f"{m['machineset']}: {out_m} (課金が続きます。手動で確認してください)")
                continue
            _call("PATCH", _MS_PATH.format(ms=m["machineset"]), {"metadata": {"annotations": {OWNER: None, EXPIRES: None}}})
            stopped.append(m["machineset"])
        log.warning("gpu_down.executed", stopped=stopped, errors=errors)
        remote = None
        if gpu_remote.read_remote(include_expired=True):      # APAC の EC2 も、終了する (AWS の認証情報を持つ Job が行う)
            remote = G.request_remote_down()
            if remote.get("state") == "failed":
                errors.append(f"APAC の EC2: {remote.get('message')} (課金が続きます。手動で確認してください)")
        if not mine and not others and remote is None:
            return {"success": True, "stopped": [], "message": "停止するものはありません (GPU は確保していません)"}
        res = {"success": not errors, "stopped": stopped}
        if remote:
            res["remote"] = remote.get("message")
        if errors:
            res["error"] = "; ".join(errors)
        if others:
            res["skipped"] = others
            res["note"] = "所有者が ensure ではない MachineSet は、停止していません (手で確保したもの): " + ", ".join(others)
        return res
    except Exception as e:  # noqa: BLE001
        return {"success": False, "error": str(e)}
