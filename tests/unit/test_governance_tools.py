"""Governance Tool の判定ロジック (純粋関数) の単体テスト。"""
import importlib

G = importlib.import_module("tools.governance.governance_tools")


def _deployment(env):
    return {"metadata": {"name": "counter"},
            "spec": {"template": {"spec": {"containers": [{"name": "app", "env": env}]}}}}


def _cm_env(name, cm, key, optional=False):
    ref = {"name": cm, "key": key}
    if optional:
        ref["optional"] = True
    return {"name": name, "valueFrom": {"configMapKeyRef": ref}}


# ─── 必須設定の漏れ ──────────────────────────────────────────────────────────

def test_missing_configmap_key_is_high():
    # 過去事例: droneshop-config に APICURIO_REGISTRY_URL が無い
    d = _deployment([_cm_env("APICURIO_REGISTRY_URL", "droneshop-config", "APICURIO_REGISTRY_URL")])
    f = G.analyze_env_refs(d, {"droneshop-config": {"KAFKA_BOOTSTRAP_URLS": "x"}}, {})
    assert [x["rule"] for x in f] == ["config-key-missing"]
    assert f[0]["severity"] == "high"


def test_empty_value_is_medium():
    d = _deployment([_cm_env("A", "cfg", "A")])
    f = G.analyze_env_refs(d, {"cfg": {"A": "  "}}, {})
    assert f[0]["rule"] == "config-value-empty" and f[0]["severity"] == "medium"


def test_missing_configmap_and_secret():
    d = _deployment([
        _cm_env("A", "nocfg", "A"),
        {"name": "S", "valueFrom": {"secretKeyRef": {"name": "nosecret", "key": "k"}}},
    ])
    rules = {x["rule"] for x in G.analyze_env_refs(d, {}, {})}
    assert rules == {"config-ref-missing", "secret-ref-missing"}


def test_secret_key_missing():
    d = _deployment([{"name": "S", "valueFrom": {"secretKeyRef": {"name": "sec", "key": "pw"}}}])
    f = G.analyze_env_refs(d, {}, {"sec": {"other"}})
    assert f[0]["rule"] == "secret-key-missing"


def test_optional_refs_are_ignored():
    d = _deployment([_cm_env("A", "cfg", "A", optional=True)])
    assert G.analyze_env_refs(d, {"cfg": {}}, {}) == []


def test_all_ok_passes():
    d = _deployment([_cm_env("A", "cfg", "A")])
    assert G.analyze_env_refs(d, {"cfg": {"A": "v"}}, {}) == []
    assert G._verdict([]) == "PASS"


# ─── catalog-info.yaml ───────────────────────────────────────────────────────

def _catalog(**over):
    c = {
        "metadata": {"name": "quarkusdroneshop-web", "annotations": {
            "backstage.io/kubernetes-id": "quarkusdroneshop-web",
            "backstage.io/kubernetes-label-selector": "app.kubernetes.io/instance=quarkusdroneshop-web",
            "tekton.dev/cicd": "true",
        }},
        "spec": {"owner": "user:default/x", "lifecycle": "production", "system": "a-cluster"},
    }
    for k, v in over.items():
        c[k] = v
    return c


def test_valid_catalog_passes():
    assert G.validate_catalog_info(_catalog()) == []


def test_tekton_enabled_alone_is_not_enough():
    c = _catalog()
    c["metadata"]["annotations"].pop("tekton.dev/cicd")
    c["metadata"]["annotations"]["rhdh.redhat.com/tekton-enabled"] = "true"
    rules = [x["rule"] for x in G.validate_catalog_info(c)]
    assert "tekton-cicd-annotation" in rules


def test_missing_spec_fields():
    c = _catalog(spec={"owner": "x"})
    rules = [x["rule"] for x in G.validate_catalog_info(c)]
    assert rules.count("catalog-spec-missing") == 2  # lifecycle, system


def test_label_mismatch_with_deployment():
    f = G.validate_catalog_info(_catalog(), {"app.kubernetes.io/instance": "web"})
    assert [x["rule"] for x in f] == ["topology-label-mismatch"]


def test_label_match_with_deployment():
    assert G.validate_catalog_info(_catalog(), {"app.kubernetes.io/instance": "quarkusdroneshop-web"}) == []


# ─── 仕様とテストの対応 ──────────────────────────────────────────────────────

def _spec(**over):
    s = {
        "feature": "reward-point-grant",
        "functional_requirements": [{"id": "FR-1", "text": "t"}],
        "preconditions": [{"id": "PRE-1", "text": "t"}],
        "postconditions": [{"id": "POST-1", "text": "t"}, {"id": "POST-2", "text": "t"}],
        "acceptance_examples": [{"given": "g", "when": "w", "then": "t"}],
        "open_questions": [],
    }
    s.update(over)
    return s


def test_untested_postcondition_is_reported():
    f = G.analyze_spec_coverage(_spec(), {"T.java": "// POST-1 PRE-1"})
    assert [(x["rule"], "POST-2" in x["detail"]) for x in f] == [("spec-untested", True)]


def test_full_coverage_passes():
    assert G.analyze_spec_coverage(_spec(), {"T.java": "POST-1 POST-2 PRE-1"}) == []


def test_empty_required_section_and_open_questions():
    f = G.analyze_spec_coverage(_spec(postconditions=[], open_questions=["取消は?"]), {"T.java": "PRE-1"})
    rules = {x["rule"] for x in f}
    assert rules == {"spec-section-empty", "spec-open-question"}


def test_id_prefix_is_not_confused():
    # POST-1 は POST-10 の中には含まれない扱い (\b で区切る)
    f = G.analyze_spec_coverage(_spec(postconditions=[{"id": "POST-1"}]), {"T.java": "POST-10 PRE-1"})
    assert [x["rule"] for x in f] == ["spec-untested"]
    assert "POST-1" in f[0]["detail"]


def test_sorted_by_severity():
    fs = [G._finding("low", "a", "t", "d", "f"), G._finding("high", "b", "t", "d", "f")]
    assert [x["severity"] for x in G._sorted(fs)] == ["high", "low"]


# ─── 入力トピックの形式 (Avro / JSON) ─────────────────────────────────────────

_JSON_SRC = {"/w/src/main/java/io/x/infrastructure/OrderTicketDeserializer.java":
             "import tools.jackson.databind.json.JsonMapper;\npublic class OrderTicketDeserializer {}"}
_AVRO_SRC = {"/w/src/main/java/io/x/infrastructure/WorkDeserializer.java":
             "import io.apicurio.registry.serde.avro.AvroKafkaDeserializer;\nimport org.apache.avro.generic.GenericRecord;\npublic class WorkDeserializer {}"}


def _props(topic, deser, registry=None, extra=""):
    lines = [f"mp.messaging.incoming.orders-in.topic={topic}",
             f"mp.messaging.incoming.orders-in.value.deserializer={deser}"]
    if registry:
        lines.append(f"mp.messaging.incoming.orders-in.apicurio.registry.url={registry}")
    return "\n".join(lines) + "\n" + extra


def test_parse_incoming_prefers_prod_and_skips_dev():
    text = ("%dev.mp.messaging.incoming.a.topic=dev-topic\n"
            "%prod.mp.messaging.incoming.a.topic=${T:prod-topic}\n"
            "mp.messaging.incoming.a.value.deserializer=io.x.D\n")
    assert G.parse_incoming_channels(text) == {"a": {"topic": "prod-topic", "value.deserializer": "io.x.D"}}


def test_avro_topic_read_as_json_is_high():
    # 過去事例: dataproduct-assembly-order-work (Avro) を OrderTicketDeserializer (JSON) で読んで再起動ループ
    f = G.analyze_input_formats(_props("dataproduct-assembly-order-work", "io.x.infrastructure.OrderTicketDeserializer"),
                                _JSON_SRC, {"dataproduct-assembly-order-work": "AVRO"})
    assert [x["rule"] for x in f] == ["input-avro-read-as-json"] and f[0]["severity"] == "high"


def test_dataproduct_topic_unregistered_is_treated_as_avro():
    f = G.analyze_input_formats(_props("dataproduct-x", "io.x.infrastructure.OrderTicketDeserializer"),
                                _JSON_SRC, {"dataproduct-x": None})
    assert [x["rule"] for x in f] == ["input-avro-read-as-json"]
    assert "未確認" in f[0]["detail"]


def test_avro_deserializer_with_registry_url_passes():
    f = G.analyze_input_formats(_props("dataproduct-x", "io.x.infrastructure.WorkDeserializer", "${R}/apis/registry/v2"),
                                _AVRO_SRC, {"dataproduct-x": "AVRO"})
    assert f == []


def test_avro_without_registry_url_is_high():
    f = G.analyze_input_formats(_props("dataproduct-x", "io.x.infrastructure.WorkDeserializer"),
                                _AVRO_SRC, {"dataproduct-x": "AVRO"})
    assert [x["rule"] for x in f] == ["input-avro-no-registry-url"]


def test_kafka_prefixed_registry_url_is_accepted():
    f = G.analyze_input_formats(_props("dataproduct-x", "io.x.infrastructure.WorkDeserializer",
                                       extra="kafka.apicurio.registry.url=http://r\n"),
                                _AVRO_SRC, {"dataproduct-x": "AVRO"})
    assert f == []


def test_bare_global_registry_url_is_not_accepted():
    """接頭辞の無い「apicurio.registry.url=...」は、デシリアライザに渡らない (reward で起動に失敗した)。"""
    f = G.analyze_input_formats(_props("dataproduct-x", "io.x.infrastructure.WorkDeserializer",
                                       extra="apicurio.registry.url=${APICURIO_REGISTRY_URL:http://localhost:8080/apis/registry/v2}\n"),
                                _AVRO_SRC, {"dataproduct-x": "AVRO"})
    assert [x["rule"] for x in f] == ["input-avro-no-registry-url"]
    assert "Missing registry base url" in f[0]["detail"]


# ─── チャンネルの配線 (failure-strategy / @Channel / @Incoming) ───────────────────────
_PROPS_WIRING = (
    "mp.messaging.incoming.orders-in.topic=t\n"
    "mp.messaging.outgoing.rewards.connector=smallrye-kafka\n"
    "mp.messaging.outgoing.rewards.topic=rewards\n")


def test_invalid_failure_strategy_is_high():
    f = G.analyze_channel_wiring(_PROPS_WIRING + "mp.messaging.incoming.orders-in.failure-strategy=dead-letter-channel\n", {})
    assert [x["rule"] for x in f] == ["input-invalid-failure-strategy"]


def test_valid_failure_strategies_pass():
    for v in ("fail", "ignore"):
        assert G.analyze_channel_wiring(_PROPS_WIRING + f"mp.messaging.incoming.orders-in.failure-strategy={v}\n", {}) == []
    # dead-letter-queue は、DLQ 用のシリアライザの指定が要る (無いと input-dlq-serializer-unset)
    dlq = (_PROPS_WIRING + "mp.messaging.incoming.orders-in.failure-strategy=dead-letter-queue\n"
           "mp.messaging.incoming.orders-in.dead-letter-queue.value.serializer=org.apache.kafka.common.serialization.StringSerializer\n")
    assert G.analyze_channel_wiring(dlq, {}) == []


def test_channel_name_not_in_outgoing_config_is_high():
    src = {"/w/KafkaService.java": '@Inject @Channel("rewards-out") Emitter<Object> e;'}
    f = G.analyze_channel_wiring(_PROPS_WIRING, src)
    assert [x["rule"] for x in f] == ["output-channel-not-configured"]
    assert "rewards-out" in f[0]["detail"] and "rewards" in f[0]["detail"]


def test_channel_name_matching_outgoing_config_passes():
    src = {"/w/KafkaService.java": '@Inject @Channel("rewards") Emitter<Object> e;'}
    assert G.analyze_channel_wiring(_PROPS_WIRING, src) == []


def test_two_incoming_subscribers_on_one_channel_is_high():
    src = {"/w/KafkaService.java": '@Incoming("orders-in") void a(Object o) {}',
           "/w/RewardConsumer.java": '@Incoming("orders-in") void b(Object o) {}'}
    f = G.analyze_channel_wiring(_PROPS_WIRING, src)
    assert [x["rule"] for x in f] == ["input-multiple-subscribers"]


def test_one_subscriber_per_channel_passes():
    src = {"/w/KafkaService.java": '@Incoming("orders-in") void a(Object o) {}\n@Incoming("other") void b(Object o) {}'}
    assert G.analyze_channel_wiring(_PROPS_WIRING, src) == []


def test_json_topic_with_json_deserializer_passes():
    f = G.analyze_input_formats(_props("orders-in", "io.x.infrastructure.OrderTicketDeserializer"),
                                _JSON_SRC, {"orders-in": None})
    assert f == []


def test_json_registered_topic_read_as_avro_is_high():
    f = G.analyze_input_formats(_props("orders-in", "io.x.infrastructure.WorkDeserializer", "http://r"),
                                _AVRO_SRC, {"orders-in": "JSON"})
    assert [x["rule"] for x in f] == ["input-json-read-as-avro"]


def test_unknown_deserializer_on_avro_topic_is_medium():
    f = G.analyze_input_formats(_props("dataproduct-x", "io.x.Missing"), {}, {"dataproduct-x": "AVRO"})
    assert [x["rule"] for x in f] == ["input-avro-deserializer-unknown"] and f[0]["severity"] == "medium"


def test_artifact_candidates_cover_dataproduct_subject():
    assert G._artifact_candidates("dataproduct-assembly-order-work")[:2] == [
        "dataproduct-assembly-order-work-value", "assembly-order-work-value"]


# ─── Avro のフィールド名の検査 / スキーマ取得の失敗 ───────────────────────────────

_SCHEMA = ('{"type":"record","name":"W","fields":[{"name":"itemId","type":"string"},{"name":"orderId","type":"string"},'
           '{"name":"workStatus","type":{"type":"enum","name":"S","symbols":["A"]}},'
           '{"name":"lines","type":{"type":"array","items":{"type":"record","name":"L","fields":[{"name":"price","type":"long"}]}}}]}')

_BAD_SRC = {"/w/KafkaService.java": 'import org.apache.avro.generic.GenericRecord;\n'
            'String a = getStringField(record, "order_id");\nObject b = record.get("line_items");\nObject c = record.get("orderId");'}


def test_avro_field_names_include_nested():
    assert G.avro_field_names(_SCHEMA) == {"itemId", "orderId", "workStatus", "lines", "price"}
    assert G.avro_field_names("not json") == set()


def test_field_not_in_schema_is_high():
    # 過去事例: reward が、スキーマに無い order_id / line_items を読み、全件、失敗した
    f = G.analyze_avro_field_usage(_BAD_SRC, G.avro_field_names(_SCHEMA), "dataproduct-x")
    assert sorted(x["detail"].split('"')[1] for x in f) == ["line_items", "order_id"]
    assert all(x["rule"] == "avro-field-not-in-schema" and x["severity"] == "high" for x in f)


def test_fields_in_schema_pass_and_non_avro_sources_are_skipped():
    ok = {"/w/K.java": 'import org.apache.avro.generic.GenericRecord;\nrecord.get("orderId"); record.get("price");'}
    assert G.analyze_avro_field_usage(ok, G.avro_field_names(_SCHEMA), "t") == []
    other = {"/w/M.java": 'Map<String,String> m; m.get("anything");'}
    assert G.analyze_avro_field_usage(other, G.avro_field_names(_SCHEMA), "t") == []
    assert G.analyze_avro_field_usage(_BAD_SRC, set(), "t") == []   # スキーマが無いときは、別の規則 (取得失敗) で扱う


def test_lookup_reports_missing_registry_env(monkeypatch):
    monkeypatch.delenv("APICURIO_REGISTRY_URL", raising=False)
    found, reason = G._lookup_schema_detail("dataproduct-x")
    assert found is None and "APICURIO_REGISTRY_URL" in reason and "未設定" in reason


def test_lookup_reports_connection_failure(monkeypatch):
    monkeypatch.setenv("APICURIO_REGISTRY_URL", "http://reg:8080")

    def boom(*a, **k):
        raise TimeoutError("t")
    monkeypatch.setattr(G.httpx, "get", boom)
    found, reason = G._lookup_schema_detail("dataproduct-x")
    assert found is None and "接続できません" in reason


def test_fetch_input_schemas_fails_loudly_when_schema_missing(monkeypatch, tmp_path):
    props = tmp_path / "application.properties"
    props.write_text("mp.messaging.incoming.orders-in.topic=dataproduct-x\n"
                     "mp.messaging.incoming.orders-in.value.deserializer=io.x.D\n", encoding="utf-8")
    monkeypatch.setattr(G, "_resolve_safe", lambda p: (True, tmp_path / "application.properties"))
    monkeypatch.delenv("APICURIO_REGISTRY_URL", raising=False)
    r = G.fetch_input_schemas.invoke({"properties_path": str(props)})
    assert r["success"] is False and "推測で実装せず" in r["error"]
    assert r["topics"]["dataproduct-x"]["schema_found"] is False and "reason" in r["topics"]["dataproduct-x"]


def test_check_input_topic_format_flags_unavailable_schema_and_bad_fields(monkeypatch, tmp_path):
    (tmp_path / "src/main/java").mkdir(parents=True)
    (tmp_path / "src/main/java/KafkaService.java").write_text(_BAD_SRC["/w/KafkaService.java"], encoding="utf-8")
    props = tmp_path / "application.properties"
    props.write_text("mp.messaging.incoming.orders-in.topic=dataproduct-x\n"
                     "mp.messaging.incoming.orders-in.value.deserializer=io.apicurio.registry.serde.avro.AvroKafkaDeserializer\n"
                     "mp.messaging.incoming.orders-in.apicurio.registry.url=http://r\n", encoding="utf-8")
    monkeypatch.setattr(G, "_resolve_safe", lambda p: (True, __import__("pathlib").Path(p)))
    monkeypatch.setattr(G, "_lookup_schema_detail", lambda t: (None, "未登録"))
    r = G.check_input_topic_format.invoke({"properties_path": str(props), "src_dir": str(tmp_path / "src/main/java")})
    assert [x["rule"] for x in r["findings"]] == ["input-schema-unavailable"]
    monkeypatch.setattr(G, "_lookup_schema_detail", lambda t: ({"type": "AVRO", "_full": _SCHEMA}, ""))
    r = G.check_input_topic_format.invoke({"properties_path": str(props), "src_dir": str(tmp_path / "src/main/java")})
    assert {x["rule"] for x in r["findings"]} == {"avro-field-not-in-schema"} and r["verdict"] == "FAIL"


# ─── 複数の入力 (JSON + Avro) ─────────────────────────────────────────────────

_TWO_PROPS = ("mp.messaging.incoming.orders-in.topic=orders-in\n"
              "mp.messaging.incoming.orders-in.value.deserializer=io.x.infrastructure.OrderTicketDeserializer\n"
              "mp.messaging.incoming.assembly-order-work.topic=dataproduct-assembly-order-work\n"
              "mp.messaging.incoming.assembly-order-work.value.deserializer=io.apicurio.registry.serde.avro.AvroKafkaDeserializer\n"
              "mp.messaging.incoming.assembly-order-work.apicurio.registry.url=http://r\n")


def test_parse_two_channels():
    c = G.parse_incoming_channels(_TWO_PROPS)
    assert {k: v["topic"] for k, v in c.items()} == {"orders-in": "orders-in", "assembly-order-work": "dataproduct-assembly-order-work"}


def test_two_inputs_fine_when_each_matches_its_format():
    f = G.analyze_input_formats(_TWO_PROPS, {**_JSON_SRC, **_AVRO_SRC},
                                {"orders-in": None, "dataproduct-assembly-order-work": "AVRO"})
    assert f == []


def test_fetch_schemas_json_topic_is_not_a_failure(monkeypatch, tmp_path):
    props = tmp_path / "application.properties"
    props.write_text(_TWO_PROPS, encoding="utf-8")
    monkeypatch.setattr(G, "_resolve_safe", lambda p: (True, props))

    def fake(topic):
        if topic.startswith("dataproduct-"):
            return {"artifact_id": "a", "type": "AVRO", "schema": _SCHEMA, "truncated": False, "_full": _SCHEMA}, ""
        return None, "未登録"
    monkeypatch.setattr(G, "_lookup_schema_detail", fake)
    r = G.fetch_input_schemas.invoke({"properties_path": str(props)})
    assert r["success"] is True
    assert r["topics"]["orders-in"]["schema_found"] is None and r["topics"]["orders-in"]["format"] == "json"
    assert r["topics"]["dataproduct-assembly-order-work"]["schema_found"] is True


def test_field_check_uses_union_of_avro_inputs(monkeypatch, tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src/K.java").write_text('import org.apache.avro.generic.GenericRecord;\nr.get("a"); r.get("b");', encoding="utf-8")
    props = tmp_path / "application.properties"
    props.write_text("mp.messaging.incoming.x.topic=dataproduct-x\nmp.messaging.incoming.x.value.deserializer=io.apicurio.registry.serde.avro.AvroKafkaDeserializer\n"
                     "mp.messaging.incoming.y.topic=dataproduct-y\nmp.messaging.incoming.y.value.deserializer=io.apicurio.registry.serde.avro.AvroKafkaDeserializer\n"
                     "mp.messaging.incoming.x.apicurio.registry.url=http://r\nmp.messaging.incoming.y.apicurio.registry.url=http://r\n", encoding="utf-8")
    monkeypatch.setattr(G, "_resolve_safe", lambda p: (True, __import__("pathlib").Path(p)))
    schemas = {"dataproduct-x": '{"type":"record","name":"X","fields":[{"name":"a","type":"string"}]}',
               "dataproduct-y": '{"type":"record","name":"Y","fields":[{"name":"b","type":"string"}]}'}
    monkeypatch.setattr(G, "_lookup_schema_detail", lambda t: ({"type": "AVRO", "_full": schemas[t]}, ""))
    r = G.check_input_topic_format.invoke({"properties_path": str(props), "src_dir": str(tmp_path / "src")})
    assert r["findings"] == []   # a は X に、b は Y にある。どちらも、スキーマのどれかに存在する


def test_dlq_without_serializer_is_high():
    """独自デシリアライザ + dead-letter-queue は、AvroOrderSerializer が無く、起動に失敗した (reward)。"""
    props = ("mp.messaging.incoming.orders-in.topic=dataproduct-x\n"
             "mp.messaging.incoming.orders-in.value.deserializer=io.x.AvroOrderDeserializer\n"
             "mp.messaging.incoming.orders-in.failure-strategy=dead-letter-queue\n"
             "mp.messaging.incoming.orders-in.dead-letter-queue.topic=reward-dlq\n")
    rules = [x["rule"] for x in G.analyze_channel_wiring(props, {})]
    assert "input-dlq-serializer-unset" in rules
    assert "input-avro-custom-deserializer" in rules


def test_dlq_with_explicit_serializer_passes():
    props = ("mp.messaging.incoming.orders-in.topic=orders-in\n"
             "mp.messaging.incoming.orders-in.failure-strategy=dead-letter-queue\n"
             "mp.messaging.incoming.orders-in.dead-letter-queue.value.serializer=org.apache.kafka.common.serialization.StringSerializer\n")
    assert G.analyze_channel_wiring(props, {}) == []


def test_standard_avro_deserializer_on_dataproduct_passes():
    props = ("mp.messaging.incoming.orders-in.topic=dataproduct-x\n"
             "mp.messaging.incoming.orders-in.value.deserializer=io.apicurio.registry.serde.avro.AvroKafkaDeserializer\n"
             "mp.messaging.incoming.orders-in.failure-strategy=ignore\n")
    assert G.analyze_channel_wiring(props, {}) == []
