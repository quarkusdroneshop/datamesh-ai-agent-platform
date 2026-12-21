import importlib
import json
import os
import re

import structlog
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.graph import END, StateGraph

from agent.common.external_llm import ExternalLLMBlocked
from agent.common.llm import coding_max_tokens, coding_uses_claude, get_llm, sum_tokens
from agent.common.state import AgentState
from agent.orchestrator import policy
from agent.orchestrator.audit import audit
from agent.orchestrator.router import classify_intent_detailed, route_to_agent
from agent.registration_agent.agent import REGISTRATION_TOOLS
from agent.registration_agent.agent import SYSTEM_PROMPT as REGISTRATION_SYSTEM_PROMPT
from agent.schema_agent.agent import SCHEMA_TOOLS
from agent.schema_agent.agent import SYSTEM_PROMPT as SCHEMA_SYSTEM_PROMPT
from agent.search_agent.agent import SEARCH_TOOLS
from agent.search_agent.agent import SYSTEM_PROMPT as SEARCH_SYSTEM_PROMPT
from tools.common.status import status_queue_var

# NOTE: agent/governance-agent, validation-agent, operations-agent, workflow-agent, planning-agent, coding-agent はハイフン入りのディレクトリ名のため、
# 通常の import 文では読み込めない。importlib で読み込む。
_governance = importlib.import_module("agent.governance-agent.agent")
GOVERNANCE_TOOLS = _governance.GOVERNANCE_TOOLS
GOVERNANCE_SYSTEM_PROMPT = _governance.SYSTEM_PROMPT

_validation = importlib.import_module("agent.validation-agent.agent")
VALIDATION_TOOLS = _validation.VALIDATION_TOOLS
VALIDATION_SYSTEM_PROMPT = _validation.SYSTEM_PROMPT

_operations = importlib.import_module("agent.operations-agent.agent")
OPERATIONS_TOOLS = _operations.OPERATIONS_TOOLS
OPERATIONS_SYSTEM_PROMPT = _operations.SYSTEM_PROMPT

_workflow = importlib.import_module("agent.workflow-agent.agent")
WORKFLOW_TOOLS = _workflow.WORKFLOW_TOOLS
WORKFLOW_SYSTEM_PROMPT = _workflow.SYSTEM_PROMPT

_planning = importlib.import_module("agent.planning-agent.agent")
PLANNING_TOOLS = _planning.PLANNING_TOOLS
PLANNING_SYSTEM_PROMPT = _planning.SYSTEM_PROMPT

_coding = importlib.import_module("agent.coding-agent.agent")
CODING_TOOLS = _coding.CODING_TOOLS
CODING_SYSTEM_PROMPT = _coding.SYSTEM_PROMPT

log = structlog.get_logger()

# NOTE: 以前は langgraph.prebuilt.create_react_agent (内部でさらに1段コンパイル済み
# StateGraphを持つ) をサブエージェントとして使い、外側の create_graph() のノードの
# 中から .stream()/.invoke() していた。しかし外側グラフの実行(Pregel)経由でこの
# 入れ子のグラフを呼び出すと、vLLM側は正常に応答を生成しているにもかかわらず
# 最終メッセージが空になる現象が再現性高く発生した(素のPython関数として直接
# 呼び出した場合は問題なし。エージェントキャッシュ・LLMクライアントキャッシュ・
# config分離のいずれも原因ではなく、ネストしたグラフ実行そのものが原因と判明)。
# そのため、サブエージェントは create_react_agent を使わず、ツールバインディング
# された LLM を手動でループさせる形に変更し、ネストしたグラフ実行を避ける。
_SUBAGENT_CONFIGS = {
    "schema":       (SCHEMA_TOOLS, SCHEMA_SYSTEM_PROMPT),
    "search":       (SEARCH_TOOLS, SEARCH_SYSTEM_PROMPT),
    "registration": (REGISTRATION_TOOLS, REGISTRATION_SYSTEM_PROMPT),
    "governance":   (GOVERNANCE_TOOLS, GOVERNANCE_SYSTEM_PROMPT),
    "validation":   (VALIDATION_TOOLS, VALIDATION_SYSTEM_PROMPT),
    "operations":   (OPERATIONS_TOOLS, OPERATIONS_SYSTEM_PROMPT),
    "workflow":     (WORKFLOW_TOOLS, WORKFLOW_SYSTEM_PROMPT),
    "planning":     (PLANNING_TOOLS, PLANNING_SYSTEM_PROMPT),
    "coding":       (CODING_TOOLS, CODING_SYSTEM_PROMPT),
}


# NOTE: AgentState["messages"] は Annotated[list, operator.add] で
# チェックポインタ経由で会話全体を蓄積し続けるため、長い会話では
# vLLM の max-model-len (8192) を超えて 400 エラーになる。LLM へ渡す
# 直前には必ず直近 N 件(HumanMessageと最終回答のAIMessageのみ。ツール
# 呼び出し過程は _recent_messages 側で除外する)だけに絞ること。
RECENT_MESSAGES_LIMIT = 4

# 過去の「最終回答」自体が大きなMarkdownテーブルであることが多く(一覧系の
# 依頼が中心のため)、ツール呼び出し過程を除いても複数件残すだけで
# 肥大化することが確認された。直近1件以外の過去のAIMessageは参考情報
# として短く切り詰める。
OLD_ANSWER_MAX_CHARS = 150


def _recent_messages(state: AgentState) -> list:
    messages = state["messages"]
    # 過去のターンのツール呼び出し過程(tool_callsを持つAIMessageとその
    # ToolMessage)は、そのターンの回答を生成した時点で役目を終えており、
    # 将来のターンの会話継続には不要なため、履歴からは除外する
    # (1ターンにつき Human, AIMessage(tool_call), ToolMessage, 最終AIMessage の
    # 最大4件が積み上がり、これをそのまま残すとすぐにコンテキストが
    # 肥大化してしまうため)。HumanMessageと最終回答のAIMessageだけを残す。
    filtered = [
        m for m in messages
        if not isinstance(m, ToolMessage) and not (isinstance(m, AIMessage) and getattr(m, "tool_calls", None))
    ]
    recent = filtered[-RECENT_MESSAGES_LIMIT:] if len(filtered) > RECENT_MESSAGES_LIMIT else filtered
    trimmed = []
    for i, m in enumerate(recent):
        is_last = i == len(recent) - 1
        if isinstance(m, AIMessage) and not is_last and len(str(m.content)) > OLD_ANSWER_MAX_CHARS:
            m = AIMessage(content=str(m.content)[:OLD_ANSWER_MAX_CHARS] + "...(省略)")
        trimmed.append(m)
    return trimmed


# NOTE: config["configurable"] 経由で status キューを渡そうとしたが、
# tools/common/status.py 参照。個々のツール実装 (tools/*) からも同じ
# contextvar 経由で細かい進捗を通知できるよう、下位モジュールに定義を移した。
_status_queue_var = status_queue_var

# ツール名 -> 検索中表示用の日本語ラベル (「意図を判定しています」だけでは
# 何をしているか分からないという要望を受け、サブエージェント内のツール
# 呼び出し単位でも status キューへ通知する)
def _tool_status_detail(name: str, args) -> str:
    """状況の通知 (ウィザードのログ) に添える、短い詳細。ファイルのパス、ブランチ名など。
    ファイルの中身 (content)・本文 (body)・トークンなどは、長い・機密を含み得るので、出さない。"""
    if not isinstance(args, dict):
        return ""

    def short(v, n=60) -> str:
        t = " ".join(str(v).split())
        return t if len(t) <= n else t[: n - 1] + "…"

    try:
        if name == "write_file" and args.get("file_path"):
            size = len(str(args.get("content", "")))
            return f" ({short(args['file_path'], 90)}、{size} 文字)"
        keys = {
            "read_file": "file_path", "git_read_file": "file_path", "list_directory": "dir_path",
            "load_feature_spec": "spec_path", "check_spec_coverage": "spec_path",
            "fetch_input_schemas": "properties_path", "check_input_topic_format": "properties_path",
            "git_search_source": "pattern", "search_files": "pattern",
            "git_create_branch": "branch_name", "git_push_branch": "branch",
            "git_commit": "message", "github_create_pull_request": "title",
            "run_maven": "goal", "git_clone_repo": "repo",
        }
        k = keys.get(name)
        if k and args.get(k):
            return f" ({short(args[k])})"
        if name == "github_merge_initial_pull_request" and args.get("number"):
            return f" (#{args['number']})"
    except Exception:  # noqa: BLE001
        pass
    return ""


_TOOL_STATUS_LABELS = {
    "search_data_assets":     "OpenMetadata でデータ資産を検索しています...",
    "get_recent_activity":    "OpenMetadata の最近の更新をクロールしています...",
    "get_my_data_assets":     "OpenMetadata でオーナー別データを検索しています...",
    "get_topic_sample_data":  "Kafkaトピックのサンプルデータを取得しています...",
    "get_database_schema":    "テーブルのスキーマ情報を取得しています...",
    "list_tables":            "テーブル一覧を取得しています...",
    "register_table_metadata": "テーブルメタデータを登録しています...",
    "register_topic_metadata": "Kafkaトピックのメタデータを登録しています...",
    "create_kafka_topic":     "対象サイトの実ブローカーにトピックを作成しています...",
    # delete_kafka_topic はここで一括の初期ラベルを出した後、MM2一時停止/実削除/
    # MM2再開の各段階で tools/kafka/admin_tools.py 側からも push_status() で
    # 細かい進捗を追加通知する(MM2停止 → delete_kafka_topic を実行しています... →
    # MM2再開、の順で表示される)。
    "delete_kafka_topic":     "対象サイトの実ブローカーのトピック削除を準備しています...",
    "update_column_description": "カラムの説明を更新しています...",
    "get_data_lineage":       "データリネージを辿っています...",
    "get_quality_metrics":    "データ品質メトリクスを取得しています...",
    "create_quality_rule":    "データ品質ルールを作成しています...",
    "search_customers":       "顧客情報を検索しています...",
    "search_bom":             "BOM情報を検索しています...",
}


# NOTE: 2026-07-28 16 → 24 に引き上げ。スキーマ探索(GitHubファイル調査)が
# パッケージ構成の推測ミスで何度も404を踏むと、create_kafka_topic まで到達した
# 時点で反復回数を使い切り、register_topic_metadata を一度も呼べずに
# 打ち切られるケースを確認した(reason=max_iterations_exhausted)。
_MAX_TOOL_ITERATIONS = 24


# コーディング担当が、調べるだけの呼び出しを、書く・テストの手を止めて、何十回も続けることがある
# (reward の再生成で、git_search_source を 153 回、255 回と呼び、回数を使い切って、PR まで届かなかった)。
# 連続の上限を超えたら、調べる呼び出しは実行せず、「書いて」と返す。書く・コミット・テスト等で、連続の数は、0 に戻る。
_CODING_READONLY_TOOLS = frozenset({"git_search_source", "search_files", "git_read_file", "read_file", "list_directory"})


def _coding_readonly_limit() -> int:
    try:
        return max(4, int(os.getenv("CODING_MAX_READONLY_STREAK", "14")))
    except ValueError:
        return 14


def _readonly_streak_message(limit: int) -> dict:
    return {
        "success": False,
        "error": (f"調べる呼び出し (検索・読み取り) が、連続で {limit} 回を超えました。これ以上、調べません。"
                  "いま分かっている情報で、write_file で実装を書いてください。"
                  "既存のクラス (例: infrastructure/KafkaService.java の TODO) は、新しいパッケージを作らず、そのファイルを write_file で書き換えます。"
                  "足りない点は、実装のあとの run_maven のエラーで確かめます。"),
    }


def _max_iterations(agent_name: str) -> int:
    """1 ターンで LLM を呼ぶ回数の上限。コーディング担当は、調査・実装・テストで多く使うので、既定 48 (CODING_MAX_TOOL_ITERATIONS)。"""
    if agent_name == "coding":
        try:
            return max(_MAX_TOOL_ITERATIONS, int(os.getenv("CODING_MAX_TOOL_ITERATIONS", "48")))
        except ValueError:
            return 48
    return _MAX_TOOL_ITERATIONS

TRUNCATION_NOTICE = (
    "\n\n⚠️ 応答が長いため、規定回数の自動継続後もまだ途中です。"
    "チャット設定の応答の長さを「中」以上に変更して、もう一度お試しください。"
)

# 応答が max_tokens で切れた場合に自動で「続き」を生成させる最大回数。
# 1回で終わらせず何度でも切り出して結合してほしいという要望に対応する。
_MAX_CONTINUATIONS = 4


def _continue_if_truncated(llm, messages: list, ai_message: AIMessage, status_q=None) -> AIMessage:
    """LLMの応答が max_tokens に達して途中で切れた場合(finish_reason == "length")、
    「続きを出力してください」と自動で追加リクエストし、切れなくなるか
    _MAX_CONTINUATIONS 回に達するまで繰り返して結合する。"""
    full_content = str(ai_message.content)
    working_messages = list(messages) + [ai_message]
    continuations = 0
    while (ai_message.response_metadata or {}).get("finish_reason") == "length" and continuations < _MAX_CONTINUATIONS:
        if status_q:
            status_q.put(f"応答が長いため続きを生成しています... ({continuations + 1}/{_MAX_CONTINUATIONS})")
        working_messages.append(
            HumanMessage(content=(
                "直前のあなたの発言は表の行の途中で切れています。その最後の行を"
                "先頭から書き直し、正しく完成させたうえで、続きの行を同じ表の"
                "フォーマット(| 列 | 列 |)で追加していってください。見出し(###)や"
                "表のヘッダー行・区切り線(| --- | --- |)は再度出力しないこと。"
                "新しい表を始めないこと。"
            ))
        )
        try:
            ai_message = llm.invoke(working_messages)
        except Exception as e:
            # NOTE: このループには元々例外処理が無く、続き生成のこの1呼び出しが
            # コンテキスト長超過で例外を投げると、呼び出し元 _invoke_subagent の
            # ループ外(tryで囲まれていない箇所)から例外が漏れて
            # _invoke_subagent_ensured まで伝播し、それまでに完了していた
            # create_kafka_topic 等の結果が全て失われて汎用エラー文言に
            # 差し替わってしまうことを実際に確認した。ここまでに蓄積した
            # full_content をそのまま返し、続きの生成は諦める。
            log.warning("continuation_failed", error=str(e))
            return AIMessage(content=full_content + TRUNCATION_NOTICE)
        # NOTE: モデルは「切れた最後の行」を先頭から書き直す挙動をするため、
        # こちらの蓄積側でもその未完成な最後の行を切り捨ててから継続分を
        # 連結する(そのまま連結すると同じ行が重複してしまう)。
        prior_lines = full_content.rstrip("\n").split("\n")
        full_content = "\n".join(prior_lines[:-1]) if len(prior_lines) > 1 else ""
        full_content += ("\n" if full_content else "") + str(ai_message.content)
        working_messages.append(ai_message)
        continuations += 1
    if (ai_message.response_metadata or {}).get("finish_reason") == "length":
        full_content += TRUNCATION_NOTICE
    return AIMessage(content=full_content)


_SITE_KEYWORD_TO_FQN_PART = {"Aサイト": "asite", "Bサイト": "bsite", "Cサイト": "csite"}

_NAME_FRAGMENT_RE = re.compile(r"[A-Za-z]{3,}")


def _extract_name_fragment(text: str) -> str:
    """検索クエリ文字列から英字のみの断片を抜き出し、サイト絞り込みと
    組み合わせるための緩いワイルドカードとして使う(例: "Order-in" -> "order")。
    元のクエリを完全に捨てて limit を大きくする方式では、該当サイトの
    全トピックの詳細説明が丸ごとコンテキストに載ってしまいプロンプトが
    肥大化する(実測: 6706トークンまで増加しコンテキスト長超過を誘発)ため、
    可能な限りこちらでトピック名まで絞り込む。"""
    m = _NAME_FRAGMENT_RE.search(text)
    return m.group(0).lower() if m else ""


def _normalize_site_query(tool_name: str, args: dict, user_text: str = "") -> dict:
    """search_data_assets の query に「Aサイト」等の日本語がそのまま
    残っている場合、FQN ワイルドカードクエリに強制的に書き換える。
    プロンプトでの指示だけでは徹底されないことがあり(他サイトの複製先
    説明にも一致してしまい、結果が肥大化してコンテキスト長を超える
    原因になっていた)、確実性のためコード側でも補正する。"""
    if tool_name != "search_data_assets":
        return args
    query = args.get("query", "")
    if "fullyQualifiedName:" in query:
        return args
    for keyword, fqn_part in _SITE_KEYWORD_TO_FQN_PART.items():
        if keyword in query:
            new_args = dict(args)
            new_args["query"] = f"fullyQualifiedName:*{fqn_part}*"
            log.warning("site_query_normalized", original_query=query, new_query=new_args["query"])
            return new_args
    # NOTE: サンプルデータ取得のように「まずトピック名だけで検索して FQN を
    # 特定してから別ツールを呼ぶ」流れでは、モデルが検索クエリ自体には
    # サイト名を含めないことがある(例: ユーザーが「Aサイトの Order-in
    # トピック」と言っても query="Order-in" だけを渡す)。この場合、元の
    # ユーザー発言にサイト指定があれば、そちらを優先してサイト絞り込みの
    # ワイルドカードクエリに書き換える(元のトピック名指定は捨てて良い。
    # asset_type と limit 拡大で該当サイトの全件から選ばせる)。
    for keyword, fqn_part in _SITE_KEYWORD_TO_FQN_PART.items():
        if keyword in user_text:
            fragment = _extract_name_fragment(query)
            new_args = dict(args)
            new_args["query"] = (
                f"fullyQualifiedName:*{fqn_part}*{fragment}*" if fragment
                else f"fullyQualifiedName:*{fqn_part}*"
            )
            if not fragment:
                new_args["limit"] = max(int(args.get("limit", 10)), 20)
            log.warning(
                "site_query_normalized_from_context",
                original_query=query, new_query=new_args["query"], user_text=user_text,
            )
            return new_args
    return args


# NOTE: 実際の外部ブローカーへの書き込みを伴うツールはプロンプト指示だけでは
# 「先に確認を求める」を徹底できない(検証済み: 依頼された直後の1ターン目で
# そのまま実行しようとした)ため、コード側で「直前の会話で既に承認確認を
# 提示済みかどうか」を判定し、未確認ならツール自体を実行させずに確認メッセージ
# だけを返す安全策を設ける。
_CONFIRM_BEFORE_EXECUTE_TOOLS = {"create_kafka_topic", "delete_kafka_topic"}

_CONFIRM_ACTION_LABELS = {
    "create_kafka_topic": "新規作成",
    "delete_kafka_topic": "削除",
}


def _confirmation_pending_message(tool_name: str, tc_args: dict) -> AIMessage:
    topic = tc_args.get("topic_name", "")
    service = tc_args.get("service_name", "")
    action = _CONFIRM_ACTION_LABELS.get(tool_name, "変更")
    return AIMessage(content=(
        f"{service} の実ブローカー上の `{topic}` トピックを{action}します。"
        f"この操作は外部システムへの実際の書き込みを伴うため、承認が必要です。"
        f"よろしければ「承認します」のように返信してください。"
    ))


def _already_confirmed(topic_name: str, prior_messages: list) -> bool:
    if not topic_name:
        return False
    return any(
        isinstance(m, AIMessage) and "承認" in str(m.content) and topic_name in str(m.content)
        for m in prior_messages
    )


# NOTE: RHDH (Developer Hub) の Scaffolder テンプレート (kafka:topic:request
# アクション) 経由のリクエストは、対話的なチャットとは異なり人間がその場で
# 承認メッセージに返信することができない(scaffolderは/api/v1/chatで依頼を
# 送信した後、requires_approval=trueの場合に/api/v1/approveを1回呼ぶだけの
# 一方向フロー)。この経路のリクエストは、開発者がScaffolderテンプレートを
# 実行した時点で既に「対象サイトの実ブローカーにトピックを作成する」意思
# 表示が済んでいるとみなし、_CONFIRM_BEFORE_EXECUTE_TOOLS の確認ゲート自体を
# スキップして自動承認済み扱いにする。buildRequestMessage (RHDHプラグイン側)
# が生成する固定の先頭文言をマーカーとして判定する。
_RHDH_REQUEST_MARKER = "Developer Hub からのトピック作成依頼です。"


def _is_rhdh_request(prior_messages: list) -> bool:
    return any(
        isinstance(m, HumanMessage) and str(m.content).startswith(_RHDH_REQUEST_MARKER)
        for m in prior_messages
    )


def _topic_already_created_on_broker(topic_name: str, service_name: str, prior_messages: list) -> bool:
    for m in prior_messages:
        if isinstance(m, ToolMessage) and m.name == "create_kafka_topic":
            try:
                data = json.loads(m.content)
            except (TypeError, ValueError):
                continue
            if data.get("success") and data.get("topic_name") == topic_name and data.get("service_name") == service_name:
                return True
    return False


def _reminder_topic_metadata_pending(topic_name: str, service_name: str, last_error: str = "") -> HumanMessage:
    error_note = (
        f"直前の register_topic_metadata 呼び出しは次のエラーで失敗しています: "
        f"「{last_error}」。存在しないタグ名を tags 引数に指定していないか確認し、"
        f"ユーザーから明示的に指定されたタグ、または既定のPII検出ルールに該当する"
        f"タグ以外は付与せず(tags は省略するか空にしてよい)、"
        if last_error else ""
    )
    return HumanMessage(content=(
        f"まだ register_topic_metadata が成功していません。`{topic_name}` "
        f"({service_name}) は実ブローカー上には作成済みですが、OpenMetadata に "
        f"登録されるまでこの依頼は完了していません。{error_note}"
        f"続けて register_topic_metadata を呼び出してOpenMetadataにも登録してから、"
        f"完了を報告してください。"
    ))


def _topic_creation_success_report(new_messages: list, topic_name: str, service_name: str) -> str:
    """create_kafka_topic + register_topic_metadata が成功した際の詳細報告を、
    実際のツール戻り値から確定的に組み立てる(要約用の追加LLM呼び出しは
    使わない。理由は呼び出し元コメント参照)。以前は
    「`X` (Y) を作成し、OpenMetadataにも登録しました。」の1文だけを返して
    おり、作成したトピックの詳細(パーティション数・登録した説明文・
    タグ・オーナー・データプロダクト等)が一切分からなかった。"""
    create_result: dict = {}
    register_result: dict = {}
    for m in new_messages:
        if not (isinstance(m, ToolMessage) and isinstance(m.content, str)):
            continue
        try:
            data = json.loads(m.content)
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        if m.name == "create_kafka_topic" and data.get("topic_name") == topic_name:
            create_result = data
        elif m.name == "register_topic_metadata":
            register_result = data

    entity = register_result.get("result") or {}
    description = entity.get("description") or ""
    if len(description) > 200:
        description = description[:200] + "..."
    tags = [t.get("tagFQN") for t in entity.get("tags", []) if t.get("tagFQN")]
    owners = [o.get("name") for o in entity.get("owners", []) if o.get("name")]
    data_products = [dp.get("name") for dp in entity.get("dataProducts", []) if dp.get("name")]
    certification = ((entity.get("certification") or {}).get("tagLabel") or {}).get("tagFQN")
    schema_fields = (entity.get("messageSchema") or {}).get("schemaFields") or []

    lines = ["Kafkaトピック作成依頼の結果", ""]
    lines.append("**作成/登録したリソース:**")
    lines.append(
        f"- Kafkaトピック: `{service_name}` 上の `{topic_name}` "
        f"({'成功' if create_result.get('success') else '不明'})"
    )
    fqn = register_result.get("fqn", f"{service_name}.{topic_name}")
    lines.append(
        f"- OpenMetadata登録: `{fqn}` "
        f"({'成功' if register_result.get('success') else '不明'})"
    )
    if description:
        lines.append(f"  - 説明: {description}")
    lines.append(f"  - タグ: {', '.join(tags) if tags else 'なし'}")
    if owners:
        lines.append(f"  - オーナー: {', '.join(owners)}")
    if data_products:
        lines.append(f"  - データプロダクト: {', '.join(data_products)}")
    if certification:
        lines.append(f"  - 認証: {certification}")
    if schema_fields:
        field_lines = ", ".join(
            f"{f.get('name')}({f.get('dataType', '?')})" for f in schema_fields
        )
        lines.append(f"  - スキーマフィールド: {field_lines}")
    lines.append("")
    lines.append(f"- `create_kafka_topic` の成否: {'成功' if create_result.get('success') else '不明(戻り値が確認できませんでした)'}")
    lines.append(f"- `register_topic_metadata` の成否: {'成功' if register_result.get('success') else '不明(戻り値が確認できませんでした)'}")
    return "\n".join(lines)


def _register_metadata_after_create() -> bool:
    """トピック作成の後に、OpenMetadata へも登録するか。既定は登録しない
    (「Kafka トピック作成依頼では、Kafka トピックを作るだけにして、OpenMetadata には追加しない」)。
    OpenMetadata への登録は、承認フロー (Console) か、ユーザーの明示の依頼で行う。
    従来の動き (作成→登録まで一続き) に戻すときだけ、TOPIC_CREATE_REGISTER_METADATA=true。"""
    return os.getenv("TOPIC_CREATE_REGISTER_METADATA", "false").strip().lower() in ("1", "true", "yes")


def _topic_created_only_report(new_messages: list, topic_name: str, service_name: str) -> str:
    """create_kafka_topic だけが成功した場合の報告を、ツールの戻り値から確定的に組み立てる
    (要約の追加 LLM 呼び出しは使わない)。OpenMetadata には登録していない旨を明記する。"""
    create_result: dict = {}
    for m in new_messages:
        if isinstance(m, ToolMessage) and getattr(m, "name", "") == "create_kafka_topic" and isinstance(m.content, str):
            try:
                data = json.loads(m.content)
            except (TypeError, ValueError):
                continue
            if isinstance(data, dict) and data.get("topic_name") == topic_name:
                create_result = data
    lines = [f"Kafka トピック `{topic_name}` を作成しました。", "",
             f"- 対象: `{service_name or create_result.get('service_name', '')}`"]
    if create_result.get("partitions") is not None:
        lines.append(f"- パーティション数: {create_result.get('partitions')}")
    if create_result.get("replication_factor") is not None:
        lines.append(f"- レプリケーション係数: {create_result.get('replication_factor')}")
    lines.append(f"- `create_kafka_topic` の成否: {'成功' if create_result.get('success', True) else '失敗'}")
    lines += ["", "OpenMetadata には登録していません (トピックの作成だけを行いました)。"
                  "登録が必要なときは、「このトピックを OpenMetadata に登録して」と依頼してください。"]
    return "\n".join(lines)


def _registration_gap_notice(pending: set) -> str:
    topics = "、".join(f"`{name}`({service})" for name, service in pending)
    return (
        f"⚠️ {topics} を実ブローカー上には作成しましたが、OpenMetadataへの"
        f"メタデータ登録 (register_topic_metadata) が完了しませんでした。"
        f"お手数ですが、あらためて「{topics} をOpenMetadataに登録して」の"
        f"ように依頼するか、管理者に報告してください。"
    )


_TOOL_RESULT_STRING_MAX_CHARS = 800


def _truncate_tool_result(result: dict) -> dict:
    """ツールの戻り値(dict)内の文字列フィールドが異常に長い場合(例: Kafka
    ブローカー接続不可時にAdminClientが出す "Connection to node -1 could not
    be established" 警告が数十行繰り返された接続エラー文字列)、そのままLLMに
    渡すと1回のツール結果だけでコンテキスト長の大半を使い切ってしまう
    (実際に、これが原因で最初のLLM判断ターンの時点でコンテキスト長超過に
    なるケースを確認した)。dictの各文字列値を安全な長さに切り詰める。
    ネストしたdict/listの中身までは辿らない(現状のツール戻り値はいずれも
    フラットなdictのため、フラット層だけで十分)。"""
    truncated = {}
    for k, v in result.items():
        if isinstance(v, str) and len(v) > _TOOL_RESULT_STRING_MAX_CHARS:
            truncated[k] = v[:_TOOL_RESULT_STRING_MAX_CHARS] + f"...(切り詰め、元の長さ: {len(v)}文字)"
        else:
            truncated[k] = v
    return truncated


def _finalize_notice(new_messages: list, pending: set, context_length_error: bool = True) -> str:
    """打ち切り通知を組み立てる。register_topic_metadata が未完了のトピックが
    残っている場合はそれを優先して知らせる(そうでないと、コンテキスト長超過
    で打ち切られた際に create_kafka_topic は成功しているのにOpenMetadataへの
    未登録が伝わらないまま「質問の範囲を絞ってください」という一般的な文言に
    埋もれてしまう)。"""
    if pending:
        return _registration_gap_notice(pending)
    return _partial_result_notice(new_messages, context_length_error)


def _inject_missing_topic_creation(tool_calls: list, prior_messages: list) -> list:
    """register_topic_metadata が呼ばれたが、対応する create_kafka_topic が
    まだ成功していない場合、モデルが手順を省略しても実ブローカーへの作成を
    飛ばさないよう、直前に create_kafka_topic 呼び出しを自動的に挿入する。"""
    result = []
    for tc in tool_calls:
        if tc["name"] == "register_topic_metadata":
            topic_name = tc["args"].get("topic_name", "")
            service_name = tc["args"].get("service_name", "")
            if not _topic_already_created_on_broker(topic_name, service_name, prior_messages):
                result.append({
                    "name": "create_kafka_topic",
                    "args": {
                        "topic_name": topic_name,
                        "service_name": service_name,
                        "partitions": tc["args"].get("partitions", 1),
                    },
                    "id": f"{tc['id']}-auto-create",
                    "type": "tool_call",
                })
        result.append(tc)
    return result


# NOTE: 「データ品質を確認して」のようにテーブル名の指定が無い依頼でも、
# モデルはプロンプト指示に反して "orders" 等のテーブルを勝手に推測して
# get_quality_metrics を呼んでしまうことが繰り返し確認された。ユーザーの
# 発言に、要求された table_fqn の実際の識別要素(テーブル名部分)が
# 一切含まれていない場合、これは推測によるでっち上げと判断し、
# get_data_quality_overview への呼び出しに差し替える。
def _redirect_unfounded_quality_lookup(tool_calls: list, user_text: str) -> list:
    result = []
    for tc in tool_calls:
        if tc["name"] == "get_quality_metrics":
            table_fqn = tc["args"].get("table_fqn", "")
            table_name = table_fqn.rsplit(".", 1)[-1].lower()
            if table_name and table_name not in user_text.lower():
                result.append({
                    "name": "get_data_quality_overview",
                    "args": {},
                    "id": tc["id"],
                    "type": "tool_call",
                })
                continue
        result.append(tc)
    return result


_PARTIAL_RESULT_EXCERPT_CHARS = 100


def _partial_result_line(m: ToolMessage) -> str:
    """1件のツール結果を、成功/失敗と短い要約だけの1行に圧縮する。
    以前は結果のJSON全文(最大1500文字)をそのまま並べていたため、この
    通知自体がさらにコンテキストを消費する(あるいは単に読みにくい)問題が
    あった。ユーザーが打ち切り時に必要なのは全データではなく、どこまで
    進んだかの概要で十分。"""
    try:
        data = json.loads(m.content)
    except (TypeError, ValueError, json.JSONDecodeError):
        data = None
    if isinstance(data, dict):
        if data.get("success") is False:
            excerpt = str(data.get("error", ""))[:_PARTIAL_RESULT_EXCERPT_CHARS]
            return f"- `{m.name}`: 失敗({excerpt}{'...' if len(str(data.get('error', ''))) > _PARTIAL_RESULT_EXCERPT_CHARS else ''})"
        return f"- `{m.name}`: 成功"
    return f"- `{m.name}`: 完了"


def _partial_result_notice(new_messages: list, context_length_error: bool = True) -> str:
    """最終応答(自然文でのまとめ)の生成に失敗した際、それまでに実行できていた
    ツールを最小限の一覧で見せる。LLM呼び出しは例外発生時点で1トークンも
    返さない同期API呼び出しのため、「部分的に生成された文章」は存在しない。

    context_length_error=False の場合、原因は実際にはコンテキスト長超過では
    ない(接続エラー等の一時的な障害)。「応答が長すぎる」という誤解を招く
    文言を出すと、利用者は的外れな対処(質問を絞る等)を試みてしまうため、
    原因に応じて文言を分ける。"""
    tool_messages = [m for m in new_messages if isinstance(m, ToolMessage) and getattr(m, "name", None)]
    # GPU を止めた直後は、まとめを作るモデル (Qwen4) 自身が止まる。これはエラーではなく想定どおり。
    # 「一時的なエラー」と出すと、止まったのか分からなくなるので、結果を、そのまま、はっきり伝える。
    for m in tool_messages:
        if m.name == "gpu_down":
            try:
                d = json.loads(m.content)
            except (TypeError, ValueError, json.JSONDecodeError):
                d = None
            if isinstance(d, dict) and d.get("success") is not False and not d.get("error"):
                return ("GPU を停止しました (`gpu_down`: 成功)。モデル (Qwen4) も止まったため、このあとの応答は、"
                        "これで終わりです。AWS のインスタンスが終了するまで、数分かかります。\n"
                        "もう一度使うときは、「GPU を起動して」と送ってください。")
    if context_length_error:
        lines = [
            "⚠️ 応答のまとめ生成中にコンテキスト長の上限を超えたため、最後まで完了できませんでした。",
            "ここまでの実行結果(概要):",
        ]
    else:
        lines = [
            "⚠️ 一時的なエラーが発生したため、応答のまとめ生成を完了できませんでした。",
            "ここまでの実行結果(概要):",
        ]
    lines.extend(_partial_result_line(m) for m in tool_messages)
    if context_length_error:
        lines.append("\n質問の範囲を絞る(例:サイトや資産タイプを指定する)か、もう一度お試しください。")
    else:
        lines.append("\n少し待ってからもう一度お試しください。")
    return "\n".join(lines)


def _compact_budget_chars() -> int:
    """コーディング担当の会話の文字数の上限。既定 100000 文字 (日本語・コードで、約 4 万トークン)。0 で無効。"""
    try:
        return int(os.getenv("CODING_CONTEXT_BUDGET_CHARS", "100000"))
    except ValueError:
        return 100000


_COMPACT_KEEP_RECENT = 12  # 直近のツール結果は、そのまま残す件数


def _message_chars(m) -> int:
    c = getattr(m, "content", "")
    return len(c) if isinstance(c, str) else len(json.dumps(c, ensure_ascii=False, default=str))


def _compact_messages(messages: list, budget_chars: int) -> list:
    """会話の文字数が budget_chars を超えるとき、古いツール結果を、短い印に置き換えた写しを返す
    (元のリストは変えない)。直近 _COMPACT_KEEP_RECENT 件は残す。AIMessage の tool_calls と ToolMessage の
    対応 (tool_call_id) は保つ。コーディング担当が、調査で読んだ内容を積み上げて、文脈長を超えるのを防ぐ。"""
    if budget_chars <= 0 or sum(_message_chars(m) for m in messages) <= budget_chars:
        return messages
    tool_idx = [i for i, m in enumerate(messages) if isinstance(m, ToolMessage)]
    old = set(tool_idx[:-_COMPACT_KEEP_RECENT] if len(tool_idx) > _COMPACT_KEEP_RECENT else [])
    out = list(messages)
    total = sum(_message_chars(m) for m in out)
    for i in sorted(old):
        if total <= budget_chars:
            break
        m = out[i]
        before = _message_chars(m)
        stub = f"(省略: {m.name or 'tool'} の古い結果 {before} 文字。必要なら、もう一度呼んでください)"
        out[i] = ToolMessage(content=stub, tool_call_id=m.tool_call_id, name=m.name)
        total -= before - len(stub)
    return out


def _invoke_tool_safely(tool_fn, name: str, args: dict) -> dict:
    """ツールを呼ぶ。LLM が必須の引数を欠く・型を誤る (pydantic の検証エラー) などで例外になっても、ターン全体を
    落とさず、理由を結果として返して、LLM に呼び直させる (CLAUDE.md: 例外を LLM に渡さない)。"""
    try:
        return tool_fn.invoke(args)
    except Exception as e:  # noqa: BLE001
        detail = " ".join(str(e).split())[:300]
        log.warning("tool_call_invalid", tool=name, arg_names=sorted(args) if isinstance(args, dict) else None, error=detail)
        return {"success": False,
                "error": f"{name} の呼び出しに失敗しました: {detail}。必須の引数をすべて付けて、もう一度呼んでください。"
                         "ファイルの内容 (content) が長いときは、小さいファイルに分けて、1 つずつ書いてください。"}


# 「xxx_yyy を実行します」とだけ書いて、ツールを呼ばなかった返信 (小さいモデルが出す)。
# 履歴に 1 つ残ると、モデルが、その形式をまねして、以後ずっとツールを呼ばなくなる。
_PSEUDO_CALL_RE = re.compile(
    r"少々お待ち|この手順を実行|"
    r"[a-z]+(?:_[a-z0-9]+)+\s*を実行します|ここに.{0,40}(?:挿入|入ります)|結果に基づき"
    r"|[\"']tool_name[\"']\s*:|[\"']params[\"']\s*:\s*\{")   # ツール呼び出しの JSON を、文章として書いただけの返信


# 「〜を調査します。少々お待ちください」と、手順を書いただけで、ツールを呼ばずに終わる返信
_PLAN_ONLY_RE = re.compile(r"少々お待ち|お待ちください|(?:調査|確認|取得|実行|開始)します[。.]?\s*$|この手順を実行|次のステップで|手順で(?:調査|確認|進め)")


def _is_plan_only(text) -> bool:
    return isinstance(text, str) and len(text) < 1500 and bool(_PLAN_ONLY_RE.search(text.strip()))


def _strip_pseudo_tool_replies(messages: list) -> list:
    """履歴から、ツールを呼ばずに「実行します」とだけ書いた短い返信を、取り除く (モデルへ渡す分だけ。保存済みの履歴は変えない)。"""
    def fake(m) -> bool:
        if not isinstance(m, AIMessage) or getattr(m, "tool_calls", None):
            return False
        t = m.content
        return isinstance(t, str) and len(t) < 400 and bool(_PSEUDO_CALL_RE.search(t))
    out = [m for m in messages if not fake(m)]
    if len(out) != len(messages):
        log.warning("pseudo_tool_replies_stripped", removed=len(messages) - len(out))
    return out


def _invoke_subagent(agent_name: str, enable_thinking: bool, max_tokens: int, input_messages: list) -> list:
    """ツールバインディングされたLLMで手動のReActループを回す
    (create_react_agentのネストしたグラフ実行は使わない。理由は _SUBAGENT_CONFIGS
    のコメントを参照)。実際に呼ばれたツール名を status キューへ逐次通知する。"""
    tools, system_prompt = _SUBAGENT_CONFIGS[agent_name]
    tool_map = {t.name: t for t in tools}
    status_q = _status_queue_var.get()
    llm_with_tools = _agent_llm(agent_name, enable_thinking, max_tokens).bind_tools(tools)

    input_messages = _strip_pseudo_tool_replies(list(input_messages))
    messages = [SystemMessage(content=system_prompt)] + list(input_messages)
    new_messages: list = []
    latest_human_text = next(
        (str(m.content) for m in reversed(input_messages) if isinstance(m, HumanMessage)), ""
    )
    # NOTE: create_kafka_topic が成功した後、続けて register_topic_metadata を
    # 呼ぶようプロンプトで明示的に指示していても、モデルがブローカー作成の
    # 成功を見た時点で完了と判断し、後続のOpenMetadata登録を一切呼ばずに
    # ターンを終えてしまうことを実際に確認した(トピックはブローカー上には
    # 作られるが OpenMetadata には一切登録されない)。register_topic_metadata
    # 専用ではなく create_kafka_topic の成功そのものを起点に追跡することで、
    # 通常のチャットフロー・RHDH経由フローの両方に効く。
    topics_awaiting_metadata_registration: set[tuple[str, str]] = set()
    metadata_reminder_sent = False
    plan_nudges = 0
    readonly_streak = 0
    last_registration_error = ""
    for _ in range(_max_iterations(agent_name)):
        try:
            ai_message = llm_with_tools.invoke(
                _compact_messages(messages, _compact_budget_chars()) if agent_name == "coding" else messages
            )
        except ExternalLLMBlocked as e:
            # 外部 LLM に送る内容に秘密情報があった (ADR-0007)。再試行も縮小もせず、理由を返して止める
            log.warning("external_llm_blocked", node=agent_name)
            new_messages.append(AIMessage(content=str(e)))
            return new_messages
        except Exception as e:
            # NOTE: このターンで既にツール呼び出し等が進んでいた場合、コンテキスト長
            # 超過で例外を送出してすべて失うのではなく、まず出力トークン数(max_tokens)
            # をエラーメッセージから算出した安全な値まで縮小して要約の再試行を1回
            # 行う。以前はここで無条件に生JSONダンプへフォールバックしており、
            # 15件程度のツール結果でも要約生成が毎回コンテキスト長超過になる
            # ケース(例:「Aサイトのトピック一覧」)で必ずJSON生データ表示に
            # なってしまっていた。縮小できない、または縮小後も失敗する場合のみ
            # 打ち切り通知付きで返す。まだ一度もツールを呼べていない
            # (new_messages が空)場合は呼び出し元 _invoke_subagent_ensured の
            # 縮小リトライに委ねる。
            if not new_messages:
                raise
            error_str = str(e)
            safe_max = _shrink_max_tokens_for_error(error_str, max_tokens)
            if safe_max is None or safe_max <= 0:
                context_length_error = _is_context_length_error(error_str)
                if topics_awaiting_metadata_registration:
                    log.error(
                        "schema_agent_metadata_registration_skipped",
                        pending=list(topics_awaiting_metadata_registration),
                        reason="context_length_giveup" if context_length_error else "transient_error_giveup",
                    )
                new_messages.append(AIMessage(
                    content=_finalize_notice(
                        new_messages, topics_awaiting_metadata_registration, context_length_error
                    )
                ))
                return new_messages
            log.warning("context_length_retry", node=agent_name, safe_max_tokens=safe_max)
            llm_with_tools = _agent_llm(agent_name, enable_thinking, safe_max).bind_tools(tools)
            try:
                ai_message = llm_with_tools.invoke(messages)
            except Exception as e2:
                context_length_error = _is_context_length_error(str(e2))
                if topics_awaiting_metadata_registration:
                    log.error(
                        "schema_agent_metadata_registration_skipped",
                        pending=list(topics_awaiting_metadata_registration),
                        reason="context_length_retry_failed" if context_length_error else "transient_error_retry_failed",
                    )
                new_messages.append(AIMessage(
                    content=_finalize_notice(
                        new_messages, topics_awaiting_metadata_registration, context_length_error
                    )
                ))
                return new_messages
        _flatten_content(ai_message)
        tool_calls = getattr(ai_message, "tool_calls", None) or []
        if not tool_calls:
            ai_message = _continue_if_truncated(llm_with_tools, messages, ai_message, status_q)
        messages.append(ai_message)
        new_messages.append(ai_message)
        if not tool_calls:
            # まだ 1 つもツールを呼んでいないのに、手順だけ書いて終わろうとしたら、「いま呼んで」と、やり直させる (2 回まで)
            if (plan_nudges < 2 and not any(isinstance(m, ToolMessage) for m in new_messages)
                    and _is_plan_only(ai_message.content)):
                plan_nudges += 1
                log.warning("plan_only_reply_nudged", node=agent_name, n=plan_nudges)
                new_messages.pop()      # 手順だけの返信は、ユーザーには見せない (モデルには、messages に残して、続きを書かせる)
                messages.append(HumanMessage(content=(
                    "手順の説明は不要です。いま、必要なツールを実際に呼んでください。"
                    "ツールの結果が出てから、その結果で、答えてください。")))
                continue
            if topics_awaiting_metadata_registration and not metadata_reminder_sent:
                metadata_reminder_sent = True
                topic_name, service_name = next(iter(topics_awaiting_metadata_registration))
                reminder = _reminder_topic_metadata_pending(topic_name, service_name, last_registration_error)
                messages.append(reminder)
                new_messages.append(reminder)
                continue
            if topics_awaiting_metadata_registration:
                # リマインダーを送っても register_topic_metadata を呼ばなかった場合、
                # ユーザーに「完了しました」と誤って報告しないよう、モデルの自己申告を
                # 明示的な警告メッセージに差し替える。
                log.error(
                    "schema_agent_metadata_registration_skipped",
                    pending=list(topics_awaiting_metadata_registration),
                )
                new_messages.append(AIMessage(
                    content=_registration_gap_notice(topics_awaiting_metadata_registration)
                ))
            break

        tool_calls = _inject_missing_topic_creation(tool_calls, messages[:-1])
        tool_calls = _redirect_unfounded_quality_lookup(tool_calls, latest_human_text)

        pending_tc = next(
            (tc for tc in tool_calls
             if tc["name"] in _CONFIRM_BEFORE_EXECUTE_TOOLS
             and not _already_confirmed(tc["args"].get("topic_name", ""), messages[:-1])
             and not _is_rhdh_request(messages[:-1])),
            None,
        )
        if pending_tc:
            confirm_message = _confirmation_pending_message(pending_tc["name"], pending_tc["args"])
            messages.append(confirm_message)
            new_messages.append(confirm_message)
            # 未確認の書き込みツールはこの応答内では一切実行しない
            # (同じ応答に含まれる他のツール呼び出しも合わせて中断する)。
            break

        broker_creation_failed = False
        just_registered: list[tuple[str, str]] = []
        just_created: list[tuple[str, str]] = []
        for tc in tool_calls:
            if tc["name"] == "register_topic_metadata" and broker_creation_failed:
                # 直前の create_kafka_topic が失敗した場合、実体のないトピックを
                # OpenMetadata にだけ登録してしまわないよう、後続の登録もスキップする。
                result = {"error": "実ブローカーへのトピック作成に失敗したため、メタデータ登録をスキップしました", "success": False}
            else:
                tool_fn = tool_map.get(tc["name"])
                if tool_fn:
                    if status_q:
                        status_q.put(
                            _TOOL_STATUS_LABELS.get(tc["name"], f"{tc['name']} を実行しています...")
                            + _tool_status_detail(tc["name"], tc.get("args"))
                        )
                    tool_args = _normalize_site_query(tc["name"], tc["args"], latest_human_text)
                    _dec = policy.authorize(tc["name"]) if policy.mode() != "off" else policy.Decision()
                    if not _dec.allowed:
                        audit("tool_authz", (policy.actor_var.get() or ("unknown", ()))[0],
                              "denied" if policy.mode() == "enforce" else "flagged",
                              tool=tc["name"], rule=_dec.rule, mode=policy.mode())
                    if not _dec.allowed and policy.mode() == "enforce":
                        # 例外は投げない (CLAUDE.md: ツールのエラーは dict で返す)。モデルには、権限が無いと伝える
                        result = {"error": _dec.reason, "success": False, "denied": True}
                    elif agent_name == "coding" and tc["name"] in _CODING_READONLY_TOOLS:
                        readonly_streak += 1
                        if readonly_streak > _coding_readonly_limit():
                            log.warning("coding_readonly_streak_blocked", tool=tc["name"], streak=readonly_streak)
                            result = _readonly_streak_message(_coding_readonly_limit())
                        else:
                            result = _invoke_tool_safely(tool_fn, tc["name"], tool_args)
                    else:
                        if agent_name == "coding":
                            readonly_streak = 0
                        result = _invoke_tool_safely(tool_fn, tc["name"], tool_args)
                    if tc["name"] == "create_kafka_topic":
                        if result.get("success"):
                            _key = (result.get("topic_name", ""), result.get("service_name", ""))
                            if _register_metadata_after_create():
                                topics_awaiting_metadata_registration.add(_key)
                            else:
                                just_created.append(_key)
                        else:
                            broker_creation_failed = True
                    if tc["name"] == "register_topic_metadata":
                        key = (tc["args"].get("topic_name", ""), tc["args"].get("service_name", ""))
                        # NOTE: 呼び出しさえされれば「登録済み」とみなしていたが、
                        # 実際には register_topic_metadata が失敗する場合がある
                        # (例: LLMが勝手に発明した存在しないタグ名を tags に含めて
                        # 呼び出し、OpenMetadata側で"tag instance for X not found"と
                        # 拒否されるケースを確認した)。この場合モデルが「登録し
                        # 直しました」と自己申告するだけで実際には再登録していない
                        # ことがあったため、成功した場合のみ「登録待ち」を解除する。
                        if result.get("success"):
                            topics_awaiting_metadata_registration.discard(key)
                            just_registered.append(key)
                        else:
                            last_registration_error = result.get("error", "")
                else:
                    result = {"error": f"unknown tool: {tc['name']}", "success": False}
            tool_message = ToolMessage(
                content=json.dumps(_truncate_tool_result(result), ensure_ascii=False),
                tool_call_id=tc["id"],
                name=tc["name"],
            )
            messages.append(tool_message)
            new_messages.append(tool_message)

        if just_created and not just_registered:
            # トピック作成だけを行う (OpenMetadata へは登録しない)。追加の LLM 呼び出しを挟まず、確定的に報告して終える
            topic_name, service_name = just_created[-1]
            new_messages.append(AIMessage(
                content=_topic_created_only_report(new_messages, topic_name, service_name)
            ))
            return new_messages

        if just_registered:
            # NOTE: create_kafka_topic + register_topic_metadata が成功した
            # 直後にさらにLLMを呼んで自然文の「まとめ」を生成させると、それまでの
            # GitHub調査結果等でコンテキストが既に肥大化しており、要約生成自体が
            # コンテキスト長超過で失敗し生JSONダンプになってしまうことを確認した。
            # トピック作成+OpenMetadata登録が完了した時点で結果は自明なため、
            # 追加のLLM呼び出し(要約)を挟まず、ここで確定的な完了メッセージを
            # 返して打ち切る。
            topic_name, service_name = just_registered[-1]
            new_messages.append(AIMessage(
                content=_topic_creation_success_report(new_messages, topic_name, service_name)
            ))
            return new_messages
    else:
        # NOTE: for...else の else は break を経由せずループが規定回数
        # (_MAX_TOOL_ITERATIONS) を使い切った場合にのみ実行される。実際に
        # topic_exists + GitHub調査(タイムアウトを含む)+ create_kafka_topic だけで
        # 反復回数を使い切り、register_topic_metadata を呼ぶ前にループが
        # 終了してしまうケースを確認した。この場合 new_messages の最後は
        # ToolMessage(生のJSON)のままになり、それがそのままユーザーへの
        # 最終回答として表示されてしまっていた(自然文の要約が一切無い)。
        # 未登録のトピックが残っていればその旨を、無ければ通常の打ち切り
        # 通知を、必ず自然文のAIMessageとして追加してから返す。
        if topics_awaiting_metadata_registration:
            log.error(
                "schema_agent_metadata_registration_skipped",
                pending=list(topics_awaiting_metadata_registration),
                reason="max_iterations_exhausted",
            )
            new_messages.append(AIMessage(
                content=_registration_gap_notice(topics_awaiting_metadata_registration)
            ))
        elif not new_messages or not isinstance(new_messages[-1], AIMessage):
            notice = _partial_result_notice(new_messages)
            if agent_name == "coding":
                # 上限は、LLM を呼ぶ回数。文脈長ではない。誤解を招く文言にしない
                notice = ("⚠️ ツールを呼ぶ回数の上限に達したため、このターンは、ここまでです。"
                          "続きは、同じ手順の続きから行います (調べ直さず、書く・テスト・PR へ進んでください)。\n"
                          + notice.split("\n", 1)[-1])
            new_messages.append(AIMessage(content=notice))
    return new_messages


def intent_classifier_node(state: AgentState) -> dict:
    messages = state["messages"]
    last_message = messages[-1]
    text = last_message.content if hasattr(last_message, "content") else str(last_message)
    intent, matched_pattern = classify_intent_detailed(text)

    # NOTE: create_kafka_topic/delete_kafka_topic 等の書き込みツールは、
    # 直前のターンで確認メッセージを返し、ユーザーの次の返信(「承認します」等)
    # を待つ2段階フローになっている。しかしその返信の文面自体は「トピック」
    # 「作成」等のキーワードを含まないことが多く、キーワードベースのルーター
    # では intent=unknown -> search_agent に誤ルーティングされ、schema_agent
    # 側の承認待ち状態に到達できなかった(create_kafka_topic が存在しないと
    # 誤回答する原因になっていた)。
    #
    # 確認メッセージの文面は固定テンプレート(_confirmation_pending_message、
    # "承認が必要です"を含む)経由の場合と、システムプロンプトの指示に従って
    # LLMが自由文で生成する場合の両方があり、後者は文言が一定しない
    # (実際に「よろしいですか？」等、"承認が必要です"を含まない文面で
    # 発生・再現した)。システムプロンプトが唯一保証しているのは応答に
    # 「承認」という語を含めることだけなので、それを判定に使う。
    # 直前のAIメッセージが確認待ちプロンプトであれば、キーワード一致に
    # 関わらず schema_sync に留める。
    #
    # 同様に、ツール実行がタイムアウト等で失敗した直後に「再試行します」の
    # ような短い返信をした場合も、その文面にはキーワードが含まれず
    # 誤ルーティングされる。こちらはLLMが自由文でエラー内容を要約するため
    # 固定文言でのマッチが効かない。直近の会話に create_kafka_topic /
    # delete_kafka_topic の ToolMessage が含まれていれば、そのまま継続中の
    # 操作とみなして schema_sync に留める。
    _WRITE_TOOL_NAMES = {"create_kafka_topic", "delete_kafka_topic"}
    if intent == "unknown" and len(messages) >= 2:
        prev_ai = messages[-2]
        prev_text = prev_ai.content if hasattr(prev_ai, "content") else str(prev_ai)
        recent_write_tool_call = any(
            isinstance(m, ToolMessage) and m.name in _WRITE_TOOL_NAMES
            for m in messages[-6:-1]
        )
        if isinstance(prev_text, str) and "承認" in prev_text:
            # 承認を求めたのは、前のターンの担当 (GPU の確保なら workflow など)。その担当に戻す。
            # schema_sync に固定すると、別の担当の承認の返信が、スキーマ担当に渡ってしまう。
            prev_intent = state.get("intent") or ""
            if prev_intent and prev_intent not in ("unknown", "chitchat"):
                intent = prev_intent
            else:
                intent = "schema_sync"
            matched_pattern = "(pending_approval_continuation)"
        elif recent_write_tool_call:
            intent, matched_pattern = "schema_sync", "(pending_retry_continuation)"
        elif (state.get("intent") == "workflow" and isinstance(text, str) and len(text.strip()) <= 30):
            # 「状況は？」「どうなった？」のような短い続きの質問は、直前の担当 (workflow: GPU の確保など) に戻す。
            # キーワードが無いと unknown になり、ツールを持たない検索担当が、ツールを呼ぶ文面だけを作文していた。
            intent, matched_pattern = "workflow", "(followup_continuation)"

    log.info(
        "intent_classified", intent=intent, matched_pattern=matched_pattern,
        thread_id=state.get("thread_id"),
    )
    return {"intent": intent, "matched_pattern": matched_pattern or ""}


_CONTEXT_LENGTH_RE = re.compile(
    r"maximum context length is (\d+) tokens.*?requested (\d+) tokens \((\d+) in the messages"
)


def _is_context_length_error(error_message: str) -> bool:
    """エラーメッセージが実際にコンテキスト長超過によるものかを判定する。
    _shrink_max_tokens_for_error() は正規表現に一致しない限りNoneを返すが、
    その"一致しない"原因は接続エラー・タイムアウト等の全く無関係な障害でも
    起こり得る(実際に vLLM への一時的な接続断で発生することを確認済み)。
    これを区別せずに「応答が長くなりすぎた」と表示すると、利用者は的外れな
    対処(質問の範囲を絞る等)を試みてしまう。"""
    lowered = error_message.lower()
    return bool(_CONTEXT_LENGTH_RE.search(error_message)) or "context length" in lowered


def _shrink_max_tokens_for_error(error_message: str, requested_max_tokens: int) -> int | None:
    """vLLMの'maximum context length'エラーメッセージから実際のプロンプト
    トークン数を読み取り、上限に収まる安全なmax_tokensを計算する。
    エラー形式が一致しない場合はNoneを返す。"""
    m = _CONTEXT_LENGTH_RE.search(error_message)
    if not m:
        return None
    model_limit, _requested_total, prompt_tokens = (int(g) for g in m.groups())
    # NOTE: マージンを大きく取りすぎると、ツール呼び出し後の大きいプロンプト
    # (既にモデル上限に近い)に対して安全なmax_tokensがマイナスになり、
    # 縮小自体を諦めてしまう(実際に観測済み)。この時点のプロンプトサイズは
    # 確定値であり、これ以上ふくらむのは今回の完了トークン分だけなので、
    # マージンは小さくてよい。フォールバック文言を返すより、たとえ短くても
    # 応答を切り詰めて返す方(truncation notice で利用者に伝わる)を優先し、
    # 諦める閾値も低くする。
    safety_margin = 100
    safe_max = model_limit - prompt_tokens - safety_margin
    if safe_max < 32:
        return None
    return min(safe_max, requested_max_tokens)


def chitchat_node(state: AgentState) -> dict:
    # NOTE: tools を一切バインドしない生の LLM 呼び出しのため、tool_choice="auto" を
    # 指定していても物理的にツール呼び出しが発生しえない (ReAct ループを完全に回避)。
    # 挨拶・雑談は毎回確実に高速応答させるためのショートカット経路。
    log.info("chitchat_invoked", thread_id=state.get("thread_id"))
    enable_thinking = state.get("enable_thinking", False)
    max_tokens = state.get("max_tokens", 1024)
    messages = _recent_messages(state)
    try:
        llm = get_llm(enable_thinking=enable_thinking, max_tokens=max_tokens)
        ai_message = llm.invoke(messages)
        ai_message = _continue_if_truncated(llm, messages, ai_message, _status_queue_var.get())
    except Exception as e:
        error_str = str(e)
        safe_max = _shrink_max_tokens_for_error(error_str, max_tokens)
        if safe_max is None:
            if _is_context_length_error(error_str):
                log.warning("context_length_giveup", node="chitchat", error=error_str)
                ai_message = AIMessage(
                    content="すみません、応答が長くなりすぎたため生成できませんでした。もう一度お試しください。"
                )
            else:
                log.warning("transient_error_giveup", node="chitchat", error=error_str)
                ai_message = AIMessage(
                    content="すみません、一時的なエラーが発生しました。少し待ってからもう一度お試しください。"
                )
        else:
            log.warning("context_length_retry", node="chitchat", safe_max_tokens=safe_max)
            llm = get_llm(enable_thinking=enable_thinking, max_tokens=safe_max)
            ai_message = llm.invoke(messages)
            ai_message = _continue_if_truncated(llm, messages, ai_message, _status_queue_var.get())
    return {
        "messages": [ai_message],
        "active_agent": "chitchat",
        "agent_output": {"messages": [ai_message.content]},
        "token_usage": sum_tokens([ai_message]),
    }


def _invoke_subagent_ensured(
    agent_name: str, enable_thinking: bool, max_tokens: int, input_messages: list
) -> list:
    """サブエージェントを実行し、必ず1件以上の新規メッセージを返す。

    高負荷時に応答生成が空文字を返してくることがあり(例外は発生しない)、その場合は
    同じ入力で再試行する。全て空ならフォールバックのAIMessageを返し、
    呼び出し側の result["messages"][-1] が IndexError にならないようにする。
    また、選択されたmax_tokensが会話履歴と合わせてモデルのコンテキスト長を
    超える場合は、エラーメッセージから安全なmax_tokensを算出して1回だけ
    縮小再試行する。"""
    current_max_tokens = max_tokens
    context_length_issue = False
    for attempt in range(3):
        try:
            new_messages = _invoke_subagent(agent_name, enable_thinking, current_max_tokens, input_messages)
        except Exception as e:
            error_str = str(e)
            safe_max = _shrink_max_tokens_for_error(error_str, current_max_tokens)
            if safe_max is None:
                # NOTE: 縮小してもコンテキスト長に収まらない(メッセージ側だけで
                # 上限に迫っている)場合、以前はここで即座に例外を再送出し、
                # 残りのリトライ回数があってもユーザーに生のAPIエラーが
                # 表示されてしまっていた。ここでは諦めてフォールバック文言を
                # 返す方を優先する。
                # ただしこの分岐は「コンテキスト長エラーの形式に一致しない」
                # 場合すべてに入るため、接続エラー等の全く無関係な障害も
                # 含まれる(実際に発生を確認済み)。原因を区別して以降の
                # メッセージを選ぶ。
                context_length_issue = _is_context_length_error(error_str)
                log.warning(
                    "context_length_giveup" if context_length_issue else "transient_error_giveup",
                    node=agent_name, error=error_str,
                )
                break
            log.warning("context_length_retry", node=agent_name, safe_max_tokens=safe_max)
            current_max_tokens = safe_max
            continue
        if new_messages:
            return new_messages
        log.warning("subagent_empty_reply_retry", attempt=attempt)
    if context_length_issue:
        return [AIMessage(content="すみません、応答が長くなりすぎたため生成できませんでした。質問の範囲を絞る(例:サイトや資産タイプを指定する)か、チャット設定の応答の長さを変更してもう一度お試しください。")]
    return [AIMessage(content="すみません、一時的なエラーにより応答を生成できませんでした。少し待ってからもう一度お試しください。")]


# ツール付きサブエージェント(schema/search/registration)はシステムプロンプト+
# ツールスキーマ+ツール実行結果だけで実測 6000 トークン前後を消費し、8192の
# 上限に対する余地が乏しい。チャット設定で「高」(4096)や「最高」(8192)を
# 選択すると、それだけで即座にコンテキスト長を超えてしまうため、ツール付き
# エージェントに限りユーザー選択値をこの上限でクランプする(雑談(chitchat)は
# ツールスキーマを持たずプロンプトがずっと小さいため対象外)。
_TOOL_AGENT_MAX_TOKENS_CAP = 2048


def _clamp_tool_agent_max_tokens(requested_max_tokens: int, agent_name: str = "") -> int:
    # Coding Agent は、モデルに関わらず、ファイル全体を write_file の引数に書くので、画面の設定とは別の上限を使う。
    # (2048 に絞ると、長いファイルの content が途中で切れ、引数が欠けた呼び出しになる)
    if agent_name == "coding":
        return coding_max_tokens()
    return min(requested_max_tokens, _TOOL_AGENT_MAX_TOKENS_CAP)


def _flatten_content(message) -> None:
    """Claude の応答は、本文がブロックの一覧 (text / tool_use) で返ることがある。以降の処理 (承認の判定、
    表示、ガードレール) は文字列を前提にするので、text だけを連結して文字列にそろえる。
    ツール呼び出しは message.tool_calls に残るので、失われない。"""
    c = getattr(message, "content", None)
    if isinstance(c, list):
        message.content = "".join(
            b if isinstance(b, str) else (b.get("text", "") if isinstance(b, dict) and b.get("type") == "text" else "")
            for b in c
        )


def _llm_role(agent_name: str) -> str:
    """サブエージェントが使うモデルの役割。coding だけが別 (CODING_LLM_PROVIDER で Claude に切り替えられる)。"""
    return "coding" if agent_name == "coding" else "chat"


def _agent_llm(agent_name: str, enable_thinking: bool, max_tokens: int):
    """サブエージェント用の LLM。coding 以外は、従来どおりの呼び方 (role を渡さない) にする。"""
    if _llm_role(agent_name) == "coding":
        return get_llm(enable_thinking=enable_thinking, max_tokens=max_tokens, role="coding")
    return get_llm(enable_thinking=enable_thinking, max_tokens=max_tokens)


_WRITE_TOOL_NAMES_SCHEMA = {"create_kafka_topic", "delete_kafka_topic", "register_datamesh_app", "remove_datamesh_app"}


def schema_agent_node(state: AgentState) -> dict:
    log.info("schema_agent_invoked", thread_id=state.get("thread_id"))
    input_messages = _recent_messages(state)

    # このターンが「承認済みなので実行するはず」のターンかどうかを判定する。
    # 「直近数件のいずれかに"承認"を含む」という緩い判定では、この会話スレッド
    # のように過去に何度も確認プロンプトが出ているケースで、無関係な新規の
    # 削除依頼(まだ一度も確認していない1ターン目)まで誤検知してしまうことを
    # 実際に確認した(過去の"承認"文言が残り続け、正当な初回確認プロンプトの
    # 応答を「実行するはずだったのに実行されなかった」と誤判定し、その結果
    # 差し替えた汎用エラーメッセージが会話履歴を汚染して本来の承認フローまで
    # 壊してしまった)。承認直後のターンだけを厳密に特定するため、位置を固定する:
    # (a) チャットでの「承認します」返信: 末尾がHumanMessage、その直前のAI
    #     メッセージが確認プロンプト(「承認」を含む)
    # (b) ChatUIの承認ボタン経由の再開: 新規ユーザーメッセージが追加されず、
    #     確認プロンプトのAIメッセージがそのまま末尾になる
    def _is_confirm_ai_message(m) -> bool:
        return isinstance(m, AIMessage) and isinstance(m.content, str) and "承認" in m.content

    last_input = input_messages[-1] if input_messages else None
    second_last_input = input_messages[-2] if len(input_messages) >= 2 else None
    prior_ai_pending_approval = (
        (isinstance(last_input, HumanMessage) and _is_confirm_ai_message(second_last_input))
        or _is_confirm_ai_message(last_input)
    )

    new_messages = _invoke_subagent_ensured(
        "schema",
        state.get("enable_thinking", False),
        _clamp_tool_agent_max_tokens(state.get("max_tokens", 1024)),
        input_messages,
    )

    # NOTE: 承認後のターンで、LLMが実際には create_kafka_topic/delete_kafka_topic を
    # 一切呼び出さないまま「削除に成功しました」等の文章を生成してしまう
    # (ツール呼び出しを伴わない完全な作り話)ことを実際に確認した。承認済み
    # ターンであるにも関わらず対応する ToolMessage が new_messages に一つも
    # 無い場合、LLMの自己申告を信用せず明示的なエラーメッセージに差し替える。
    if prior_ai_pending_approval:
        wrote_via_tool = any(
            isinstance(m, ToolMessage) and m.name in _WRITE_TOOL_NAMES_SCHEMA
            for m in new_messages
        )
        if not wrote_via_tool:
            log.error(
                "schema_agent_hallucinated_success",
                thread_id=state.get("thread_id"),
                reply_preview=str(new_messages[-1].content)[:200],
            )
            new_messages = [AIMessage(content=(
                "承認を受け取りましたが、実際のツール呼び出しが行われなかったため、"
                "操作は実行されていません。恐れ入りますが、もう一度削除/作成のご依頼を"
                "最初からやり直してください。"
            ))]

    # 承認フラグの検出（レスポンスに「承認」キーワードが含まれるか）。
    # create_kafka_topic は実際の外部ブローカーへの書き込みを伴うため、
    # registration_agent と同様の human-in-the-loop 経路を通す。
    last_content = new_messages[-1].content
    requires_approval = "承認" in last_content or "confirm" in last_content.lower()

    return {
        "messages": new_messages,
        "active_agent": "schema",
        "requires_approval": requires_approval,
        "approval_action": last_content if requires_approval else "",
        "agent_output": {"messages": [new_messages[-1].content]},
        "token_usage": sum_tokens(new_messages),
    }


def _build_user_context_message(state: AgentState) -> SystemMessage | None:
    user_id = state.get("user_id")
    if not user_id or user_id == "anonymous":
        return None
    # NOTE: Keycloak の "admin" ロールを持つユーザーは、OpenMetadata 側の
    # 実ユーザー名 "admin" のデータオーナーとして扱う (このワークショップ環境の
    # OpenMetadata データは全て "admin" ユーザーが所有者として登録されているため)。
    is_admin = "admin" in (state.get("user_roles") or [])
    owner_name = "admin" if is_admin else user_id
    return SystemMessage(
        content=(
            f"[context] ログイン中のユーザー名: {user_id}"
            f"{' (OpenMetadata 管理者権限あり)' if is_admin else ''}\n"
            f"「マイデータ」「自分のデータ」を尋ねられた場合は "
            f"get_my_data_assets を owner_name=\"{owner_name}\" で呼び出すこと。"
        )
    )


def search_agent_node(state: AgentState) -> dict:
    log.info("search_agent_invoked", thread_id=state.get("thread_id"))
    context_msg = _build_user_context_message(state)
    input_messages = ([context_msg] if context_msg else []) + _recent_messages(state)
    new_messages = _invoke_subagent_ensured(
        "search",
        state.get("enable_thinking", False),
        _clamp_tool_agent_max_tokens(state.get("max_tokens", 1024)),
        input_messages,
    )
    return {
        "messages": new_messages,
        "active_agent": "search",
        "agent_output": {"messages": [new_messages[-1].content]},
        "token_usage": sum_tokens(new_messages),
    }


def registration_agent_node(state: AgentState) -> dict:
    log.info("registration_agent_invoked", thread_id=state.get("thread_id"))
    input_messages = _recent_messages(state)
    output_messages = _invoke_subagent_ensured(
        "registration",
        state.get("enable_thinking", False),
        _clamp_tool_agent_max_tokens(state.get("max_tokens", 1024)),
        input_messages,
    )

    # 承認フラグの検出（レスポンスに「承認」キーワードが含まれるか）
    last_content = output_messages[-1].content
    requires_approval = "承認" in last_content or "confirm" in last_content.lower()

    return {
        "messages": output_messages,
        "active_agent": "registration",
        "requires_approval": requires_approval,
        "approval_action": last_content if requires_approval else "",
        "agent_output": {"messages": [m.content for m in output_messages[-1:]]},
        "token_usage": sum_tokens(output_messages),
    }


def _readonly_agent_node(agent_name: str, state: AgentState) -> dict:
    """変更系ツールを持たない読み取り専用のサブエージェント (governance / operations / validation) の共通ノード。
    承認フロー (human_approval) は通らない。"""
    log.info(f"{agent_name}_agent_invoked", thread_id=state.get("thread_id"))
    input_messages = _recent_messages(state)
    new_messages = _invoke_subagent_ensured(
        agent_name,
        state.get("enable_thinking", False),
        _clamp_tool_agent_max_tokens(state.get("max_tokens", 1024)),
        input_messages,
    )
    return {
        "messages": new_messages,
        "active_agent": agent_name,
        "agent_output": {"messages": [new_messages[-1].content]},
        "token_usage": sum_tokens(new_messages),
    }


def governance_agent_node(state: AgentState) -> dict:
    return _readonly_agent_node("governance", state)


def operations_agent_node(state: AgentState) -> dict:
    return _readonly_agent_node("operations", state)


def validation_agent_node(state: AgentState) -> dict:
    return _readonly_agent_node("validation", state)


_WORKFLOW_WRITE_TOOLS = {"restart_deployment", "scale_deployment", "apply_manifest", "gpu_up", "gpu_extend", "gpu_down"}
_APPROVAL_REPLY_RE = re.compile(r"承認|はい|ok|おk|お願い|進めて|実行|いいよ|了解|[0-9０-９]+(\.[0-9]+)?\s*時間", re.IGNORECASE)


def _is_approval_reply(input_messages: list) -> bool:
    """今回の人の発言が、直前の AI の確認 (「承認」を含む) への返信か。"""
    if len(input_messages) < 2 or not isinstance(input_messages[-1], HumanMessage):
        return False
    # 直前に変更ツールが成功したあとの「了解」などは、承認の返信ではない (同じ操作を、もう一度実行しない)
    if any(isinstance(m, ToolMessage) and m.name in _WORKFLOW_WRITE_TOOLS for m in input_messages[-4:-1]):
        return False
    prev = input_messages[-2]
    prev_text = prev.content if isinstance(prev, AIMessage) else ""
    reply = str(input_messages[-1].content)
    return isinstance(prev_text, str) and "承認" in prev_text and len(reply) <= 80 and bool(_APPROVAL_REPLY_RE.search(reply))


def _ensure_write_tool_called(agent_name: str, state: AgentState, input_messages: list, new_messages: list) -> list:
    """承認の返信の後に、変更ツールが 1 つも呼ばれなかったときは、指示を足して 1 回だけやり直す。
    それでも呼ばれなければ、実行したように見せず、実行されていないと返す (権限チェックは、通常のループの中で行われる)。"""
    def _wrote(msgs):
        return any(isinstance(m, ToolMessage) and m.name in _WORKFLOW_WRITE_TOOLS for m in msgs)

    if _wrote(new_messages):
        return new_messages
    log.warning("approved_turn_without_write_tool", agent=agent_name, thread_id=state.get("thread_id"))
    nudge = HumanMessage(content=(
        "承認済みです。説明や、もう一度の確認は、いりません。直前に確認した操作を、いま、ツールを呼んで実行してください。"
        "(例: GPU の確保なら gpu_up を、hours に数値を指定して呼ぶ。時間を決めていなければ、ユーザーが答えた時間を使う)"))
    retry = _invoke_subagent_ensured(
        agent_name, state.get("enable_thinking", False),
        _clamp_tool_agent_max_tokens(state.get("max_tokens", 1024), agent_name),
        list(input_messages) + list(new_messages) + [nudge],
    )
    if _wrote(retry):
        return list(new_messages) + [nudge] + list(retry)
    log.error("approved_turn_still_without_write_tool", agent=agent_name, thread_id=state.get("thread_id"))
    return [AIMessage(content=(
        "承認を受け取りましたが、実際のツール呼び出しが行われなかったため、操作は実行されていません。"
        "お手数ですが、操作と数値 (例: 「GPU を 8 時間確保して」) を 1 つの文で、もう一度送ってください。"))]


_FAKE_EXEC_RE = re.compile(r"(gpu_up|gpu_extend|gpu_down|restart_deployment|scale_deployment|apply_manifest)\s*\(")


def _drop_fake_execution_claim(state: AgentState, new_messages: list) -> list:
    """変更ツールを「実行した」と書いているのに、実際には 1 つも呼んでいない返信を、差し替える。
    (会話の履歴にある昔の返信の形式を、モデルがまねして、作り話を返すことがある。承認を求める文面は、対象外)"""
    last = new_messages[-1]
    text = last.content if isinstance(last, AIMessage) else ""
    if not isinstance(text, str) or "承認" in text or not _FAKE_EXEC_RE.search(text):
        return new_messages
    if any(isinstance(m, ToolMessage) and m.name in _WORKFLOW_WRITE_TOOLS for m in new_messages):
        return new_messages
    log.error("workflow_fake_execution_claim", thread_id=state.get("thread_id"), reply_preview=text[:200])
    return list(new_messages[:-1]) + [AIMessage(content=(
        "この返信は、ツールを実際には呼ばずに「実行した」と書いていたので、取り消しました。何も実行されていません。"
        "状態は「GPU の状況は?」で確認できます。操作は、「GPU を 8 時間確保して」のように、もう一度送ってください。"
        "古い返信の形式に引きずられることがあるので、「＋ 新しい会話」から始めると確実です。"))]


# GPU の状態を尋ねる質問は、LLM (小さなチャットモデル) に答えさせない。LLM は gpu_status を呼ばずに、
# 起動中・課金中などの、作り話を返すことがあったため (2026-12-19)。gpu_status の結果を、そのまま返す。
_GPU_WORD_RE = re.compile(r"gpu|gup|qwen4|g6e|p4d", re.IGNORECASE)
# 操作の依頼 (確保して・止めて 等)。「起動してる?」のような状態の質問は、含めない。
_GPU_ACTION_RE = re.compile(
    r"(確保|起動|停止|解放|延長|増や|止め|落と|開始|終了|切っ)"
    r"(して(?!る|い|ま[すせ]ん)|しろ|したい|してくれ|してほしい|してください|下さい|お願い|する(?!の)|します)")
_GPU_STATUS_RE = re.compile(
    r"状況|状態|取得できた|確保できた|確保されて|確保してる|確保済|確保中|空いて|どう|起動して(い)?る|動いて|"
    r"使える|いつまで|期限|残り|ステータス|status|課金|稼働|起動中|止まって|止まってる")


def _is_gpu_status_question(input_messages: list) -> bool:
    """今回の人の発言が、GPU の状態を尋ねるだけの質問か (操作の依頼を含まない)。"""
    if not input_messages or not isinstance(input_messages[-1], HumanMessage):
        return False
    text = str(input_messages[-1].content or "")
    if len(text) > 120 or not _GPU_WORD_RE.search(text):
        return False
    if _GPU_ACTION_RE.search(text):
        return False
    return bool(_GPU_STATUS_RE.search(text))


def _gpu_status_answer() -> str:
    """gpu_status の結果を、決まった文面にする (LLM は通さない)。"""
    from tools.gpu import gpu_status
    try:
        r = gpu_status.invoke({})
    except Exception as e:  # noqa: BLE001
        return f"GPU の状態を取得できませんでした: {e}"
    if not r.get("success"):
        return f"GPU の状態を取得できませんでした: {r.get('error')}"
    lines = ["GPU の状態 (ツール `gpu_status` の結果):", f"- {r.get('message')}"]
    for a in r.get("active") or []:
        lines.append(f"  - {a.get('machineset')}: {a.get('instanceType')}、希望 {a.get('replicas')} 台 / 稼働 {a.get('ready')} 台、"
                     f"所有者 {a.get('owner') or '-'}、自動停止の期限 {a.get('expiresAt') or '-'}")
    llm = r.get("coding_llm") or {}
    lines.append(f"- Qwen4 (Coding Agent の LLM): {llm.get('message') or llm.get('state') or '不明'}")
    return "\n".join(lines)


def _approval_agent_node(agent_name: str, state: AgentState) -> dict:
    """変更系ツールを持ち、承認 (Human-in-the-Loop) を要するサブエージェント (workflow / planning / coding) の共通ノード。

    応答に「承認」という語が含まれる場合は確認待ちとして human_approval へ遷移する
    (registration / schema と同じ方式)。承認後は同じノードに戻って実行する。"""
    log.info(f"{agent_name}_agent_invoked", thread_id=state.get("thread_id"))
    input_messages = _recent_messages(state)
    if agent_name == "workflow" and _is_gpu_status_question(input_messages):
        log.info("gpu_status_answered_directly", thread_id=state.get("thread_id"))
        answer = _gpu_status_answer()
        return {
            "messages": [AIMessage(content=answer)],
            "active_agent": agent_name,
            "requires_approval": False,
            "approval_action": "",
            "agent_output": {"messages": [answer]},
            "token_usage": 0,
        }
    new_messages = _invoke_subagent_ensured(
        agent_name,
        state.get("enable_thinking", False),
        _clamp_tool_agent_max_tokens(state.get("max_tokens", 1024), agent_name),
        input_messages,
    )
    approved_turn = agent_name == "workflow" and _is_approval_reply(input_messages)
    if approved_turn:
        new_messages = _ensure_write_tool_called(agent_name, state, input_messages, new_messages)
    if agent_name == "workflow":
        new_messages = _drop_fake_execution_claim(state, new_messages)
    last_content = new_messages[-1].content
    requires_approval = ("承認" in last_content or "confirm" in last_content.lower()) and not approved_turn
    return {
        "messages": new_messages,
        "active_agent": agent_name,
        "requires_approval": requires_approval,
        "approval_action": last_content if requires_approval else "",
        "agent_output": {"messages": [last_content]},
        "token_usage": sum_tokens(new_messages),
    }


def workflow_agent_node(state: AgentState) -> dict:
    return _approval_agent_node("workflow", state)


def planning_agent_node(state: AgentState) -> dict:
    return _approval_agent_node("planning", state)


def coding_agent_node(state: AgentState) -> dict:
    # ウィザードからの実装依頼は、固定手順のパイプラインで実行する (モデルに、手順の管理を任せない)
    last_human = next((m for m in reversed(state.get("messages") or []) if isinstance(m, HumanMessage)), None)
    if last_human is not None and isinstance(last_human.content, str):
        from agent.orchestrator import coding_pipeline
        reply = coding_pipeline.run_if_wizard_request(last_human.content)
        if reply is not None:
            return {
                "messages": [AIMessage(content=reply)],
                "active_agent": "coding",
                "requires_approval": False,
                "approval_action": "",
                "agent_output": {"messages": [reply]},
                "token_usage": 0,
            }
    return _approval_agent_node("coding", state)


def human_approval_node(state: AgentState) -> dict:
    # NOTE: 実際の一時停止は create_graph() の interrupt_before=["human_approval"]
    # が担う(承認待ちの間、このノードは実行されない)。/api/v1/approve からの
    # 再開 (_graph.invoke(None, config)) で初めてこのノード本体が実行されるため、
    # ここで再度 NodeInterrupt を送出すると再開のたびに再中断してしまい、
    # invoke() が END まで到達せず None を返す原因になっていた(承認後に
    # "approve request failed: 500" となるバグ)。承認済みなのでそのまま完了させる。
    log.info("approval_granted", thread_id=state.get("thread_id"))
    # NOTE: ChatUIの承認ボタン経由の再開では、チャットで「承認します」と
    # 返信する経路と違って新規のHumanMessageが一切追加されない。そのため
    # schema_agent_node/registration_agent_node に戻った際、LLMからは
    # 「直前のメッセージが自分自身(確認プロンプト)のまま」に見え、実行すべき
    # 指示が無いと判断して確認プロンプトを再度繰り返すだけになり、ツールが
    # 一切呼ばれない不具合を実際に確認した。チャット返信の経路と同じ「明確な
    # 承認の指示」をLLMに与えるため、合成のHumanMessageを追加する。
    return {
        "requires_approval": False,
        "messages": [HumanMessage(content="承認します。実行してください。")],
    }


def _check_approval(state: AgentState) -> str:
    if state.get("requires_approval"):
        return "needs_approval"
    return "done"


def _route_after_approval(state: AgentState) -> str:
    # NOTE: human_approval は schema_agent/registration_agent のどちらから
    # 遷移してきたかに関わらず同じノードを共有しているため、承認後は
    # active_agent (承認待ちを要求した側のエージェント) に戻す必要がある。
    # 以前は無条件で END に遷移していたため、ChatUI の「承認」ボタン経由
    # (POST /api/v1/approve -> _graph.invoke(None, config) での再開)では
    # human_approval を通過して即 END に到達するだけで、確認待ちだった
    # create_kafka_topic 等のツール呼び出しが実行されないまま完了扱いに
    # なるバグがあった(チャットで直接「承認します」と返信した場合は毎回
    # 新規にグラフが最初から実行され schema_agent_node が再度呼ばれるため
    # 気づかれにくかった)。
    active = state.get("active_agent")
    if active in ("registration", "workflow", "planning", "coding"):
        return f"{active}_agent"
    return "schema_agent"


def create_graph(checkpointer=None) -> object:
    graph = StateGraph(AgentState)

    graph.add_node("intent_classifier", intent_classifier_node)
    graph.add_node("chitchat", chitchat_node)
    graph.add_node("schema_agent", schema_agent_node)
    graph.add_node("search_agent", search_agent_node)
    graph.add_node("registration_agent", registration_agent_node)
    graph.add_node("governance_agent", governance_agent_node)
    graph.add_node("validation_agent", validation_agent_node)
    graph.add_node("operations_agent", operations_agent_node)
    graph.add_node("workflow_agent", workflow_agent_node)
    graph.add_node("planning_agent", planning_agent_node)
    graph.add_node("coding_agent", coding_agent_node)
    graph.add_node("human_approval", human_approval_node)

    graph.set_entry_point("intent_classifier")

    graph.add_conditional_edges(
        "intent_classifier",
        route_to_agent,
        {
            "chitchat":     "chitchat",
            "schema":       "schema_agent",
            "search":       "search_agent",
            "registration": "registration_agent",
            "governance":   "governance_agent",
            "validation":   "validation_agent",
            "operations":   "operations_agent",
            "workflow":     "workflow_agent",
            "planning":     "planning_agent",
            "coding":       "coding_agent",
        },
    )

    graph.add_edge("chitchat", END)
    graph.add_edge("search_agent", END)
    graph.add_edge("governance_agent", END)
    graph.add_edge("validation_agent", END)
    graph.add_edge("operations_agent", END)

    graph.add_conditional_edges(
        "schema_agent",
        _check_approval,
        {
            "done":          END,
            "needs_approval": "human_approval",
        },
    )

    graph.add_conditional_edges(
        "registration_agent",
        _check_approval,
        {
            "done":          END,
            "needs_approval": "human_approval",
        },
    )

    for _name in ("workflow_agent", "planning_agent", "coding_agent"):
        graph.add_conditional_edges(
            _name,
            _check_approval,
            {
                "done":           END,
                "needs_approval": "human_approval",
            },
        )

    graph.add_conditional_edges(
        "human_approval",
        _route_after_approval,
        {
            "schema_agent":       "schema_agent",
            "registration_agent": "registration_agent",
            "workflow_agent":     "workflow_agent",
            "planning_agent":     "planning_agent",
            "coding_agent":       "coding_agent",
        },
    )

    if checkpointer:
        checkpointer.setup()
        return graph.compile(checkpointer=checkpointer, interrupt_before=["human_approval"])

    return graph.compile()
