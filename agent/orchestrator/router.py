import re

from agent.common.state import AgentState

# キーワードベースの意図分類
_INTENT_PATTERNS: list[tuple[str, list[str]]] = [
    # NOTE: 挨拶・雑談は最優先でチェックする。LLM の判断 (tool_choice="auto") に
    # 任せると、指示に従わずツールを呼び出してしまうことがあり応答が遅くなる
    # (ReAct ループが発生し vLLM への往復が増える) ため、キーワードで確実に
    # 弾いてツール無しの chitchat_node に固定でルーティングする。
    ("chitchat", [
        r"^こんにちは[!!。、\s]*$", r"^こんばんは[!!。、\s]*$", r"^おはよう(ございます)?[!!。、\s]*$",
        r"^hello[!.\s]*$", r"^hi[!.\s]*$", r"^hey[!.\s]*$",
        r"^ありがとう(ございます)?[!!。、\s]*$", r"^よろしく(お願いします)?[!!。、\s]*$",
    ]),
    # Developer Hub のウィザードからの実装依頼 (buildCodingMessage の書き出し) は、必ず coding。
    # 依頼文には「仕様」「作成して」が含まれ、下の planning の語に当たって、実装されずに仕様のドラフト作成へ
    # 回ってしまうため、planning より先に固定する。
    ("coding", [r"^developer hub のウィザードからの実装依頼"]),
    # Planning — 曖昧な依頼を、実装を始められる機能仕様のドラフトに整える。
    # "仕様のテストを書いて" (coding) と区別するため、"仕様を作る/まとめる" 系の動詞に限定し、
    # coding より先に判定する。
    ("planning", [
        "仕様を(書|作|まとめ|整理|起こ)", "仕様.*(ドラフト|下書き|作成して|作って)",
        "要件.*(整理|まとめ|洗い出|定義)", "(前提|事後)条件.*(作|考|洗い出|整理)",
        "機能.*(企画|計画|設計)", "(計画|プラン).*(作|立|考)", "ドラフト", "要件定義",
    ]),
    # Coding — 仕様からの実装・テスト追加。governance の "仕様.*テスト" より先に判定する
    # ("仕様のテストを書いて" は実装依頼、"仕様のテストカバレッジを確認" は検査依頼)。
    ("coding", [
        "実装して", "実装したい", "実装を.*(お願い|依頼)", "機能.*(追加して|実装)",
        "コード.*(修正|変更|書い|生成)", "テスト.*(書い|追加して|作成して)",
        "(プルリク|pull ?request).*(作|出)", "リファクタ", "specs/", "仕様.*実装",
        "コミット(して|を作|してください)",
    ]),
    # Workflow — ランブックに従った複数ステップの作業と、承認付きの変更 (再起動・スケール)。
    ("workflow", [
        "ランブック", "runbook", "ワークフロー.*(実行|進め)",
        "環境.*(構築|払い出し)", "オンボーディング", "onboarding",
        "クラスタ.*移行", "移行.*(手順|作業)", "(障害|復旧).*(手順|対応.*実行)",
        "orders-up.*(停滞|止ま)",
        "再起動", "スケール", "レプリカ.*(変更|増|減|にして)", "restart", "scale",
        # GPU (Qwen4) の確保・延長・停止・状況
        "gpu.*(確保|起動|停止|止め|解放|延長|状況|状態|どう)", "(確保|起動|停止|解放|延長).*gpu", "qwen4.*(起動|停止|止め|状況|状態)",
        # 語だけで GPU の話とみなす ("GPU の取得状況は?" "gpu 空いてる?")。入力の打ち間違い (GUP) も拾う。
        # データ資産としての GPU は、まず無いので、検索担当へは回さない。
        "gpu", "gup", "qwen4", "g6e", "p4d",
    ]),
    # Validation — 変更後の受け入れ検証 (実環境の観測、スキーマの後方互換)。静的な規約の検査 (governance) とは別。
    ("validation", [
        "受け入れ.*(検証|テスト|確認)", "(実環境|本番相当|開発環境).*(検証|確認)", "デプロイ後.*(検証|確認)",
        "(スキーマ|イベント).*互換", "互換性.*(確認|検証|チェック)", "後方互換", "avro.*(互換|比較)",
        "事後条件.*(検証|実環境)", "仕様どおり.*(動|確認|検証)", "e2e.*(検証|確認)",
    ]),
    # データ品質の結果 (OpenMetadata) — 運用 (operations) の「エラー + あるか」より先に拾う。search_agent の
    # get_data_quality_overview が、失敗したルールを、テーブルごとに返す。品質ルールの新規作成 ("品質.*ルール") は schema_sync が先に判定する。
    ("metadata_search", [
        # 作成・追加・削除などの依頼 (品質ルールの新規作成) は、除く
        r"(?s)^(?!.*(ルール|作成|追加|登録|削除|rule|create|add)).*(品質.*(チェック|エラー|失敗|異常|問題|状況|結果|状態)|データ品質|quality.*(error|fail|check|result|status))",
    ]),
    # Operations (状況の質問) — 「いま運用上の問題はあるか」「異常は」「システムの状況は」。OpsManager の状態を読んで答える。
    # 変更を伴う語 (再起動・スケール・実装など) は上の workflow / coding が先に判定する。メタデータ検索の汎用語
    # ("検索" など) には取られないよう、governance / metadata_search より前に置く。
    ("operations", [
        "運用.*(問題|異常|状況|状態|課題|障害|アラート|ヘルス)",
        "(問題|異常|障害|不具合|エラー).*(箇所|あるか|ないか|ありますか|ありませんか|ある\\?|ある？|出て|起き|発生)",
        "opsmanager", "ops ?manager", "オプスマネージャ",
        "(稼働|システム|基盤|全体).*(状況|状態|ヘルス|健全)", "ヘルスチェック", "health ?check",
        "(止まって|落ちて|動いていない|動いてない|おかしい|遅れて|滞って)",
        "(いま|今|現在).*(問題|異常|障害|エラー)",
    ]),
    # Governance — 規約・ポリシーの検査 (読み取り専用)。"確認"/"チェック" 等の汎用語は
    # 他の意図に取られやすいため、ガバナンス固有の語との組み合わせに限定し、
    # schema_sync / metadata_search より先に判定する。
    ("governance", [
        "ガバナンス", "governance", "コンプライアンス", "compliance",
        "規約.*(確認|検査|チェック|違反)", "ポリシー.*(確認|検査|チェック|違反)",
        "(必須|設定).*(漏れ|不足|欠落)", "必須設定", "required.*config",
        "catalog-info.*(確認|検査|チェック)", "カタログ.*(検査|チェック)",
        "tekton\\.dev/cicd", "ラベル.*(一致|不一致|整合)",
        "仕様.*(テスト|カバレッジ|対応)", "事後条件.*(テスト|確認)", "前提条件.*(テスト|確認)",
    ]),
    # NOTE: metadata_search の "検索"/"テーブル.*説明" 等は汎用的すぎるため、
    # より具体的な data_search / metadata_update / data_register / data_update
    # を先にチェックしないと誤って metadata_search にマッチしてしまう。
    ("schema_sync", [
        "スキーマ.*同期", "スキーマ.*登録", "スキーマ.*反映",
        "openmetadata.*登録", "テーブル.*登録", "schema.*sync",
        "トピック.*登録", "トピック.*追加", "トピック.*作成", "トピック.*削除",
        "topic.*register", "topic.*create", "topic.*delete",
        # NOTE: 実際のトピック名自体が英語("orders-topic"等)であることが多く、
        # 「orders-topicを削除して」のように英語のトピック名+日本語の動詞が
        # 混在するケースがある。この場合「トピック」というカタカナ語も
        # 「delete」という英語動詞も現れないため、上記のパターンだけでは
        # 一致しない。"topic" という文字列(英語トピック名の一部としても
        # 頻出)と日本語の動詞を組み合わせて拾う。
        "topic.*作成", "topic.*追加", "topic.*登録", "topic.*削除",
        # NOTE: トピック名はユーザーが自由に指定する任意の文字列("orders-test"
        # 等)であり、「トピック」「topic」という語すら含まないことが多い
        # (実際に "Aサイトにあるorders-testを削除して" で発生・再現した)。
        # 名前ベースのキーワード一致には限界があるため、「Aサイト/Bサイト/
        # Cサイト」という対象サイトの明示 + 作成/追加/登録/削除動詞の組み合わせを
        # 十分に強いシグナルとして扱い、フォールバックでこちらもマッチさせる。
        # classify_intent_detailed は text.lower() 済みの文字列に対して照合するため
        # 小文字の a/b/c で判定する。
        "[abc]サイト.*作成", "[abc]サイト.*追加", "[abc]サイト.*登録", "[abc]サイト.*削除",
        # NOTE: 品質ルールの新規作成依頼(create_quality_rule は schema_agent の
        # ツール)が、"品質" を含まない "データ.*追加" 等の汎用パターンに
        # 先に一致してしまい、この機能を持たない registration_agent へ誤って
        # ルーティングされる事象を確認した("...データ品質ルールを追加して"
        # という文言が data_register の "データ.*追加" に一致してしまうため)。
        # schema_sync はリスト内で data_register より先に評価されるため、
        # 品質ルール関連のパターンをここに追加して優先させる。
        "品質.*ルール", "品質.*テスト", "quality.*rule", "test.*case.*追加",
        "リネージ.*追加", "リネージ.*削除", "lineage.*追加",
        # データメッシュのマップ (Datamesh Console) へのアプリ登録・削除
        "マップ.*追加", "マップ.*反映", "マップ.*登録", "マップ.*削除", "データメッシュ.*アプリ", "datamesh.*map",
        "(ui|アプリ).*マップ", "マップ.*(ui|アプリ)",
    ]),
    ("metadata_update", [
        "説明.*更新", "タグ.*付け", "オーナー.*変更",
        "description.*変更", "メタデータ.*更新",
    ]),
    ("data_register", [
        "顧客.*登録", "bom.*登録", "データ.*追加", "新規.*登録",
        "register.*customer", "register.*bom",
    ]),
    ("data_search", [
        "顧客.*検索", "顧客.*探", "bom.*検索", "bom.*探",
        "検索.*顧客",
    ]),
    ("data_update", [
        "顧客.*更新", "情報.*変更", "ステータス.*変更",
        "update.*customer",
    ]),
    ("metadata_search", [
        "テーブル.*説明", "データ.*探", "どこ.*ある", "検索",
        "メタデータ", "説明.*教えて", "lineage", "リネージ",
        "品質.*確認", "品質.*スコア", "search",
        "データ資産", "資産.*一覧", "資産.*リスト", "データ.*一覧",
    ]),
    ("lineage_check", [
        "データの流れ", "上流", "下流", "lineage", "リネージ",
    ]),
    # Operations — 稼働状態の確認・原因の絞り込み (読み取り専用)。変更を伴う "再起動" / "スケール" は
    # 承認付きの workflow、"コミット" は coding が担当するため、ここには含めない。
    ("operations", [
        "pod.*確認", "pod.*ログ", "デプロイ.*状態", "クラスター",
        "oc get", "kubectl", "deployment.*確認",
        "ソース.*検索", "git.*ブランチ",
        "ファイル.*読", "ファイル.*検索",
        "logs?",
        # 「Podの一覧を見せて」「どのPodが動いていますか」のように、動詞や助詞に関わらず拾う。
        # NOTE: Python の \b は日本語 (\w) との境目に効かない ("podを" で外れる) ため、
        # 前後が英字でないこと、で語として切り出す ("podcast" や "tripod" は拾わない)。
        "(?<![a-z])pods?(?![a-z])", "ポッド",
        "(?<![a-z])namespaces?(?![a-z])", "ネームスペース", "名前空間",
        "(ルート|route).*(一覧|確認|見せ|教えて)",
        "deployment.*(状態|一覧|見せ|教えて)", "デプロイメント.*(状態|一覧|確認|教えて)",
    ]),
]

_INTENT_TO_AGENT = {
    "chitchat":         "chitchat",
    "schema_sync":      "schema",
    "metadata_search":  "search",
    "metadata_update":  "schema",
    "data_register":    "registration",
    "data_search":      "search",
    "data_update":      "registration",
    "lineage_check":    "search",
    "operations":       "operations",
    "governance":       "governance",
    "validation":       "validation",
    "planning":         "planning",
    "coding":           "coding",
    "workflow":         "workflow",
    "unknown":          "search",
}


def classify_intent_detailed(text: str) -> tuple[str, str | None]:
    """意図と、判定の根拠になった正規表現パターンの組を返す。
    ステータス表示で「なぜその意図と判定したか」を示すために使う。"""
    text_lower = text.lower()
    for intent, patterns in _INTENT_PATTERNS:
        for pattern in patterns:
            if re.search(pattern, text_lower):
                return intent, pattern
    return "unknown", None


def classify_intent(text: str) -> str:
    intent, _matched_pattern = classify_intent_detailed(text)
    return intent


def route_to_agent(state: AgentState) -> str:
    intent = state.get("intent", "unknown")
    return _INTENT_TO_AGENT.get(intent, "search")
