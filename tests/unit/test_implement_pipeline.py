"""固定手順の実装パイプライン。モデルと道具は、差し替える (クラスタ・GitHub・Maven は、使わない)。"""
from pathlib import Path

from tools.coding import implement_pipeline as ip

GOOD_KAFKA = "package io.quarkusdroneshop.infrastructure;\n@Incoming(\"orders-in\") class KafkaService { Object rewardEvent; String customerName, orderId; double rewardAmount; }\n"
GOOD = (
    f"=== FILE: {ip._KAFKA_SERVICE} ===\n{GOOD_KAFKA}=== END ===\n"
    "=== FILE: src/main/java/io/quarkusdroneshop/application/RewardService.java ===\npackage x; class RewardService {}\n=== END ===\n"
    "=== FILE: src/test/java/io/quarkusdroneshop/application/RewardServiceTest.java ===\npackage x; class RewardServiceTest {}\n=== END ===\n"
)
MSG = ("Developer Hub のウィザードからの実装依頼です。\n対象リポジトリ: quarkusdroneshop/quarkusdroneshop-reward (ウィザードが作成済み。)\n"
       "仕様: /workspace/quarkusdroneshop-reward/specs/first-feature.yaml を load_feature_spec で読み\n追加の指示: 合計は orderTotal を使う\n"
       "これは初期段階 (リポジトリ作成直後の最初の実装) です。")


def _repo(tmp_path: Path) -> Path:
    r = tmp_path / "quarkusdroneshop-reward"
    (r / "src/main/resources").mkdir(parents=True)
    (r / "src/main/java/io/quarkusdroneshop/infrastructure").mkdir(parents=True)
    (r / "specs").mkdir()
    (r / "specs/first-feature.yaml").write_text("feature: x\n")
    (r / "src/main/resources/application.properties").write_text("mp.messaging.incoming.orders-in.topic=dataproduct-x\n")
    (r / ip._KAFKA_SERVICE).write_text("// TODO\n")
    return r


class Rec:
    def __init__(self, repo, maven=None, llm_outputs=None, ready=True):
        self.repo, self.calls, self.written = repo, [], {}
        self.maven_results = list(maven or [{"success": True, "passed": True}])
        self.outputs = list(llm_outputs or [GOOD])
        self.prompts = []
        self.ready = ready

    def tools(self):
        def rec(name, ret):
            def f(**kw):
                self.calls.append((name, kw))
                return ret(kw) if callable(ret) else ret
            return f

        def write(**kw):
            self.calls.append(("write", kw))
            self.written[kw["file_path"]] = kw["content"]
            return {"success": True}

        def maven(**kw):
            self.calls.append(("maven", kw))
            return self.maven_results.pop(0) if len(self.maven_results) > 1 else self.maven_results[0]

        return ip.Tools(
            clone=rec("clone", {"success": True, "repo_path": str(self.repo)}),
            branch=rec("branch", {"success": True}),
            load_spec=rec("load_spec", lambda kw: {"success": True, "ready_to_implement": self.ready, "questions": ["Q1"], "missing": [],
                                                    "spec": {"kafka": {"produces": [{"topic": "rewards"}], "consumes": [{"topic": "dataproduct-assembly-order-work"}]}}}),
            fetch_schemas=rec("schemas", {"success": True}),
            check_topics=rec("topics", {"success": True, "findings": []}),
            check_coverage=rec("coverage", {"success": True, "findings": []}),
            maven=maven, write=write,
            commit=rec("commit", {"success": True}), push=rec("push", {"success": True}),
            create_pr=rec("pr", {"success": True, "url": "https://github.com/quarkusdroneshop/quarkusdroneshop-reward/pull/1", "number": 1}),
            merge_initial=rec("merge", {"success": True}),
        )

    def llm(self, system, user):
        self.prompts.append(user)
        return self.outputs.pop(0) if len(self.outputs) > 1 else self.outputs[0]


def _run(tmp_path, **kw):
    r = Rec(_repo(tmp_path), **kw)
    p = ip.Pipeline(tools=r.tools(), llm=r.llm, contracts=ip.load_contracts())
    return r, p.run(ip.parse_request(MSG))


def test_parse_request():
    q = ip.parse_request(MSG)
    assert (q.owner, q.repo, q.spec_name, q.instruction, q.initial) == (
        "quarkusdroneshop", "quarkusdroneshop-reward", "first-feature", "合計は orderTotal を使う", True)
    assert ip.parse_request("こんにちは") is None
    assert ip.parse_request("Developer Hub のウィザードからの実装依頼です。(続き) 承認します。") is None


def test_happy_path_creates_pr_and_merges_initial(tmp_path):
    r, reply = _run(tmp_path)
    assert "pull/1" in reply and "マージしました" in reply
    names = [n for n, _ in r.calls]
    assert names.index("maven") < names.index("commit") < names.index("push") < names.index("pr") < names.index("merge")
    commit = dict(r.calls[names.index("commit")][1])
    assert all(p.startswith("src/") for p in commit["files"])      # target/ などを、含めない


def test_unready_spec_returns_questions_without_llm(tmp_path):
    r, reply = _run(tmp_path, ready=False)
    assert "Q1" in reply and not r.prompts and "commit" not in [n for n, _ in r.calls]


def test_forbidden_path_is_rejected_and_repaired(tmp_path):
    bad = "=== FILE: src/main/java/com/example/reward/KafkaService.java ===\n@Incoming(\"x\") class A {}\n=== END ===\n"
    r, reply = _run(tmp_path, llm_outputs=[bad, GOOD])
    assert "pull/1" in reply
    assert "書けない場所" in r.prompts[1]                          # 2 回目の依頼に、理由が入る
    assert not any("com/example" in k for k in r.written)


def test_maven_failure_feeds_summary_back_then_succeeds(tmp_path):
    fail = {"success": True, "passed": False, "errors": ["KafkaService.java:37:44 cannot find symbol / symbol: variable PROCESSING"], "output_tail": "x"}
    r, reply = _run(tmp_path, maven=[fail, {"success": True, "passed": True}], llm_outputs=[GOOD, GOOD])
    assert "pull/1" in reply
    assert "variable PROCESSING" in r.prompts[1]


def test_gives_up_after_max_attempts_without_pr(tmp_path):
    fail = {"success": True, "passed": False, "errors": ["E"], "output_tail": ""}
    r, reply = _run(tmp_path, maven=[fail], llm_outputs=[GOOD])
    assert "PR は作成していません" in reply
    assert "pr" not in [n for n, _ in r.calls] and "push" not in [n for n, _ in r.calls]


def test_contract_fields_are_required(tmp_path):
    no_fields = GOOD.replace("customerName", "memberId").replace("rewardAmount", "points")
    r, reply = _run(tmp_path, llm_outputs=[no_fields, GOOD])
    assert "pull/1" in reply
    assert "契約の項目 customerName" in r.prompts[1]


def test_incoming_outside_kafka_service_is_rejected():
    files = [("src/main/java/io/quarkusdroneshop/application/Other.java", "@Incoming(\"orders-in\") class A {}"),
             ("src/test/java/io/quarkusdroneshop/application/OtherTest.java", "class T {}")]
    assert any("@Incoming は" in p for p in ip.validate_files(files))


def test_authorize_denial_stops_before_any_tool(tmp_path):
    rr = Rec(_repo(tmp_path))
    p = ip.Pipeline(tools=rr.tools(), llm=rr.llm, authorize=lambda t: "禁止" if t == "write_file" else None)
    assert "実行できません" in p.run(ip.parse_request(MSG)) and not rr.calls


def test_parse_files_strips_code_fence():
    out = "=== FILE: src/main/java/io/quarkusdroneshop/a/A.java ===\n```java\nclass A {}\n```\n=== END ===\n"
    assert ip.parse_files(out) == [("src/main/java/io/quarkusdroneshop/a/A.java", "class A {}\n")]


def test_input_topic_semantics_are_given_to_the_model(tmp_path):
    r, _ = _run(tmp_path)
    assert "orderItemCount" in r.prompts[0] and "FULFILLED" in r.prompts[0] and "重複なし" in r.prompts[0]
