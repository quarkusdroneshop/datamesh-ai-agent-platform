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
import os
import re
from typing import Any

import httpx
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


# ─── 4. 入力トピックの形式 (Avro / JSON) と、デシリアライザの食い違い ─────────────────

_IN_PROP = re.compile(r"^(?:%prod\.)?mp\.messaging\.incoming\.([\w\-]+)\.(topic|value\.deserializer|apicurio\.registry\.url)\s*=\s*(.*?)\s*$")
_AVRO_HINT = re.compile(r"AvroKafkaDeserializer|GenericRecord|org\.apache\.avro|SpecificRecord")
_JSON_HINT = re.compile(r"ObjectMapper|JsonMapper|JsonbBuilder|Jsonb\b")
# レジストリの URL がデシリアライザに渡る書き方: チャンネルごと / kafka.* (全クライアント共通) / コネクタ共通。
# 接頭辞の無い「apicurio.registry.url=...」だけの行は、渡らない (Missing registry base url で起動に失敗する)
_REGISTRY_URL_SHARED = re.compile(
    r"^(?:%prod\.)?(?:kafka\.|mp\.messaging\.connector\.smallrye-kafka\.)apicurio\.registry\.url\s*=\s*\S", re.M)
_REGISTRY_URL_BARE = re.compile(r"^(?:%prod\.)?apicurio\.registry\.url\s*=", re.M)
_FAILURE_STRATEGIES = {"fail", "ignore", "dead-letter-queue"}
_INCOMING_ANY = re.compile(r"^(?:%\w+\.)?mp\.messaging\.incoming\.([\w\-]+)\.([\w.\-]+)\s*=\s*(.*?)\s*$", re.M)
_STD_AVRO_DESERIALIZER = "io.apicurio.registry.serde.avro.AvroKafkaDeserializer"
_FAILURE_PROP = re.compile(r"^(?:%\w+\.)?mp\.messaging\.incoming\.([\w\-]+)\.failure-strategy\s*=\s*(.*?)\s*$", re.M)
_OUT_CHANNEL_PROP = re.compile(r"^(?:%\w+\.)?mp\.messaging\.outgoing\.([\w\-]+)\.", re.M)
_CHANNEL_ANNOT = re.compile(r'@Channel\(\s*"([^"]+)"\s*\)')
_INCOMING_ANNOT = re.compile(r'@Incoming\(\s*"([^"]+)"\s*\)')
_SITE_PREFIX = re.compile(r"^shop-(asite|bsite|csite)\.(.+)$")
_SCHEMA_MAX_CHARS = 6000


def _prop_value(raw: str) -> str:
    """${NAME:既定値} は既定値を返す。${NAME} だけなら空 (値が決まらない)。"""
    m = re.fullmatch(r"\$\{[^:}]+(?::(.*))?\}", raw.strip())
    return (m.group(1) or "") if m else raw.strip()


def parse_incoming_channels(properties: str) -> dict[str, dict[str, str]]:
    """application.properties から、受信チャンネルごとの topic / deserializer / registry URL を取り出す。

    %dev / %test などのプロファイル行は無視する。%prod の行は、無印の行より優先する。
    """
    chans: dict[str, dict[str, str]] = {}
    prod: dict[tuple[str, str], str] = {}
    plain: dict[tuple[str, str], str] = {}
    for line in properties.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = _IN_PROP.match(line)
        if not m:
            continue
        (prod if line.startswith("%prod.") else plain)[(m.group(1), m.group(2))] = m.group(3)
    for key in {*plain, *prod}:
        ch, prop = key
        chans.setdefault(ch, {})[prop] = _prop_value(prod.get(key, plain.get(key, "")))
    return chans


def classify_deserializer(class_name: str, sources: dict[str, str]) -> str:
    """デシリアライザの形式を判定する: "avro" / "json" / "unknown"。"""
    if not class_name:
        return "unknown"
    if _AVRO_HINT.search(class_name) or "Avro" in class_name:
        return "avro"
    simple = class_name.rsplit(".", 1)[-1]
    for path, src in sources.items():
        if path.endswith(f"/{simple}.java"):
            if _AVRO_HINT.search(src):
                return "avro"
            if _JSON_HINT.search(src):
                return "json"
    if "StringDeserializer" in class_name or "Json" in class_name:
        return "json"
    return "unknown"


def analyze_input_formats(
    properties: str,
    sources: dict[str, str],
    registry_types: dict[str, str | None],
) -> list[dict[str, str]]:
    """入力トピックの形式 (レジストリの型) と、デシリアライザ・接続先の食い違いを検査する。

    過去事例: dataproduct-assembly-order-work (Avro) を、JSON 用の OrderTicketDeserializer で読み、
    起動のたびにデシリアライズ失敗で落ちて、再起動を繰り返した (reward)。
    registry_types: {トピック名: "AVRO" / "JSON" / ... / None (未登録・取得不可)}。
    """
    findings: list[dict[str, str]] = []
    for ch, cfg in sorted(parse_incoming_channels(properties).items()):
        topic = cfg.get("topic", "")
        if not topic:
            continue
        kind = classify_deserializer(cfg.get("value.deserializer", ""), sources)
        reg = (registry_types.get(topic) or "").upper()
        looks_avro = reg == "AVRO" or (not reg and "dataproduct-" in topic)
        target = f"{ch} ({topic})"
        if looks_avro and kind == "json":
            origin = "レジストリの型が AVRO" if reg == "AVRO" else "データプロダクトのトピック (Avro のはず。レジストリで未確認)"
            findings.append(_finding(
                "high", "input-avro-read-as-json", target,
                f"{origin} ですが、デシリアライザ {cfg.get('value.deserializer', '')} は JSON として読みます。起動のたびにデシリアライズに失敗します",
                "AvroKafkaDeserializer (Apicurio) で GenericRecord として読み、ドメインの値へ変換するデシリアライザに替える。スキーマは fetch_input_schemas で得る"))
        elif looks_avro and kind == "avro" and not cfg.get("apicurio.registry.url") and not _REGISTRY_URL_SHARED.search(properties):
            bare = bool(_REGISTRY_URL_BARE.search(properties))
            findings.append(_finding(
                "high", "input-avro-no-registry-url", target,
                ("全体用の「apicurio.registry.url=...」だけで、チャンネルごとの設定がありません。この書き方は、デシリアライザに渡らず、"
                 "「Missing registry base url」で起動に失敗します" if bare else
                 "Avro で読むのに、レジストリの URL (apicurio.registry.url) の設定がありません"),
                f"mp.messaging.incoming.{ch}.apicurio.registry.url=${{APICURIO_REGISTRY_URL:...}}/apis/registry/v2 を追加する (値は環境変数から。ハードコードしない)"))
        elif looks_avro and kind == "unknown":
            findings.append(_finding(
                "medium", "input-avro-deserializer-unknown", target,
                "トピックは Avro のはずですが、デシリアライザの形式を判定できません",
                "デシリアライザが AvroKafkaDeserializer (Apicurio) を使っているか確認する"))
        elif reg in {"JSON", "PROTOBUF"} and kind == "avro":
            findings.append(_finding(
                "high", "input-json-read-as-avro", target,
                f"レジストリの型が {reg} ですが、デシリアライザ {cfg.get('value.deserializer', '')} は Avro として読みます",
                "トピックの形式に合うデシリアライザに替える"))
    return findings


def analyze_channel_wiring(properties: str, sources: dict[str, str]) -> list[dict[str, str]]:
    """application.properties とコードの、チャンネルの配線の食い違いを検査する (起動の失敗・出力の迷子を防ぐ)。

    過去事例 (reward):
    - failure-strategy に無効な値 (dead-letter-channel) を書き、起動に失敗した
    - @Channel("rewards-out") と書き、設定のある rewards と合わず、別のトピック rewards-out に書かれた
    - 同じチャンネルを 2 つの @Incoming が読み、TooManyDownstreamCandidates で起動に失敗した
    """
    findings: list[dict[str, str]] = []
    for ch, val in _FAILURE_PROP.findall(properties):
        if val not in _FAILURE_STRATEGIES:
            findings.append(_finding(
                "high", "input-invalid-failure-strategy", ch,
                f"failure-strategy={val} は無効です (使えるのは fail / ignore / dead-letter-queue)。起動に失敗します",
                "ignore (ログに出して読み飛ばす) か、dead-letter-queue (dead-letter-queue.topic も設定) にする"))
    # dead-letter-queue: DLQ に書くシリアライザを、明示しないと、デシリアライザの名前から決まる (独自の名前だと、存在しないクラスになり、起動に失敗する)
    cfg_by_ch: dict[str, dict[str, str]] = {}
    for ch, key, val in _INCOMING_ANY.findall(properties):
        cfg_by_ch.setdefault(ch, {})[key] = val
    for ch, cfg in sorted(cfg_by_ch.items()):
        if cfg.get("failure-strategy") == "dead-letter-queue" and not cfg.get("dead-letter-queue.value.serializer"):
            findings.append(_finding(
                "high", "input-dlq-serializer-unset", ch,
                "failure-strategy=dead-letter-queue ですが、dead-letter-queue.value.serializer がありません。"
                "シリアライザの名前は、デシリアライザの名前から決まるので、独自のデシリアライザだと、存在しないクラス (例: AvroOrderSerializer) になり、"
                "ClassNotFoundException で起動に失敗します (reward で発生)",
                "failure-strategy=ignore に戻す (スケルトンの既定)。DLQ が要るときは、dead-letter-queue.value.serializer に、実在するクラスを指定する"))
        des = cfg.get("value.deserializer", "")
        topic = cfg.get("topic", "")
        if "dataproduct-" in topic and des and des != _STD_AVRO_DESERIALIZER:
            findings.append(_finding(
                "medium", "input-avro-custom-deserializer", f"{ch} ({topic})",
                f"データプロダクト (Avro) の入力を、独自のデシリアライザ {des} で読んでいます。スキーマに足された項目 (会員ID・合計金額など) を、取りこぼしたり、JSON 用のクラスに無理に当てはめたりしがちです",
                f"スケルトンの {_STD_AVRO_DESERIALIZER} (GenericRecord) のまま使い、record.get(\"<項目>\") で読む"))
    out_channels = set(_OUT_CHANNEL_PROP.findall(properties))
    incoming: dict[str, list[str]] = {}
    for path, src in sorted(sources.items()):
        for ch in _CHANNEL_ANNOT.findall(src):
            if ch not in out_channels:
                findings.append(_finding(
                    "high", "output-channel-not-configured", f"{ch} ({path.rsplit('/', 1)[-1]})",
                    f'@Channel("{ch}") に対応する mp.messaging.outgoing.{ch}.* の設定がありません。'
                    f"設定の無いチャンネルは、{ch} という名前の別のトピックに書かれ、受け取る側に届きません"
                    f"(設定にあるのは: {', '.join(sorted(out_channels)) or 'なし'})",
                    "@Channel の名前を、application.properties の outgoing のチャンネル名に合わせる"))
        for ch in _INCOMING_ANNOT.findall(src):
            incoming.setdefault(ch, []).append(path.rsplit("/", 1)[-1])
    for ch, files in sorted(incoming.items()):
        if len(files) > 1:
            findings.append(_finding(
                "high", "input-multiple-subscribers", ch,
                f'チャンネル {ch} を、{len(files)} か所の @Incoming ({", ".join(files)}) が読みます。1 チャンネルの購読者は 1 つです。'
                "起動に失敗します (TooManyDownstreamCandidates)",
                "受信メソッドを 1 つにまとめる (スケルトンの KafkaService の受信メソッドに実装する)"))
    return findings


def _registry_base(site: str) -> str:
    env = f"{site.upper()}_APICURIO_REGISTRY_URL" if site else "APICURIO_REGISTRY_URL"
    return os.getenv(env, "").strip().rstrip("/")


def _artifact_candidates(topic: str) -> list[str]:
    bare = topic[len("dataproduct-"):] if topic.startswith("dataproduct-") else topic
    out = [f"{topic}-value", f"{bare}-value", topic, bare]
    return list(dict.fromkeys(out))


def _lookup_schema_detail(topic: str) -> tuple[dict[str, Any] | None, str]:
    """トピックのスキーマをレジストリから探す (読み取り専用)。(結果, 取得できなかった理由) を返す。"""
    m = _SITE_PREFIX.match(topic)
    site, name = (m.group(1), m.group(2)) if m else ("", topic)
    env = f"{site.upper()}_APICURIO_REGISTRY_URL" if site else "APICURIO_REGISTRY_URL"
    base = _registry_base(site)
    if not base:
        return None, f"環境変数 {env} が未設定のため、レジストリに接続できません"
    errors: list[str] = []
    for art in _artifact_candidates(name):
        if not re.fullmatch(r"[A-Za-z0-9._\-]{1,128}", art):
            continue
        try:
            meta = httpx.get(f"{base}/apis/registry/v2/groups/default/artifacts/{art}/meta", timeout=10, follow_redirects=False)
            if meta.status_code != 200:
                continue
            kind = str(meta.json().get("type", "")).upper()
            body = httpx.get(f"{base}/apis/registry/v2/groups/default/artifacts/{art}", timeout=10, follow_redirects=False)
            text = body.text if body.status_code == 200 else ""
            return {"artifact_id": art, "type": kind, "schema": text[:_SCHEMA_MAX_CHARS], "truncated": len(text) > _SCHEMA_MAX_CHARS,
                    "_full": text}, ""
        except Exception as e:  # noqa: BLE001
            errors.append(f"{type(e).__name__}")
            log.warning("lookup_schema.failed", topic=topic, artifact=art, error=str(e))
    if errors:
        return None, f"レジストリ ({env}) に接続できません ({errors[0]})。ネットワークの許可と URL を確認してください"
    return None, f"レジストリ ({env}) に、このトピックのスキーマが登録されていません"


def _lookup_schema(topic: str) -> dict[str, Any] | None:
    return _lookup_schema_detail(topic)[0]


def avro_field_names(schema_text: str) -> set[str]:
    """Avro スキーマ (JSON 文字列) に出てくる、すべてのフィールド名 (入れ子を含む)。"""
    names: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, list):
            for x in node:
                walk(x)
        elif isinstance(node, dict):
            for f in node.get("fields", []) or []:
                if isinstance(f, dict) and "name" in f:
                    names.add(f["name"])
                    walk(f.get("type"))
            for k in ("type", "items", "values"):
                if isinstance(node.get(k), (dict, list)):
                    walk(node[k])

    try:
        walk(json.loads(schema_text))
    except ValueError:
        return set()
    return names


_FIELD_LITERAL = (re.compile(r'\.get\(\s*"([A-Za-z_]\w*)"\s*\)'),
                  re.compile(r'\w*[Ff]ield\(\s*\w+\s*,\s*"([A-Za-z_]\w*)"\s*\)'))


def analyze_avro_field_usage(sources: dict[str, str], fields: set[str], topic: str) -> list[dict[str, str]]:
    """Avro を読むコードが、スキーマに無いフィールド名を、文字列で参照していないかを検査する。

    過去事例: reward が、スキーマに無い order_id / member_id / line_items を読み、全件、失敗した (実際は orderId)。
    GenericRecord / org.apache.avro を使うソースだけが対象。
    """
    findings: list[dict[str, str]] = []
    if not fields:
        return findings
    for path, src in sorted(sources.items()):
        if "GenericRecord" not in src and "org.apache.avro" not in src:
            continue
        used = {m for rx in _FIELD_LITERAL for m in rx.findall(src)}
        for name in sorted(used - fields):
            findings.append(_finding(
                "high", "avro-field-not-in-schema", f"{path.rsplit('/', 1)[-1]} ({topic})",
                f'フィールド "{name}" は、スキーマに存在しません。実行時に AvroRuntimeException か null になり、全件、失敗します',
                f"スキーマのフィールド名 ({', '.join(sorted(fields))}) だけを使う。必要な値 (会員 ID・金額など) が、スキーマに無いなら、実装せず、質問として返す"))
    return findings


@tool
def fetch_input_schemas(properties_path: str) -> dict[str, Any]:
    """application.properties の受信トピックごとに、レジストリのスキーマと型 (AVRO / JSON) を取得する (読み取り専用)。

    入力が Avro のとき、デシリアライザとドメインの値への変換は、ここで得たスキーマに合わせて実装する。

    Args:
        properties_path: 対象リポジトリの src/main/resources/application.properties のパス
    """
    try:
        ok, pp = _resolve_safe(properties_path)
        if not ok or not pp.is_file():
            return {"success": False, "error": "許可されていないパス、またはファイルが見つかりません"}
        chans = parse_incoming_channels(pp.read_text(encoding="utf-8"))
        out = {}
        for ch, cfg in sorted(chans.items()):
            topic = cfg.get("topic", "")
            if not topic:
                continue
            found, reason = _lookup_schema_detail(topic)
            expects_avro = "dataproduct-" in topic or "Avro" in cfg.get("value.deserializer", "")
            if found:
                found = {k: v for k, v in found.items() if k != "_full"}
                out[topic] = {"channel": ch, "deserializer": cfg.get("value.deserializer", ""), "schema_found": True,
                              "fields": sorted(avro_field_names(found["schema"])) if found["type"] == "AVRO" else [], "registry": found}
            elif not expects_avro:
                # JSON のトピックには、レジストリのスキーマが無い。ドメインのクラス (OrderBatch など) とテストで、形を確かめる
                out[topic] = {"channel": ch, "deserializer": cfg.get("value.deserializer", ""), "schema_found": None,
                              "format": "json", "note": "JSON のトピックです。レジストリにスキーマは無い。ドメインのクラスと既存のテストで、フィールドを確かめる",
                              "registry": None}
            else:
                out[topic] = {"channel": ch, "deserializer": cfg.get("value.deserializer", ""), "schema_found": False,
                              "reason": reason, "registry": None,
                              "instruction": "スキーマを取得できていません。フィールド名を推測して実装してはいけません。取得できない理由を、質問として返して止まる"}
        missing = [t for t, v in out.items() if v["schema_found"] is False]
        if missing:
            return {"success": False, "error": "スキーマを取得できないトピックがあります: " + ", ".join(missing)
                    + "。推測で実装せず、この内容を質問として返して止まる", "topics": out}
        return {"success": True, "topics": out}
    except Exception as e:  # noqa: BLE001
        log.error("fetch_input_schemas.failed", path=properties_path, error=str(e))
        return {"success": False, "error": str(e)}


@tool
def check_input_topic_format(properties_path: str, src_dir: str = "src/main/java") -> dict[str, Any]:
    """受信トピックの形式 (レジストリの型) と、デシリアライザ・接続先の設定が合っているかを検査する (読み取り専用)。

    Avro のトピックを JSON として読む設定は、起動のたびに失敗して再起動を繰り返す。実装の前後に呼ぶ。

    Args:
        properties_path: 対象リポジトリの src/main/resources/application.properties のパス
        src_dir: デシリアライザのソースがあるディレクトリ (既定: src/main/java)
    """
    try:
        ok1, pp = _resolve_safe(properties_path)
        if not ok1 or not pp.is_file():
            return {"success": False, "error": "許可されていないパス、またはファイルが見つかりません"}
        text = pp.read_text(encoding="utf-8")
        sources: dict[str, str] = {}
        ok2, sd = _resolve_safe(src_dir)
        if ok2 and sd.is_dir():
            for f in sd.rglob("*.java"):
                if f.stat().st_size <= _MAX_FILE_SIZE_BYTES:
                    sources[str(f)] = f.read_text(encoding="utf-8", errors="ignore")
        chans = parse_incoming_channels(text)
        registry_types: dict[str, str | None] = {}
        fields_by_topic: dict[str, set[str]] = {}
        reasons: dict[str, str] = {}
        for cfg in chans.values():
            t = cfg.get("topic", "")
            if t and t not in registry_types:
                found, reason = _lookup_schema_detail(t)
                registry_types[t] = found["type"] if found else None
                if found and found["type"] == "AVRO":
                    fields_by_topic[t] = avro_field_names(found["_full"])
                if not found:
                    reasons[t] = reason
        findings = analyze_input_formats(text, sources, registry_types)
        findings.extend(analyze_channel_wiring(text, sources))
        for t, why in reasons.items():
            if "dataproduct-" in t:
                findings.append(_finding("high", "input-schema-unavailable", t, f"スキーマを取得できません: {why}",
                                         "推測で実装せず、取得できない理由を質問として返して止まる"))
        if fields_by_topic:
            # Avro の入力が複数あるとき、どの入力のレコードを読むコードか区別できないので、全入力のフィールドの和集合で検査する
            all_fields = set().union(*fields_by_topic.values())
            findings.extend(analyze_avro_field_usage(sources, all_fields, ", ".join(sorted(fields_by_topic))))
        findings = _sorted(findings)
        return {"success": True, "verdict": _verdict(findings), "registry_types": registry_types, "findings": findings}
    except Exception as e:  # noqa: BLE001
        log.error("check_input_topic_format.failed", path=properties_path, error=str(e))
        return {"success": False, "error": str(e)}
