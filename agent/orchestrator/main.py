import asyncio
import json
import os
import queue
import time
import uuid
from contextlib import ExitStack, asynccontextmanager

import structlog
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from agent.orchestrator.approval import approval_reply
from langchain_core.messages import HumanMessage
from langgraph.checkpoint.postgres import PostgresSaver
from pydantic import BaseModel

load_dotenv()

from agent.common.llm import DEFAULT_MAX_TOKENS_LEVEL, MAX_TOKENS_LEVELS
from agent.orchestrator import guardrails
from agent.orchestrator.audit import AuditToolCallback, audit, client_ip, describe_text, load_from_file as audit_load, recent as audit_recent
from agent.orchestrator import limits, policy, telemetry
from agent.orchestrator.graph import _status_queue_var, create_graph
from agent.orchestrator.notifications import (
    get_bridge as get_notification_bridge,
)
from agent.orchestrator.scheduled_tasks import (
    get_bridge as get_scheduled_task_bridge,
)
from tools.common.history_store import get_history_store
from tools.common.settings_store import get_settings_store

log = structlog.get_logger()

_MAX_TOKENS_SETTINGS_KEYS = {
    "low": "max_tokens_level_low",
    "medium": "max_tokens_level_medium",
    "high": "max_tokens_level_high",
    "max": "max_tokens_level_max",
}


def _current_max_tokens_levels() -> dict:
    """設定画面から変更された値があればそれを使い、無ければ既定値を使う。"""
    store = get_settings_store()
    levels = dict(MAX_TOKENS_LEVELS)
    if store:
        for level, key in _MAX_TOKENS_SETTINGS_KEYS.items():
            value = store.get(key)
            if value is not None:
                levels[level] = int(value)
    return levels

_graph = None
_checkpointer_stack = ExitStack()


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _graph
    log.info("telemetry", enabled=telemetry.init())
    log.info("tool_policy_loaded", saved=_load_saved_policy())
    log.info("limits_loaded", saved=_load_saved_limits())
    log.info("audit_restored", entries=audit_load())    # AUDIT_LOG_FILE があれば直近分を読み戻す
    log.info("initializing_graph")

    checkpointer = None
    db_url = os.environ.get("AGENT_DB_URL")
    if db_url:
        # PostgresSaver.from_conn_string はコンテキストマネージャなので
        # アプリのライフスパンに合わせて ExitStack でコネクションを保持する
        # Pod起動直後は DNS/ネットワークがまだ安定していないことがあるためリトライする
        last_error = None
        for attempt in range(30):
            try:
                checkpointer = _checkpointer_stack.enter_context(
                    PostgresSaver.from_conn_string(db_url)
                )
                last_error = None
                break
            except Exception as e:
                last_error = e
                log.warning("db_connect_retry", attempt=attempt, error=str(e))
                await asyncio.sleep(5)
        if last_error:
            raise last_error

    _graph = create_graph(checkpointer=checkpointer)
    log.info("graph_initialized")

    get_notification_bridge().start(asyncio.get_event_loop())
    get_scheduled_task_bridge().start(asyncio.get_event_loop())

    yield
    get_notification_bridge().stop()
    get_scheduled_task_bridge().stop()
    _checkpointer_stack.close()


app = FastAPI(
    title="AI Agent Orchestrator",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=os.getenv("CORS_ORIGINS", "*").split(","),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class ChatRequest(BaseModel):
    message: str
    thread_id: str = ""
    user_id: str = "anonymous"
    user_roles: list[str] = ["viewer"]
    # チャット画面の設定ボタンから毎回選べるLLM設定
    enable_thinking: bool = False
    max_tokens_level: str = DEFAULT_MAX_TOKENS_LEVEL


# ---- 認証 (Keycloak の署名付き JWT を検証する) ----
# AUTH_ENFORCE=true で、状態を変える API を「検証済みトークン + 必要ロール」に限定する。
# false の間は検証結果を警告ログに残すだけで通す(Keycloak ログインへ切り替える移行期間用)。
_JWKS_CLIENT = None


def _jwks_client():
    global _JWKS_CLIENT
    if _JWKS_CLIENT is None:
        import ssl

        import jwt

        issuer = os.getenv("OIDC_ISSUER", "").rstrip("/")
        url = os.getenv("OIDC_JWKS_URL") or f"{issuer}/protocol/openid-connect/certs"
        ctx = ssl.create_default_context()
        if os.getenv("OIDC_TLS_VERIFY", "true").lower() == "false":   # 内部 Keycloak は自己署名のため
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        _JWKS_CLIENT = jwt.PyJWKClient(url, cache_keys=True, lifespan=3600, ssl_context=ctx)
    return _JWKS_CLIENT


def _verified_claims(request: Request) -> dict | None:
    """署名・有効期限・発行者・クライアントを検証して claims を返す。検証できなければ None。"""
    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        return None
    token = auth.split(" ", 1)[1]
    try:
        import jwt

        issuer = os.getenv("OIDC_ISSUER", "").rstrip("/")
        if not issuer:
            return None
        key = _jwks_client().get_signing_key_from_jwt(token).key
        claims = jwt.decode(token, key, algorithms=["RS256"], issuer=issuer, options={"verify_aud": False})
        allowed = [c for c in os.getenv("OIDC_ALLOWED_CLIENTS", "datamesh-console,chat-ui").split(",") if c]
        # サービス間の呼び出し (Developer Hub のスキャフォルダなど。client credentials のサービスアカウント)。
        # マニフェスト側の OIDC_ALLOWED_CLIENTS (ArgoCD 管理) を変えずに許可できるよう、別の変数・既定値で持つ。
        if allowed:
            allowed += [c for c in os.getenv("OIDC_SERVICE_CLIENTS", "rhdh-scaffolder").split(",") if c]
        if allowed and claims.get("azp") not in allowed:
            return None
        return claims
    except Exception as e:  # noqa: BLE001
        log.warning("token_verification_failed", error=str(e)[:120])
        return None


def require_user(request: Request, roles: set[str] | None = None) -> str:
    """呼び出したユーザー名を返す。AUTH_ENFORCE=true なら未認証は 401、ロール不足は 403。"""
    enforce = os.getenv("AUTH_ENFORCE", "false").lower() == "true"
    claims = _verified_claims(request)
    if claims is None:
        if enforce:
            audit("auth_denied", "anonymous", "denied", reason="unauthenticated", status=401,
                  method=request.method, path=request.url.path, ip=client_ip(request))
            raise HTTPException(status_code=401, detail="authentication required")
        log.warning("auth_not_enforced_unauthenticated", path=request.url.path)
        return "anonymous"
    user = claims.get("preferred_username") or claims.get("sub", "unknown")
    have = set(claims.get("realm_access", {}).get("roles", []))
    if roles and not (roles & have):
        if enforce:
            audit("auth_denied", user, "denied", reason="insufficient_role", status=403, need=sorted(roles),
                  method=request.method, path=request.url.path, ip=client_ip(request))
            raise HTTPException(status_code=403, detail="insufficient role")
        log.warning("auth_not_enforced_missing_role", user=user, need=sorted(roles), path=request.url.path)
    return user


_APPROVER_ROLES = set(filter(None, os.getenv("APPROVER_ROLES", "admin").split(",")))


class ChatResponse(BaseModel):
    thread_id: str
    reply: str
    intent: str
    active_agent: str
    requires_approval: bool = False
    approval_action: str = ""
    token_usage: int = 0


class ApprovalRequest(BaseModel):
    thread_id: str
    approved: bool
    user_id: str = "anonymous"


@app.get("/api/v1/model")
def active_model():
    """Chat が実際に使っているモデル名(画面の「利用モデル」表示用)。
    ConfigMap の固定値ではなく、いま有効な設定(LLM_CHAT_MODEL、無ければ VLLM_MODEL)を返す。"""
    from agent.common.llm import active_chat_model
    return {"chat": active_chat_model(),
            "analysis": os.getenv("LLM_ANALYSIS_MODEL") or os.getenv("VLLM_DEPLOYMENT", "")}


@app.get("/api/v1/llm/coding/status")
def coding_llm_status(request: Request):
    """Coding Agent の Qwen4 (GPU) の状態。ready / starting / failed / stopped。ログイン済みなら誰でも読める。"""
    require_user(request)
    from agent.orchestrator import coding_gpu
    return coding_gpu.status()


class CodingLlmUp(BaseModel):
    hours: float | None = None


@app.post("/api/v1/llm/coding/up")
def coding_llm_up(request: Request, body: CodingLlmUp | None = None):
    """Qwen4 の起動を要求する (既に使える、または起動中なら何もしない)。確保は非同期で、状態は /status で見る。
    放置すると課金が続くため、起動した分は、期限 (既定 4 時間、最大 12 時間) で自動的に停止する。"""
    user = require_user(request)
    from agent.orchestrator import coding_gpu
    res = coding_gpu.request_up(body.hours if body else None)
    audit("coding_llm_up", user, res.get("state", ""), path=request.url.path)
    return res


@app.get("/api/v1/audit")
def audit_log(request: Request, limit: int = 100, actor: str = "", event: str = "", outcome: str = ""):
    """直近の監査ログ (新しい順)。admin のみ。メモリ上の直近分なので、再起動で消える。
    恒久的な記録は、標準出力の `AUDIT {...}` 行 (ログ基盤) または AUDIT_LOG_FILE を使う。"""
    me = require_user(request, _APPROVER_ROLES)
    audit("audit_read", me, "ok", filter={"actor": actor, "event": event, "outcome": outcome}, ip=client_ip(request))
    return {"items": audit_recent(limit, actor, event, outcome)}


@app.get("/api/v1/metrics")
def metrics_text(request: Request):
    """監査イベントの件数 (Prometheus 形式)。admin のみ。"""
    from fastapi.responses import PlainTextResponse
    require_user(request, _APPROVER_ROLES)
    txt = telemetry.prometheus_text()
    if txt is None:
        raise HTTPException(503, "メトリクスは無効です (opentelemetry-exporter-prometheus が未導入、または TELEMETRY=off)")
    return PlainTextResponse(txt, media_type="text/plain; version=0.0.4")


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/health/ready")
def ready():
    if _graph is None:
        raise HTTPException(503, "Graph not initialized")
    return {"status": "ready"}


# ノード名 -> 検索中表示用の日本語ラベル
_NODE_STATUS_LABELS = {
    "chitchat":           "応答を生成しています...",
    "schema_agent":       "スキーマ情報を検索しています...",
    "search_agent":       "データ資産を検索しています...",
    "registration_agent": "登録処理を実行しています...",
    "governance_agent":   "規約・ポリシーを検査しています...",
    "validation_agent":   "実環境の動作を検証しています...",
    "operations_agent":   "稼働状態を確認しています...",
    "workflow_agent":     "手順を確認・実行しています...",
    "planning_agent":     "仕様のドラフトを作成しています...",
    "coding_agent":       "仕様とコードを確認しています...",
    "human_approval":     "承認を待っています...",
}

# intent_classifier の判定結果 -> 表示用の日本語ラベル。
# classify_intent はキーワード正規表現による瞬時の判定のため、
# 「意図を判定しています...」という固定文言のままだと何も進んでいないように
# 見えてしまう。判定が完了した時点で実際に何と判定されたかを示す。
_INTENT_LABELS = {
    "chitchat":        "雑談",
    "schema_sync":     "スキーマ同期",
    "metadata_search": "メタデータ検索",
    "metadata_update": "メタデータ更新",
    "data_register":   "データ登録",
    "data_search":     "データ検索",
    "data_update":      "データ更新",
    "lineage_check":   "データリネージ確認",
    "validation":      "受け入れ検証",
    "operations":      "稼働状態の確認",
    "governance":     "ガバナンス検査",
    "workflow":        "ワークフロー実行",
    "planning":        "仕様のドラフト作成",
    "coding":          "コーディング",
    "unknown":         "判定不能(検索エージェントへフォールバック)",
}


def _invoke_graph(req: ChatRequest, thread_id: str, config: dict, status_q: queue.Queue) -> dict:
    final_state: dict = {}
    # NOTE: invoke() ではなく stream(stream_mode="updates") を使い、ノードが
    # 完了するたびに status_q へ通知する (3秒以上かかる場合に何を検索中か
    # フロントエンドへ表示するため)。実行は一度きりで、副作用が重複することはない。
    # status_queue は config["configurable"] 経由で渡そうとしたが、
    # PostgresSaver チェックポインタがそれ以外のキーを除去してしまうため、
    # contextvars 経由でサブエージェントのノード関数に渡す (この関数は
    # run_in_executor の同一ワーカースレッド内で最後まで実行されるため、
    # スレッドをまたがず伝播できる)。
    _status_queue_var.set(status_q)
    policy.set_actor(req.user_id, req.user_roles)
    max_tokens_levels = _current_max_tokens_levels()
    max_tokens = max_tokens_levels.get(req.max_tokens_level, max_tokens_levels[DEFAULT_MAX_TOKENS_LEVEL])
    for chunk in _graph.stream(
        {
            "messages": [HumanMessage(content=req.message)],
            "thread_id": thread_id,
            "user_id": req.user_id,
            "user_roles": req.user_roles,
            "enable_thinking": req.enable_thinking,
            "max_tokens": max_tokens,
        },
        config=config,
        stream_mode="updates",
    ):
        for node_name, node_output in chunk.items():
            if node_name == "intent_classifier" and isinstance(node_output, dict):
                intent = node_output.get("intent", "unknown")
                label = _INTENT_LABELS.get(intent, intent)
                matched_pattern = node_output.get("matched_pattern") or ""
                if matched_pattern:
                    # 正規表現をそのまま出すと読みにくいので簡易的に整形する
                    readable = matched_pattern.replace(".*", "…").strip("^$")
                    status_q.put(f"「{label}」と判定しました(「{readable}」に一致)。処理を開始します...")
                else:
                    status_q.put(f"「{label}」と判定しました。処理を開始します...")
            else:
                status_q.put(_NODE_STATUS_LABELS.get(node_name, f"{node_name} を実行しています..."))
            if isinstance(node_output, dict):
                final_state.update(node_output)
    return final_state


@app.post("/api/v1/chat")
async def chat(req: ChatRequest, request: Request):
    thread_id = req.thread_id or str(uuid.uuid4())
    # 認証必須 (AUTH_ENFORCE=true で未認証は 401)。本人情報は検証済みトークンから決め、
    # リクエスト本文の user_id / user_roles は信用しない (なりすまし・ロール詐称の防止)。
    require_user(request)
    claims = _verified_claims(request)
    if claims:
        req.user_id = claims.get("preferred_username") or claims.get("sub", "unknown")
        req.user_roles = claims.get("realm_access", {}).get("roles", [])
    else:  # AUTH_ENFORCE=false の移行期間のみ: 最低権限で扱う
        req.user_id = "anonymous"
        req.user_roles = ["viewer"]
    config = {
        "configurable": {
            "thread_id": thread_id,
        },
        "recursion_limit": 15,
        # ツール呼び出しを監査する (サブエージェントのツールにも伝播する)
        "callbacks": [AuditToolCallback(req.user_id, thread_id, list(req.user_roles))],
    }

    log.info("chat_request", thread_id=thread_id, user=req.user_id)
    _t_chat = time.monotonic()
    audit("chat_request", req.user_id, "ok", thread_id=thread_id, roles=list(req.user_roles),
          message=describe_text(req.message), level=req.max_tokens_level, thinking=req.enable_thinking,
          ip=client_ip(request))

    gv = guardrails.check_input(req.message)
    if gv.findings:
        audit("guardrail_input", req.user_id, "blocked" if gv.blocked else "flagged", thread_id=thread_id,
              findings=gv.findings, mode=guardrails.mode())
    if gv.blocked:
        async def _blocked():
            yield f"data: {json.dumps({'error': gv.reason, 'thread_id': thread_id, 'guardrail': True})}\n\n"
        return StreamingResponse(_blocked(), media_type="text/event-stream")

    lv = limits.acquire(req.user_id, req.user_roles)
    if lv.code:   # 上限を超えた (enforce: 拒否 / monitor: 通すが記録)
        audit("rate_limited", req.user_id, "blocked" if not lv.allowed else "flagged", thread_id=thread_id,
              limit=lv.code, ip=client_ip(request), mode=limits.mode())
    if not lv.allowed:
        async def _limited():
            yield f"data: {json.dumps({'error': lv.reason, 'thread_id': thread_id, 'rate_limited': True, 'retry_after': lv.retry_after})}\n\n"
        return StreamingResponse(_limited(), media_type="text/event-stream", headers={"Retry-After": str(lv.retry_after)})

    async def event_generator():
        try:
            async for chunk in _event_generator_inner():
                yield chunk
        finally:
            limits.release(req.user_id)

    async def _event_generator_inner():
        loop = asyncio.get_event_loop()
        status_q: queue.Queue = queue.Queue()
        future = loop.run_in_executor(None, _invoke_graph, req, thread_id, config, status_q)
        # CPU推論は数十秒かかることがあるため、手前のロードバランサの
        # アイドルタイムアウト(接続に一定時間データが流れないと切断される)に
        # 引っかからないよう、完了まで定期的にコメント行を流し続ける。
        # NOTE: sleep(15) を直接ループ条件のポーリング間隔にすると、実際の
        # 処理が数秒で終わっても次のポーリングまで最大15秒待たされてしまう
        # (chitchat 等の高速応答でも常に15秒かかる不具合の原因だった)。
        # ポーリング自体は短い間隔で行い、キープアライブ行の送出だけを
        # 15秒間隔に間引く。
        KEEPALIVE_INTERVAL = 15
        POLL_INTERVAL = 0.5
        STATUS_DISPLAY_THRESHOLD = 3.0
        elapsed_since_keepalive = 0.0
        elapsed_total = 0.0
        while not future.done():
            await asyncio.sleep(POLL_INTERVAL)
            elapsed_since_keepalive += POLL_INTERVAL
            elapsed_total += POLL_INTERVAL
            if elapsed_since_keepalive >= KEEPALIVE_INTERVAL:
                yield ": keep-alive\n\n"
                elapsed_since_keepalive = 0.0

            # 3秒以上かかっている場合のみ、現在何を実行中か通知する
            if elapsed_total >= STATUS_DISPLAY_THRESHOLD:
                latest_status = None
                while not status_q.empty():
                    latest_status = status_q.get_nowait()
                if latest_status:
                    yield f"data: {json.dumps({'status': latest_status, 'thread_id': thread_id})}\n\n"

        try:
            result = future.result()
        except Exception as e:
            log.error("chat_failed", error=str(e), thread_id=thread_id)
            audit("chat_response", req.user_id, "error", thread_id=thread_id, error=str(e),
                  ms=int((time.monotonic() - _t_chat) * 1000))
            yield f"data: {json.dumps({'error': f'エージェント実行エラー: {e}', 'thread_id': thread_id})}\n\n"
            return

        messages = result.get("messages") or []
        if not messages:
            log.error("chat_empty_result", thread_id=thread_id)
            audit("chat_response", req.user_id, "error", thread_id=thread_id, error="empty result",
                  ms=int((time.monotonic() - _t_chat) * 1000))
            yield f"data: {json.dumps({'error': 'エージェント実行エラー: 応答を生成できませんでした', 'thread_id': thread_id})}\n\n"
            return
        last_message = messages[-1]
        reply = last_message.content if hasattr(last_message, "content") else str(last_message)
        if isinstance(reply, str):
            reply, ov = guardrails.redact_output(reply)
            if ov.findings:
                audit("guardrail_output", req.user_id, "redacted" if guardrails.mode() == "enforce" else "flagged",
                      thread_id=thread_id, findings=ov.findings, mode=guardrails.mode())

        limits.add_tokens(req.user_id, int(result.get("token_usage", 0) or 0))
        audit("chat_response", req.user_id, "ok", thread_id=thread_id, intent=result.get("intent", "unknown"),
              agent=result.get("active_agent", ""), requires_approval=result.get("requires_approval", False),
              approval_action=result.get("approval_action", ""), tokens=result.get("token_usage", 0),
              reply=describe_text(reply), ms=int((time.monotonic() - _t_chat) * 1000))

        history_store = get_history_store()
        if history_store and req.user_id:
            history_store.log_turn(thread_id, req.user_id, "user", req.message)
            history_store.log_turn(thread_id, req.user_id, "assistant", reply)

        payload = ChatResponse(
            thread_id=thread_id,
            reply=reply,
            intent=result.get("intent", "unknown"),
            active_agent=result.get("active_agent", ""),
            requires_approval=result.get("requires_approval", False),
            approval_action=result.get("approval_action", ""),
            token_usage=result.get("token_usage", 0),
        ).dict()
        yield f"data: {json.dumps(payload)}\n\n"

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@app.post("/api/v1/approve")
def approve(req: ApprovalRequest, request: Request):
    actor = require_user(request, _APPROVER_ROLES)
    audit("approval", actor, "ok", thread_id=req.thread_id, decision="approve" if req.approved else "reject",
          ip=client_ip(request))
    if not req.approved:
        return {"thread_id": req.thread_id, "status": "rejected"}

    config = {"configurable": {"thread_id": req.thread_id},
              "callbacks": [AuditToolCallback(actor, req.thread_id)]}
    log.info("approval_received", thread_id=req.thread_id, user=actor)
    _cl = _verified_claims(request) or {}
    policy.set_actor(actor, _cl.get("realm_access", {}).get("roles", []))

    try:
        result = _graph.invoke(None, config=config)
        fallback = None
        if not isinstance(result, dict) or not result.get("messages"):
            fallback = _graph.get_state(config).values      # None や messages 無しのときは、保存済みの状態を見る
        reply, needs_approval = approval_reply(result, fallback)
        # 承認のあとに、さらに承認が必要な操作が続くことがある (clone → 変更 → push → PR → マージ など)。
        # 呼び出し側 (Developer Hub のウィザード) が、承認を繰り返すかを判断できるように返す。
        return {"thread_id": req.thread_id, "status": "approved", "reply": reply,
                "requires_approval": needs_approval}
    except Exception as e:
        log.error("approval_resume_failed", error=str(e))
        raise HTTPException(500, f"承認後の実行エラー: {e!s}")


@app.get("/api/v1/notifications/recent")
def notifications_recent(request: Request):
    require_user(request)
    return {"notifications": get_notification_bridge().recent()}


@app.get("/api/v1/notifications/stream")
async def notifications_stream(request: Request):
    require_user(request)
    bridge = get_notification_bridge()
    queue = bridge.subscribe()

    async def event_generator():
        try:
            # 接続直後は既知の直近通知をまとめて送る
            for item in bridge.recent():
                yield f"data: {json.dumps(item)}\n\n"
            while True:
                item = await queue.get()
                yield f"data: {json.dumps(item)}\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            bridge.unsubscribe(queue)

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@app.get("/api/v1/scheduled-tasks/recent")
def scheduled_tasks_recent(request: Request):
    require_user(request)
    return {"tasks": get_scheduled_task_bridge().recent()}


class ScheduledTaskReport(BaseModel):
    task_name: str
    fqn: str = "(全体)"
    status: str = "ok"
    message: str


@app.post("/api/v1/scheduled-tasks/report")
def scheduled_tasks_report(req: ScheduledTaskReport, request: Request):
    """datamesh-watcher など外部の定期実行の結果を履歴パネルに載せる。
    DATAMESH_CONSOLE_TOKEN と一致する X-Console-Token が必要。"""
    expected = os.getenv("DATAMESH_CONSOLE_TOKEN", "")
    if not expected or request.headers.get("X-Console-Token") != expected:
        audit("auth_denied", "service", "denied", reason="bad_service_token", status=403,
              method=request.method, path=request.url.path, ip=client_ip(request))
        raise HTTPException(status_code=403, detail="forbidden")
    audit("scheduled_task_report", "service", "ok", task=req.task_name, fqn=req.fqn, status=req.status, ip=client_ip(request))
    status = req.status if req.status in ("ok", "changed", "error") else "ok"
    return get_scheduled_task_bridge().report(req.task_name, req.fqn, status, req.message[:1000])


def _console_call(method: str, path: str, headers: dict | None = None, **kw):
    """Datamesh Console の API を呼ぶ(承認待ち提案の一覧・承認・却下用)。"""
    import httpx

    base = os.getenv("DATAMESH_CONSOLE_URL", "http://datamesh-console.datamesh-console.svc.cluster.local:8080").rstrip("/")
    try:
        r = httpx.request(method, base + path, headers={"X-Console-Token": os.getenv("DATAMESH_CONSOLE_TOKEN", ""), **(headers or {})}, timeout=60, **kw)
        return r.status_code, r.json()
    except Exception as e:  # noqa: BLE001
        return 502, {"ok": False, "error": f"Datamesh Console に接続できません: {e}"}


@app.get("/api/v1/proposals")
def list_open_proposals(request: Request):
    require_user(request)
    """承認待ち(open)の提案。Chatbot の「承認待ち」パネルが表示する。"""
    code, body = _console_call("GET", "/api/proposals")
    if code >= 400:
        raise HTTPException(status_code=code, detail=body.get("error", "error"))
    keep = ("id", "kind", "site", "key", "title", "detail", "action")
    return {"proposals": [{k: p.get(k) for k in keep} for p in body.get("proposals", []) if p.get("status") == "open"]}


def _register_topic_everywhere(site: str, topic: str) -> dict:
    """承認されたトピックを OpenMetadata と Datamesh Console に登録する。
    Developer Hub は Console のカタログ(catalog/dataproducts.yaml)を取り込むため、Console 登録で反映される。"""
    from tools.openmetadata.schema_tools import register_topic_metadata

    site = site.upper()
    service = f"external-shop-cluster-kafka-{site.lower()}site:9094"
    bridge = get_scheduled_task_bridge()
    description, note = bridge._enrich_topic_description(topic)
    out = {"topic": topic, "site": site, "openmetadata": None, "console": None}

    om = register_topic_metadata.invoke({"topic_name": topic, "service_name": service, "description": description})
    out["openmetadata"] = {"ok": bool(om.get("success")), "error": om.get("error")}
    code, body = _console_call("POST", "/api/topics", json={"site": site, "name": topic, "description": description})
    out["console"] = {"ok": code < 400, "error": None if code < 400 else body.get("error")}
    out["ok"] = out["openmetadata"]["ok"] and out["console"]["ok"]
    return out


def _unregister_topic_everywhere(site: str, topic: str) -> dict:
    """ブローカーから消えたトピックの登録を OpenMetadata と Console から外す。
    OpenMetadata は論理削除(hardDelete=false)なので、必要なら OpenMetadata 側で復元できる。
    Developer Hub は Console のカタログを取り込むため、Console から外せば次回の取り込みで消える。"""
    import httpx
    from urllib.parse import quote

    site = site.upper()
    fqn = f"external-shop-cluster-kafka-{site.lower()}site:9094.{topic}"
    out = {"topic": topic, "site": site, "openmetadata": None, "console": None}
    base = os.getenv("OPENMETADATA_HOST", "").rstrip("/")
    h = {"Authorization": "Bearer " + os.getenv("OPENMETADATA_JWT_TOKEN", "")}
    try:
        r = httpx.get(f"{base}/v1/topics/name/{quote(fqn, safe=':')}", headers=h, timeout=20)
        if r.status_code == 404:
            out["openmetadata"] = {"ok": True, "error": None, "note": "未登録"}
        elif r.status_code >= 400:
            out["openmetadata"] = {"ok": False, "error": f"HTTP {r.status_code}"}
        else:
            d = httpx.delete(f"{base}/v1/topics/{r.json()['id']}", params={"hardDelete": "false"}, headers=h, timeout=20)
            out["openmetadata"] = {"ok": d.status_code < 400, "error": None if d.status_code < 400 else f"HTTP {d.status_code}"}
    except Exception as e:  # noqa: BLE001
        out["openmetadata"] = {"ok": False, "error": str(e)[:120]}
    code, body = _console_call("DELETE", f"/api/topics/{site}/{quote(topic, safe='')}")
    ok = code < 400 or code == 404   # 台帳に無い場合も成功扱い
    out["console"] = {"ok": ok, "error": None if ok else body.get("error")}
    out["ok"] = out["openmetadata"]["ok"] and out["console"]["ok"]
    return out


@app.post("/api/v1/topics/unregister")
def unregister_topic(req: dict, request: Request):
    import re

    actor = require_user(request, _APPROVER_ROLES)

    site, topic = str(req.get("site", "")).upper(), str(req.get("topic", ""))
    if site not in ("A", "B", "C") or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,200}", topic):
        raise HTTPException(status_code=400, detail="invalid request")
    res = _unregister_topic_everywhere(site, topic)
    log.warning("topic_unregistered", actor=actor, site=site, topic=topic, ok=res.get("ok"))
    audit("topic_unregister", actor, "ok" if res.get("ok") else "error", site=site, topic=topic, ip=client_ip(request))
    _report_topic_registration(res, removed=True, actor=actor)
    return res


@app.post("/api/v1/topics/register")
def register_topic(req: dict, request: Request):
    """承認済みトピックの登録(OpenMetadata / Console / Developer Hub)。承認ボタンと、承認済み分の再登録に使う。"""
    import re

    actor = require_user(request, _APPROVER_ROLES)

    site, topic = str(req.get("site", "")).upper(), str(req.get("topic", ""))
    if site not in ("A", "B", "C") or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,200}", topic):
        raise HTTPException(status_code=400, detail="invalid request")
    res = _register_topic_everywhere(site, topic)
    log.warning("topic_registered", actor=actor, site=site, topic=topic, ok=res.get("ok"))
    audit("topic_register", actor, "ok" if res.get("ok") else "error", site=site, topic=topic, ip=client_ip(request))
    _report_topic_registration(res, actor=actor)
    return res


def _report_topic_registration(res: dict, removed: bool = False, actor: str = "") -> None:
    def mark(x):
        return "成功" if x and x["ok"] else f"失敗({(x or {}).get('error')})"
    try:
        get_scheduled_task_bridge().report(
            "topic_registration", f"{res['site']}サイト/{res['topic']}",
            "changed" if res.get("ok") else "error",
            f"トピック {res['topic']} ({res['site']}サイト) の登録を{'削除' if removed else '追加'}: OpenMetadata {mark(res['openmetadata'])} / "
            f"Datamesh Console・Developer Hub {mark(res['console'])}"
            + (f" (操作: {actor})" if actor else ""),
        )
    except Exception:  # noqa: BLE001
        pass


@app.post("/api/v1/proposals/{proposal_id}/{decision}")
def decide_proposal(proposal_id: str, decision: str, request: Request):
    """Chatbot 上のボタン操作による承認/却下。ユーザーの検証だけ行い、承認の本体(トピック登録など)は
    提案を持つ Datamesh Console に任せる(Console の画面から承認しても同じ処理になるよう、一本化している)。
    ユーザーのトークンは Console にそのまま渡す。"""
    import re

    actor = require_user(request, _APPROVER_ROLES)
    if decision not in ("approve", "reject") or not re.fullmatch(r"[0-9a-f]{12}", proposal_id):
        raise HTTPException(status_code=400, detail="invalid request")
    log.warning("proposal_decision", actor=actor, proposal_id=proposal_id, decision=decision)

    fwd = {"X-Actor": actor}
    if request.headers.get("authorization"):
        fwd["Authorization"] = request.headers["authorization"]
    code, body = _console_call("POST", f"/api/proposals/{proposal_id}/{decision}", headers=fwd, json={})
    audit("proposal_decision", actor, "ok" if code < 400 else "error", proposal_id=proposal_id, decision=decision,
          status=code, error=(body.get("error") if code >= 400 else None), ip=client_ip(request))
    if code >= 400:
        raise HTTPException(status_code=code, detail=body.get("error", "error"))
    if not body.get("registration"):    # 登録を伴う承認は、登録側(topics/register)が履歴を残している
        try:
            get_scheduled_task_bridge().report(
                "proposal_decision", proposal_id, "ok",
                f"提案 {proposal_id} を{'承認' if decision == 'approve' else '却下'}しました (操作: {actor})",
            )
        except Exception:  # noqa: BLE001
            pass
    return body


class ScheduledTaskSettings(BaseModel):
    enabled: bool | None = None
    interval_seconds: int | None = None
    backoff_failure_threshold: int | None = None
    backoff_interval_seconds: int | None = None


@app.get("/api/v1/settings/scheduled-task")
def get_scheduled_task_settings():
    return get_scheduled_task_bridge().get_settings()


@app.put("/api/v1/settings/scheduled-task")
def update_scheduled_task_settings(req: ScheduledTaskSettings, request: Request):
    actor = require_user(request, _APPROVER_ROLES)
    audit("settings_update", actor, "ok", target="scheduled-task", values=req.dict(), ip=client_ip(request))
    return get_scheduled_task_bridge().update_settings(
        enabled=req.enabled,
        interval_seconds=req.interval_seconds,
        backoff_failure_threshold=req.backoff_failure_threshold,
        backoff_interval_seconds=req.backoff_interval_seconds,
    )


_POLICY_KEY = "tool_policy"
_LIMITS_KEY = "limits_config"


def _load_saved_policy() -> bool:
    """設定画面で保存したポリシーがあれば、読み込む (壊れていれば、既定に戻す)。"""
    try:
        store = get_settings_store()
        raw = store.get(_POLICY_KEY) if store else None
        if raw:
            policy.set_override(policy.validate(json.loads(raw)))
            return True
    except Exception as e:  # noqa: BLE001
        log.warning("tool_policy_load_failed", error=str(e)[:120])
    policy.set_override(None)
    return False


def _known_tools() -> list[str]:
    from agent.orchestrator.graph import _SUBAGENT_CONFIGS
    names = {t.name for tools, _ in _SUBAGENT_CONFIGS.values() for t in tools}
    p = policy.load_policy()
    for key in ("admin_only", "deny"):
        names.update(x for x in p.get(key, []) if "*" not in x and "?" not in x)
    names.update(k for k in (p.get("allow_roles") or {}) if "*" not in k and "?" not in k)
    return sorted(names)


def _policy_view() -> dict:
    p = policy.load_policy()
    tools = []
    for n in _known_tools():
        rule, roles = policy.rule_of(n, p)
        tools.append({"name": n, "rule": rule, "roles": roles})
    return {"mode": policy.mode(), "tools": tools, "saved": policy._override is not None}


def _load_saved_limits() -> bool:
    try:
        store = get_settings_store()
        raw = store.get(_LIMITS_KEY) if store else None
        if raw:
            limits.set_override(limits.validate(json.loads(raw)))
            return True
    except Exception as e:  # noqa: BLE001
        log.warning("limits_load_failed", error=str(e)[:120])
    limits.set_override(None)
    return False


class LimitsSettings(BaseModel):
    mode: str | None = None
    req_per_min: int | None = None
    concurrent: int | None = None
    tokens_per_day: int | None = None
    admin_exempt: bool | None = None
    reset: bool = False


@app.get("/api/v1/settings/limits")
def get_limits_settings(request: Request):
    """レート・コスト制限の現在値。admin のみ。"""
    require_user(request, _APPROVER_ROLES)
    return limits.current()


@app.put("/api/v1/settings/limits")
def update_limits_settings(req: LimitsSettings, request: Request):
    actor = require_user(request, _APPROVER_ROLES)
    store = get_settings_store()
    before = limits.current()
    try:
        if req.reset:
            if store:
                store.set(_LIMITS_KEY, "")
            limits.set_override(None)
        else:
            merged = {k: v for k, v in before.items() if k != "saved"}
            merged.update(req.dict(exclude_none=True, exclude={"reset"}))
            new = limits.validate(merged)
            if store:
                store.set(_LIMITS_KEY, json.dumps(new))
            limits.set_override(new)
    except ValueError as e:
        audit("settings_update", actor, "error", target="limits", error=str(e), ip=client_ip(request))
        raise HTTPException(400, str(e))
    after = limits.current()
    audit("settings_update", actor, "ok", target="limits", ip=client_ip(request),
          changed={k: {"from": before[k], "to": after[k]} for k in after if k != "saved" and before[k] != after[k]})
    if store is None:
        after["warning"] = "DB が無いため、再起動すると元に戻ります"
    return after


class ToolRule(BaseModel):
    rule: str = "all"
    roles: list[str] = []


class PolicySettings(BaseModel):
    mode: str | None = None
    tools: dict[str, ToolRule] | None = None
    reset: bool = False


@app.get("/api/v1/settings/policy")
def get_policy_settings(request: Request):
    """ツール実行の認可ポリシー (どのツールを、だれが実行できるか)。admin のみ。"""
    require_user(request, _APPROVER_ROLES)
    return _policy_view()


@app.put("/api/v1/settings/policy")
def update_policy_settings(req: PolicySettings, request: Request):
    actor = require_user(request, _APPROVER_ROLES)
    store = get_settings_store()
    before = _policy_view()
    try:
        if req.reset:
            if store:
                store.set(_POLICY_KEY, "")
            policy.set_override(None)
        else:
            tools = {k: {"rule": v.rule, "roles": v.roles} for k, v in (req.tools or {}).items()} if req.tools is not None \
                else {t["name"]: {"rule": t["rule"], "roles": t["roles"]} for t in before["tools"]}
            new = policy.from_tools(tools, req.mode or policy.mode())
            if store:
                store.set(_POLICY_KEY, json.dumps(new, ensure_ascii=False))
            policy.set_override(new)
    except ValueError as e:
        audit("settings_update", actor, "error", target="policy", error=str(e), ip=client_ip(request))
        raise HTTPException(400, str(e))
    after = _policy_view()
    changed = {t["name"]: {"from": b["rule"], "to": t["rule"]}
               for t, b in zip(after["tools"], before["tools"]) if (t["rule"], t["roles"]) != (b["rule"], b["roles"])} \
        if [t["name"] for t in after["tools"]] == [t["name"] for t in before["tools"]] else {"*": "reset or tool list changed"}
    audit("settings_update", actor, "ok", target="policy", mode=after["mode"], changed=changed, ip=client_ip(request))
    if store is None:
        after["warning"] = "DB が無いため、再起動すると元に戻ります"
    return after


class MaxTokensSettings(BaseModel):
    low: int | None = None
    medium: int | None = None
    high: int | None = None
    max: int | None = None


@app.get("/api/v1/settings/max-tokens")
def get_max_tokens_settings():
    return _current_max_tokens_levels()


@app.put("/api/v1/settings/max-tokens")
def update_max_tokens_settings(req: MaxTokensSettings, request: Request):
    actor = require_user(request, _APPROVER_ROLES)
    store = get_settings_store()
    updates = req.dict(exclude_none=True)   # pydantic v1 (requirements は 1.10.17)
    audit("settings_update", actor, "ok", target="max-tokens", values=updates, ip=client_ip(request))
    if store:
        for level, value in updates.items():
            store.set(_MAX_TOKENS_SETTINGS_KEYS[level], str(value))
    return _current_max_tokens_levels()


@app.get("/api/v1/scheduled-tasks/stream")
async def scheduled_tasks_stream(request: Request):
    require_user(request)
    bridge = get_scheduled_task_bridge()
    queue = bridge.subscribe()

    async def event_generator():
        try:
            for item in bridge.recent():
                yield f"data: {json.dumps(item)}\n\n"
            while True:
                item = await queue.get()
                yield f"data: {json.dumps(item)}\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            bridge.unsubscribe(queue)

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@app.websocket("/ws/chat")
async def websocket_chat(ws: WebSocket):
    # 以前は認証なしで、本文の user_id / user_roles を信用していた (なりすまし・ロール詐称が可能)。
    # /api/v1/chat と同じく、検証済みのトークン (Authorization ヘッダー、または ?token=) だけから本人を決める。
    token = ws.query_params.get("token", "")
    hdr = ws.headers.get("authorization", "") or (f"Bearer {token}" if token else "")

    class _Req:  # _verified_claims は request.headers だけを使う
        headers = {"authorization": hdr}

    claims = _verified_claims(_Req())  # type: ignore[arg-type]
    enforce = os.getenv("AUTH_ENFORCE", "false").lower() == "true"
    if claims is None and enforce:
        audit("auth_denied", "anonymous", "denied", reason="unauthenticated", status=401, method="WS",
              path="/ws/chat", ip=(ws.client.host if ws.client else ""))
        await ws.close(code=1008)
        return
    user = (claims.get("preferred_username") or claims.get("sub", "unknown")) if claims else "anonymous"
    roles = claims.get("realm_access", {}).get("roles", []) if claims else ["viewer"]
    await ws.accept()
    thread_id = str(uuid.uuid4())
    log.info("websocket_connected", thread_id=thread_id, user=user)
    audit("websocket_connect", user, "ok", thread_id=thread_id, roles=roles)

    try:
        while True:
            data = await ws.receive_json()
            message = data.get("message", "")
            if not message:
                continue

            gv = guardrails.check_input(message)
            if gv.findings:
                audit("guardrail_input", user, "blocked" if gv.blocked else "flagged", thread_id=thread_id,
                      findings=gv.findings, mode=guardrails.mode(), via="websocket")
            if gv.blocked:
                await ws.send_json({"error": gv.reason, "thread_id": thread_id, "guardrail": True})
                continue
            lv = limits.acquire(user, roles)
            if lv.code:
                audit("rate_limited", user, "blocked" if not lv.allowed else "flagged", thread_id=thread_id,
                      limit=lv.code, mode=limits.mode(), via="websocket")
            if not lv.allowed:
                await ws.send_json({"error": lv.reason, "thread_id": thread_id, "rate_limited": True,
                                    "retry_after": lv.retry_after})
                continue
            config = {"configurable": {"thread_id": thread_id}, "recursion_limit": 15,
                      "callbacks": [AuditToolCallback(user, thread_id, list(roles))]}
            audit("chat_request", user, "ok", thread_id=thread_id, roles=list(roles),
                  message=describe_text(message), via="websocket")

            try:
                policy.set_actor(user, roles)
                result = _graph.invoke(
                    {
                        "messages": [HumanMessage(content=message)],
                        "thread_id": thread_id,
                        "user_id": user,
                        "user_roles": roles,
                    },
                    config=config,
                )
                last = result["messages"][-1]
                _txt = last.content if hasattr(last, "content") else str(last)
                if isinstance(_txt, str):
                    _txt, ov = guardrails.redact_output(_txt)
                    if ov.findings:
                        audit("guardrail_output", user, "redacted" if guardrails.mode() == "enforce" else "flagged",
                              thread_id=thread_id, findings=ov.findings, mode=guardrails.mode(), via="websocket")
                limits.add_tokens(user, int(result.get("token_usage", 0) or 0))
                audit("chat_response", user, "ok", thread_id=thread_id, intent=result.get("intent", "unknown"),
                      requires_approval=result.get("requires_approval", False), via="websocket")
                await ws.send_json({
                    "thread_id": thread_id,
                    "reply": _txt,
                    "intent": result.get("intent", "unknown"),
                    "requires_approval": result.get("requires_approval", False),
                })
            except Exception as e:
                audit("chat_response", user, "error", thread_id=thread_id, error=str(e), via="websocket")
                await ws.send_json({"error": str(e), "thread_id": thread_id})
            finally:
                limits.release(user)

    except WebSocketDisconnect:
        log.info("websocket_disconnected", thread_id=thread_id)
