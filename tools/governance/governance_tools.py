"""Governance Tool — 規約・ポリシーの検査ツール群 (すべて読み取り専用)。

設計原則:
- 検査だけを行い、クラスターやファイルを変更しない
- 判定ロジックは純粋関数 (analyze_* / validate_*) に分け、単体テストできるようにする
- @tool は、外部取得 (oc / ファイル) と純粋関数の橋渡しだけを担う
- Tool はエラーを dict で返し、例外を LLM に渡さない (CLAUDE.md 4. ツール実装ルール)

検査結果の形式:
  {"success": True, "verdict": "PASS"|"FAIL"|"UNKNOWN", "findings": [{"severity", "rule", "target", "detail", "fix"}]}
"""
from __future__ import annotations

import json
import re
from typing import Any

import structlog
import yaml
from langchain_core.tools import tool

from tools.filesystem.filesystem_tools import _MAX_FILE_SIZE_BYTES, _resolve_safe
from tools.openshift.openshift_tools import _NAMESPACE, _run

log = structlog.get_logger(__name__)

SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2}


def _finding(severity: str, rule: str, target: str, detail: str, fix: str) -> dict[str, str]:
    return {"severity": severity, "rule": rule, "target": target, "detail": detail, "fix": fix}


def _verdict(findings: list[dict[str, str]]) -> str:
    return "FAIL" if findings else "PASS"


def _sorted(findings: list[dict[str, str]]) -> list[dict[str, str]]:
    return sorted(findings, key=lambda f: SEVERITY_ORDER.get(f["severity"], 9))


# ─── 1. 必須設定の漏れ ────────────────────────────────────────────────────────

def analyze_env_refs(
    deployment: dict[str, Any],
    configmaps: dict[str, dict[str, str]],
    secret_keys: dict[str, set[str]],
) -> list[dict[str, str]]:
    """Deployment の環境変数参照 (configMapKeyRef / secretKeyRef) が実在し、空でないかを検査する。

    過去事例: ConfigMap にキー (APICURIO_REGISTRY_URL) が無く、環境変数が空文字列になり、
    liveness が失敗して再起動ループになった。
    configmaps: {ConfigMap 名: {キー: 値}} / secret_keys: {Secret 名: {キー名の集合}} (値は渡さない)。
    """
    findings: list[dict[str, str]] = []
    name = deployment.get("metadata", {}).get("name", "?")
    containers = deployment.get("spec", {}).get("template", {}).get("spec", {}).get("containers", []) or []
    for c in containers:
        cname = c.get("name", "?")
        for env in c.get("env", []) or []:
            ref = (env.get("valueFrom") or {})
            target = f"{name}/{cname}:{env.get('name')}"
            cm = ref.get("configMapKeyRef")
            sc = ref.get("secretKeyRef")
            if cm:
                cm_name, key, optional = cm.get("name"), cm.get("key"), bool(cm.get("optional"))
                data = configmaps.get(cm_name)
                if data is None:
                    if not optional:
                        findings.append(_finding("high", "config-ref-missing", target,
                                                 f"ConfigMap {cm_name} が存在しません", f"ConfigMap {cm_name} を作成する"))
                elif key not in data:
                    if not optional:
                        findings.append(_finding("high", "config-key-missing", target,
                                                 f"ConfigMap {cm_name} にキー {key} がありません (空文字列になる)",
                                                 f"ConfigMap {cm_name} に {key} を追加する"))
                elif str(data[key]).strip() == "":
                    findings.append(_finding("medium", "config-value-empty", target,
                                             f"ConfigMap {cm_name} の {key} が空です", f"{key} に値を設定する"))
            if sc:
                sc_name, key, optional = sc.get("name"), sc.get("key"), bool(sc.get("optional"))
                keys = secret_keys.get(sc_name)
                if keys is None:
                    if not optional:
                        findings.append(_finding("high", "secret-ref-missing", target,
                                                 f"Secret {sc_name} が存在しません", f"Secret {sc_name} を作成する"))
                elif key not in keys and not optional:
                    findings.append(_finding("high", "secret-key-missing", target,
                                             f"Secret {sc_name} にキー {key} がありません", f"Secret {sc_name} に {key} を追加する"))
        for ef in c.get("envFrom", []) or []:
            cm_ref = ef.get("configMapRef")
            if cm_ref and cm_ref.get("name") not in configmaps and not cm_ref.get("optional"):
                findings.append(_finding("high", "config-ref-missing", f"{name}/{cname}:envFrom",
                                         f"ConfigMap {cm_ref.get('name')} が存在しません", f"ConfigMap {cm_ref.get('name')} を作成する"))
    return findings


@tool
def check_required_config(deployment_name: str, namespace: str = "") -> dict[str, Any]:
    """Deployment が参照する ConfigMap / Secret のキーが全て存在し、空でないかを検査する (読み取り専用)。

    Args:
        deployment_name: 検査する Deployment 名
        namespace: 対象 Namespace (空なら既定)
    """
    ns = namespace or _NAMESPACE
    try:
        ok, out = _run(["get", "deployment", deployment_name, "-n", ns, "-o", "json"])
        if not ok:
            return {"success": False, "error": out}
        deployment = json.loads(out)

        configmaps: dict[str, dict[str, str]] = {}
        secret_keys: dict[str, set[str]] = {}
        containers = deployment.get("spec", {}).get("template", {}).get("spec", {}).get("containers", []) or []
        cm_names, sc_names = set(), set()
        for c in containers:
            for env in c.get("env", []) or []:
                ref = env.get("valueFrom") or {}
                if ref.get("configMapKeyRef"):
                    cm_names.add(ref["configMapKeyRef"]["name"])
                if ref.get("secretKeyRef"):
                    sc_names.add(ref["secretKeyRef"]["name"])
            for ef in c.get("envFrom", []) or []:
                if ef.get("configMapRef"):
                    cm_names.add(ef["configMapRef"]["name"])
        for n in sorted(cm_names):
            ok, out = _run(["get", "configmap", n, "-n", ns, "-o", "json"])
            if ok:
                configmaps[n] = json.loads(out).get("data", {}) or {}
        for n in sorted(sc_names):
            # Secret の値は取得しない。キー名だけを jsonpath で取り出す
            ok, out = _run(["get", "secret", n, "-n", ns, "-o", "go-template={{range $k, $v := .data}}{{$k}} {{end}}"])
            if ok:
                secret_keys[n] = set(out.split())

        findings = _sorted(analyze_env_refs(deployment, configmaps, secret_keys))
        return {"success": True, "deployment": deployment_name, "namespace": ns,
                "verdict": _verdict(findings), "findings": findings}
    except Exception as e:  # noqa: BLE001
        log.error("check_required_config.failed", deployment=deployment_name, error=str(e))
        return {"success": False, "error": str(e)}


# ─── 2. RHDH catalog-info.yaml / Topology 整合 ───────────────────────────────

_REQUIRED_SPEC = ("owner", "lifecycle", "system")


def validate_catalog_info(catalog: dict[str, Any], deployment_labels: dict[str, str] | None = None) -> list[dict[str, str]]:
    """catalog-info.yaml の必須項目と、Topology / Tekton 用アノテーションを検査する。

    deployment_labels を渡すと、kubernetes-label-selector が Deployment のラベルと一致するかも検査する。
    """
    findings: list[dict[str, str]] = []
    meta = catalog.get("metadata", {}) or {}
    spec = catalog.get("spec", {}) or {}
    ann = meta.get("annotations", {}) or {}
    name = meta.get("name", "?")

    for key in _REQUIRED_SPEC:
        if not spec.get(key):
            findings.append(_finding("high", "catalog-spec-missing", name, f"spec.{key} がありません", f"spec.{key} を設定する"))

    selector = ann.get("backstage.io/kubernetes-label-selector")
    if not selector:
        findings.append(_finding("high", "topology-selector-missing", name,
                                 "backstage.io/kubernetes-label-selector がありません", "app.kubernetes.io/instance=<名前> を設定する"))
    if not ann.get("backstage.io/kubernetes-id"):
        findings.append(_finding("medium", "topology-id-missing", name,
                                 "backstage.io/kubernetes-id がありません", "backstage.io/kubernetes-id を設定する"))

    # CI タブには tekton.dev/cicd: "true" が必須 (rhdh.redhat.com/tekton-enabled だけでは不十分)
    if str(ann.get("tekton.dev/cicd", "")).lower() != "true":
        findings.append(_finding("high", "tekton-cicd-annotation", name,
                                 'tekton.dev/cicd: "true" がありません (CI タブが表示されない)', 'tekton.dev/cicd: "true" を追加する'))

    if selector and deployment_labels is not None:
        for pair in selector.split(","):
            if "=" not in pair:
                continue
            k, v = (s.strip() for s in pair.split("=", 1))
            if deployment_labels.get(k) != v:
                findings.append(_finding("high", "topology-label-mismatch", name,
                                         f"Deployment のラベル {k} が {deployment_labels.get(k)!r} で、セレクタの {v!r} と一致しません",
                                         f"Deployment の metadata.labels に {k}={v} を付ける"))
    return findings


@tool
def check_catalog_info(file_path: str, deployment_name: str = "", namespace: str = "") -> dict[str, Any]:
    """catalog-info.yaml を検査する。deployment_name を指定すると、Deployment のラベルとの一致も検査する (読み取り専用)。

    Args:
        file_path: catalog-info.yaml のパス (許可ディレクトリ内)
        deployment_name: 任意。指定するとクラスター上の Deployment のラベルと照合する
        namespace: 対象 Namespace (空なら既定)
    """
    try:
        allowed, p = _resolve_safe(file_path)
        if not allowed:
            return {"success": False, "error": f"許可されていないパスです: {file_path}"}
        if not p.is_file() or p.stat().st_size > _MAX_FILE_SIZE_BYTES:
            return {"success": False, "error": f"読み取れないファイルです: {file_path}"}
        catalog = yaml.safe_load(p.read_text(encoding="utf-8")) or {}

        labels = None
        if deployment_name:
            ns = namespace or _NAMESPACE
            ok, out = _run(["get", "deployment", deployment_name, "-n", ns, "-o", "json"])
            if not ok:
                return {"success": False, "error": out}
            labels = json.loads(out).get("metadata", {}).get("labels", {}) or {}

        findings = _sorted(validate_catalog_info(catalog, labels))
        return {"success": True, "file": file_path, "verdict": _verdict(findings), "findings": findings}
    except Exception as e:  # noqa: BLE001
        log.error("check_catalog_info.failed", file=file_path, error=str(e))
        return {"success": False, "error": str(e)}


# ─── 3. 仕様 (前提条件・事後条件) とテストの対応 ──────────────────────────────

_SPEC_ID = re.compile(r"\b(?:POST|PRE|FR)-\d+\b")
_REQUIRED_SPEC_SECTIONS = ("functional_requirements", "preconditions", "postconditions", "acceptance_examples")


def analyze_spec_coverage(spec: dict[str, Any], test_sources: dict[str, str]) -> list[dict[str, str]]:
    """仕様の必須欄の記入と、各 POST-* / PRE-* がテストコード中で参照されているかを検査する。

    テストは、メソッド名・DisplayName・コメントなどに仕様 ID (例: POST-2) を含める運用とする。
    """
    findings: list[dict[str, str]] = []
    feature = spec.get("feature", "?")
    for section in _REQUIRED_SPEC_SECTIONS:
        if not spec.get(section):
            findings.append(_finding("high", "spec-section-empty", feature, f"{section} が空です", f"{section} を記入する"))
    for q in spec.get("open_questions") or []:
        findings.append(_finding("medium", "spec-open-question", feature, f"未決事項: {q}", "実装前に決定する"))

    referenced = set()
    for src in test_sources.values():
        referenced.update(_SPEC_ID.findall(src))
    for section, prefix in (("postconditions", "POST"), ("preconditions", "PRE")):
        for item in spec.get(section) or []:
            sid = item.get("id", "")
            if sid.startswith(prefix) and sid not in referenced:
                findings.append(_finding("high", "spec-untested", feature,
                                         f"{sid} に対応するテストが見つかりません", f"{sid} を検証するテストを追加し、名前かコメントに {sid} を含める"))
    return findings


@tool
def check_spec_coverage(spec_path: str, test_dir: str) -> dict[str, Any]:
    """機能仕様 YAML の必須欄と、POST-*/PRE-* に対応するテストの有無を検査する (読み取り専用)。

    Args:
        spec_path: 機能仕様 YAML のパス (specs/<機能名>.yaml)
        test_dir: テストコードのディレクトリ (src/test など)
    """
    try:
        ok1, sp = _resolve_safe(spec_path)
        ok2, td = _resolve_safe(test_dir)
        if not (ok1 and ok2):
            return {"success": False, "error": "許可されていないパスです"}
        if not sp.is_file() or not td.is_dir():
            return {"success": False, "error": "仕様ファイルまたはテストディレクトリが見つかりません"}
        spec = yaml.safe_load(sp.read_text(encoding="utf-8")) or {}
        sources: dict[str, str] = {}
        for f in td.rglob("*"):
            if f.is_file() and f.suffix in {".java", ".kt", ".py", ".ts"} and f.stat().st_size <= _MAX_FILE_SIZE_BYTES:
                sources[str(f)] = f.read_text(encoding="utf-8", errors="ignore")
        findings = _sorted(analyze_spec_coverage(spec, sources))
        return {"success": True, "spec": spec_path, "tests_scanned": len(sources),
                "verdict": _verdict(findings), "findings": findings}
    except Exception as e:  # noqa: BLE001
        log.error("check_spec_coverage.failed", spec=spec_path, error=str(e))
        return {"success": False, "error": str(e)}
