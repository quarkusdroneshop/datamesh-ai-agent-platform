"""
Orchestrator 意図分類・ルーティングのテスト
"""
import pytest

from agent.orchestrator.router import classify_intent, route_to_agent


@pytest.mark.parametrize("text,expected_intent", [
    ("スキーマを同期してください",             "schema_sync"),
    ("テーブルをOpenMetadataに登録して",       "schema_sync"),
    ("顧客テーブルの説明を教えてください",     "metadata_search"),
    ("データを検索して",                       "metadata_search"),
    ("顧客を登録してください",                 "data_register"),
    ("BOMを登録したい",                        "data_register"),
    ("顧客情報を検索して",                     "data_search"),
    ("顧客情報を更新してください",             "data_update"),
    ("テーブルの説明を更新して",               "metadata_update"),
    ("データの流れを確認したい",               "lineage_check"),
    ("こんにちは",                             "chitchat"),
    ("よくわからない質問です",                 "unknown"),
])
def test_classify_intent(text, expected_intent):
    assert classify_intent(text) == expected_intent


@pytest.mark.parametrize("intent,expected_agent", [
    ("chitchat",         "chitchat"),
    ("schema_sync",      "schema"),
    ("metadata_search",  "search"),
    ("metadata_update",  "schema"),
    ("data_register",    "registration"),
    ("data_search",      "search"),
    ("data_update",      "registration"),
    ("lineage_check",    "search"),
    ("unknown",          "search"),
])
def test_route_to_agent(intent, expected_agent):
    state = {"intent": intent, "messages": [], "thread_id": "test"}
    assert route_to_agent(state) == expected_agent


@pytest.mark.parametrize("text", [
    "ガバナンスチェックをして",
    "必須設定の漏れを確認して",
    "counterのConfigMapに設定漏れがないか見て",
    "catalog-info.yamlを検査して",
    "tekton.dev/cicd アノテーションがあるか",
    "ラベルがセレクタと一致しているか",
    "仕様の事後条件にテストがあるか確認して",
    "ポリシー違反がないか確認して",
])
def test_governance_intent(text):
    assert classify_intent(text) == "governance"
    assert route_to_agent({"intent": "governance"}) == "governance"


@pytest.mark.parametrize("text,expected", [
    ("データ品質を確認したい", "metadata_search"),
    ("podのログを確認して", "operations"),
    ("トピックを作成して", "schema_sync"),
])
def test_governance_does_not_shadow_existing_intents(text, expected):
    assert classify_intent(text) == expected


@pytest.mark.parametrize("text", [
    "リワードポイント付与を実装して",
    "specs/reward-point-grant.yaml の機能を実装したい",
    "この仕様のテストを書いて",
    "プルリクを作って",
    "コードを修正してください",
])
def test_coding_intent(text):
    assert classify_intent(text) == "coding"
    assert route_to_agent({"intent": "coding"}) == "coding"


@pytest.mark.parametrize("text", [
    "ランブックを実行して",
    "新しい環境を構築して",
    "サービスのオンボーディングを進めて",
    "クラスタ移行の手順を確認したい",
    "orders-up が止まったので復旧手順を実行して",
    "GPUを8時間確保して",
    "GPUの状況は？",
    "GPUの取得状況について教えてください",
    "GUPの取得状況について教えてください",
    "g6e の空きはある？",
    "GPU を延長して",
    "Qwen4 を起動して",
    "GPUを停止して",
])
def test_workflow_intent(text):
    assert classify_intent(text) == "workflow"
    assert route_to_agent({"intent": "workflow"}) == "workflow"


@pytest.mark.parametrize("text,expected", [
    ("podを再起動して", "workflow"),
    ("デプロイの状態を教えて", "operations"),
    ("仕様のテストカバレッジを確認して", "governance"),
    ("必須設定の漏れを確認して", "governance"),
    ("顧客を登録してください", "data_register"),
    ("データを検索して", "metadata_search"),
])
def test_new_intents_do_not_shadow_existing(text, expected):
    assert classify_intent(text) == expected


@pytest.mark.parametrize("text", [
    "リワードポイント付与の仕様を作って",
    "仕様をまとめてください",
    "要件を整理したい",
    "事後条件を洗い出して",
    "この機能の仕様のドラフトを作成して",
])
def test_planning_intent(text):
    assert classify_intent(text) == "planning"
    assert route_to_agent({"intent": "planning"}) == "planning"


@pytest.mark.parametrize("text,expected", [
    ("この仕様のテストを書いて", "coding"),
    ("仕様を実装して", "coding"),
    ("仕様のテストカバレッジを確認して", "governance"),
])
def test_planning_does_not_shadow_coding_or_governance(text, expected):
    assert classify_intent(text) == expected


@pytest.mark.parametrize("text", [
    "podの状態を確認して",
    "counterのpodのログを見せて",
    "デプロイの状態を教えて",
    "oc get pods を実行した結果を見たい",
    "ファイルを読んで",
])
def test_operations_intent(text):
    assert classify_intent(text) == "operations"
    assert route_to_agent({"intent": "operations"}) == "operations"


@pytest.mark.parametrize("text", [
    # 運用の状況・問題の質問は、メタデータ検索 (対象を聞き返してしまう) ではなく、OpsManager の状態を読む operations へ
    "現在運用上問題となっている箇所はあるか？",
    "いま異常な箇所はありますか",
    "運用上の問題を教えて",
    "システムの状況を教えて",
    "OpsManagerの状況を教えて",
    "基盤の稼働状況は",
    "止まっているものはある？",
    "何か落ちてない？",
])
def test_operations_status_questions(text):
    assert classify_intent(text) == "operations"
    assert route_to_agent({"intent": "operations"}) == "operations"


@pytest.mark.parametrize("text,expected", [
    ("orders-upが止まってる、再起動して", "workflow"),     # 変更を伴う依頼は、承認付きの workflow
    ("コードのエラーを修正して", "coding"),
    ("データを検索して", "metadata_search"),                # 汎用の検索語は、これまでどおり
    ("顧客情報を検索して", "data_search"),
    ("テーブルの説明を教えてください", "metadata_search"),
])
def test_status_patterns_do_not_shadow_other_intents(text, expected):
    assert classify_intent(text) == expected


@pytest.mark.parametrize("text,expected", [
    # 変更を伴う操作は、読み取り専用の operations ではなく、承認付きの workflow / coding へ
    ("counterを再起動して", "workflow"),
    ("replicasを3にスケールして", "workflow"),
    ("変更をコミットしてください", "coding"),
])
def test_changing_operations_are_not_routed_to_operations(text, expected):
    assert classify_intent(text) == expected


@pytest.mark.parametrize("text", [
    "受け入れ検証をして",
    "スキーマの互換性を確認して",
    "このイベントの後方互換を検証して",
    "デプロイ後の動作を確認して",
    "仕様どおりに動いているか確認して",
    "実環境で事後条件を検証して",
])
def test_validation_intent(text):
    assert classify_intent(text) == "validation"
    assert route_to_agent({"intent": "validation"}) == "validation"


@pytest.mark.parametrize("text,expected", [
    ("スキーマを同期してください", "schema_sync"),
    ("デプロイの状態を教えて", "operations"),
    ("仕様のテストカバレッジを確認して", "governance"),
    ("必須設定の漏れを確認して", "governance"),
    ("データ品質を確認したい", "metadata_search"),
    ("仕様を実装して", "coding"),
])
def test_validation_does_not_shadow_existing_intents(text, expected):
    assert classify_intent(text) == expected


@pytest.mark.parametrize("text", [
    "現在、起動しているPodを確認できますか？",   # 実際に Console のチャットでエラーになった質問
    "Podの一覧を見せて",
    "どのPodが動いていますか",
    "podを教えて",
    "Podは何個ありますか",
    "pods が起動しているか知りたい",
    "ポッドの状況を教えて",
    "namespaceの一覧を見せて",
    "ネームスペースを教えて",
    "ルートの一覧を見せて",
    "routeを確認したい",
    "Deploymentの状態を教えて",
    "デプロイメントの状態を教えて",
])
def test_operations_phrases(text):
    assert classify_intent(text) == "operations"
    assert route_to_agent({"intent": "operations"}) == "operations"


@pytest.mark.parametrize("text,expected", [
    # 英単語の一部は拾わない
    ("podcastの情報を教えて", "unknown"),
    ("tripodについて", "unknown"),
    # 変更を伴う依頼は、読み取り専用の operations ではなく workflow へ
    ("Podを再起動して", "workflow"),
    ("podをスケールして", "workflow"),
    # 先に判定される意図は変わらない
    ("podの設定漏れがないか確認して", "governance"),
    ("スキーマを同期してください", "schema_sync"),
    ("顧客を検索して", "data_search"),
])
def test_pod_phrases_do_not_shadow_other_intents(text, expected):
    assert classify_intent(text) == expected


# ─── Developer Hub のウィザードからの実装依頼は、planning に取られず、必ず coding ──────────

_WIZARD_REQUEST = (
    "Developer Hub のウィザードからの実装依頼です。\n"
    "対象リポジトリ: quarkusdroneshop/quarkusdroneshop-reward (ウィザードが作成済み。まず git_clone_repo で取得してください)\n"
    "仕様: /workspace/quarkusdroneshop-reward/specs/first-feature.yaml を load_feature_spec で読み、その仕様を実装して\n"
    "追加の指示: (なし)\n"
    "仕様を満たすよう実装し、テストを書き、ビルドとテストを通した上で、作業ブランチを push して PR を作成してください。\n"
    "マージはしないでください。PR の URL を返してください。"
)


def test_wizard_request_goes_to_coding_not_planning():
    assert classify_intent(_WIZARD_REQUEST) == "coding"
    assert classify_intent("仕様のドラフトを作成して") == "planning"      # 通常の依頼は従来どおり
