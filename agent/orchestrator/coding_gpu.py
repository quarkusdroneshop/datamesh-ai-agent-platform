"""Coding Agent の Qwen4 (GPU) の状態の確認と、起動の要求。

確保そのものは、ウォッチャーを WATCHER_MODE=ensure で起動する Job が行う (AZ を順に試す処理を使い回す)。
ここは、状態を読むことと、Job を作ることだけをする。Pod の ServiceAccount で、Kubernetes API を呼ぶ。
状態: ready (使える) / starting (起動中) / failed (確保できなかった) / stopped (止まっている)。
"""
from __future__ import annotations

import os
import time
from typing import Any

import httpx

_SA = "/var/run/secrets/kubernetes.io/serviceaccount"
AGENT_NS = os.getenv("AGENT_NAMESPACE", "ai-agent-platform")
MODEL_NS = os.getenv("VLLM_NAMESPACE", "ai-model-serving")
CRONJOB = os.getenv("WATCHER_CRONJOB", "datamesh-watcher")
ENSURE_LABEL = "datamesh-watcher/ensure"
MAX_HOURS = float(os.getenv("ENSURE_MAX_HOURS", "12"))
DEFAULT_HOURS = float(os.getenv("ENSURE_HOURS", "4"))
FAILED_VISIBLE_SECONDS = 3600


def _targets() -> list[tuple[str, str]]:
    out = []
    for part in os.getenv("GPU_TARGETS", "").split(","):
        ms, _, dep = part.strip().partition(":")
        if ms.strip() and dep.strip():
            out.append((ms.strip(), dep.strip()))
    return out


def _k8s(method: str, path: str, body: dict | None = None) -> tuple[bool, Any]:
    try:
        token = open(f"{_SA}/token").read().strip()
        r = httpx.request(
            method, "https://kubernetes.default.svc" + path,
            headers={"Authorization": f"Bearer {token}"}, json=body, verify=f"{_SA}/ca.crt", timeout=20,
        )
        if r.status_code >= 400:
            return False, f"HTTP {r.status_code}: {r.text[:200]}"
        return True, r.json()
    except Exception as e:  # noqa: BLE001
        return False, str(e)


def _ready_deployment() -> str | None:
    for _ms, dep in _targets():
        ok, out = _k8s("GET", f"/apis/apps/v1/namespaces/{MODEL_NS}/deployments/{dep}")
        if ok and int(out.get("status", {}).get("readyReplicas", 0) or 0) >= 1:
            return dep
    return None


def _ensure_jobs() -> list[dict]:
    ok, out = _k8s("GET", f"/apis/batch/v1/namespaces/{AGENT_NS}/jobs?labelSelector={ENSURE_LABEL}%3Dtrue")
    items = out.get("items", []) if ok and isinstance(out, dict) else []
    items.sort(key=lambda j: str(j.get("metadata", {}).get("creationTimestamp", "")))
    return items


def _job_state(job: dict) -> str:
    st = job.get("status", {})
    if int(st.get("succeeded", 0) or 0) >= 1:
        return "succeeded"
    for c in st.get("conditions", []) or []:
        if c.get("type") == "Failed" and c.get("status") == "True":
            return "failed"
    return "running"


def _age(job: dict) -> float:
    import calendar
    try:
        t = calendar.timegm(time.strptime(job["metadata"]["creationTimestamp"], "%Y-%m-%dT%H:%M:%SZ"))
        return max(0.0, time.time() - t)
    except (KeyError, ValueError):
        return 0.0


def status() -> dict:
    dep = _ready_deployment()
    if dep:
        return {"state": "ready", "deployment": dep, "message": "Qwen4 は使えます"}
    from agent.common.llm import coding_fallback
    alt = coding_fallback()
    if alt:     # Qwen4 が無くても Qwen3 が応答するなら、それで実施する (Qwen4 の起動は要求しない)
        return {"state": "ready", "model": alt[1], "fallback": True,
                "message": f"Qwen4 は停止していますが、{alt[1]} (Qwen3) が使えるので、それで実施します"}
    jobs = _ensure_jobs()
    if jobs:
        last = jobs[-1]
        s = _job_state(last)
        if s == "running":
            return {"state": "starting", "elapsedSeconds": int(_age(last)),
                    "message": "Qwen4 を起動しています (10〜40 分かかります)"}
        if s == "failed" and _age(last) < FAILED_VISIBLE_SECONDS:
            return {"state": "failed", "message": "GPU を確保できませんでした (全ての AZ で容量不足、または時間切れ)"}
    return {"state": "stopped", "message": "Qwen4 は停止しています"}


def retry_policy() -> tuple[int, float]:
    """容量不足のときの、再試行の回数と間隔 (分)。環境変数 ENSURE_MAX_ATTEMPTS / ENSURE_RETRY_MINUTES。既定は 6 回、20 分おき (約 2 時間)。"""
    attempts = max(1, min(int(os.getenv("ENSURE_MAX_ATTEMPTS", "6")), 24))
    wait_min = max(1.0, min(float(os.getenv("ENSURE_RETRY_MINUTES", "20")), 120.0))
    return attempts, wait_min


def deadline_seconds(attempts: int, wait_min: float) -> int:
    """Job の打ち切り: 1 回の試行 (全候補の確保 + ノード Ready 待ち) は、最大 90 分とみて、再試行の待ちを足す。"""
    base = int(os.getenv("ENSURE_DEADLINE_SECONDS", "5400"))
    return int(base + (attempts - 1) * (wait_min * 60 + 900))


def request_up(hours: float | None = None) -> dict:
    """起動を要求する。既に使える、または起動中なら、何も作らない (二重に確保しない)。"""
    st = status()
    if st["state"] in ("ready", "starting"):
        return st
    h = min(hours or DEFAULT_HOURS, MAX_HOURS)
    ok, cj = _k8s("GET", f"/apis/batch/v1/namespaces/{AGENT_NS}/cronjobs/{CRONJOB}")
    if not ok:
        return {"state": "failed", "message": f"起動を要求できません (CronJob を読めません): {cj}"}
    tpl = cj["spec"]["jobTemplate"]["spec"]["template"]
    pod = {"metadata": {"labels": {ENSURE_LABEL: "true"}}, "spec": dict(tpl["spec"])}
    pod["spec"]["restartPolicy"] = "Never"
    containers = [dict(c) for c in pod["spec"]["containers"]]
    env = [e for e in containers[0].get("env", []) if e.get("name") not in
           ("WATCHER_MODE", "ENSURE_HOURS", "ENSURE_RETRY_MINUTES", "ENSURE_MAX_ATTEMPTS")]
    attempts, wait_min = retry_policy()
    env += [{"name": "WATCHER_MODE", "value": "ensure"}, {"name": "ENSURE_HOURS", "value": str(h)},
            {"name": "ENSURE_RETRY_MINUTES", "value": str(wait_min)}, {"name": "ENSURE_MAX_ATTEMPTS", "value": str(attempts)}]
    containers[0]["env"] = env
    pod["spec"]["containers"] = containers
    job = {
        "apiVersion": "batch/v1", "kind": "Job",
        "metadata": {"generateName": "datamesh-watcher-ensure-", "labels": {ENSURE_LABEL: "true"}},
        "spec": {"backoffLimit": 0, "ttlSecondsAfterFinished": 7200,
                 "activeDeadlineSeconds": deadline_seconds(attempts, wait_min), "template": pod},
    }
    ok, out = _k8s("POST", f"/apis/batch/v1/namespaces/{AGENT_NS}/jobs", job)
    if not ok:
        return {"state": "failed", "message": f"起動を要求できません: {out}"}
    return {"state": "starting", "elapsedSeconds": 0, "message": "Qwen4 の起動を要求しました (10〜40 分かかります)"}
