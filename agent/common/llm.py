import os
import time
import urllib.request

from langchain_core.messages import BaseMessage
from langchain_openai import ChatOpenAI

# vLLM 起動時の --max-model-len。入力(システムプロンプト+会話履歴+ツール結果)
# と出力(max_tokens)の合計がこれを超えると 400 エラーになるか、応答生成の
# 余地が無くなって空応答/ツール結果そのままの表示に陥る。
# 常設の小型モデル(Gemma 4 E2B, llama.cpp -c 16384)に合わせて環境変数で変えられるようにする。
MODEL_MAX_LEN = int(os.getenv("LLM_MAX_LEN", "24576"))

# 入力側に最低限確保しておく余白。システムプロンプト単体で数百トークン、
# ツール結果を含む会話履歴で数千トークンに達することがあるため、
# 出力用の max_tokens はこれを差し引いた範囲に収める。
INPUT_HEADROOM_TOKENS = 4096

# チャット画面から選べる max_tokens の4段階 (表示ラベル -> 実際のトークン数)。
# 以前は "max" が 8192 (= MODEL_MAX_LEN 全体) になっており、入力側の余地が
# ゼロになって常に失敗する(ツール結果の生JSONがそのまま返る)設定になっていた。
MAX_TOKENS_LEVELS = {
    "low": 1024,
    "medium": 2048,
    "high": 3072,
    "max": MODEL_MAX_LEN - INPUT_HEADROOM_TOKENS,
}
DEFAULT_MAX_TOKENS_LEVEL = "low"


# ─── Chat は、応答する大型モデルがあれば、それを優先して使う ──────────────────────
# 優先順: (1) Qwen4 = LLM_CODING_BASE_URL / LLM_CODING_MODEL
#         (2) Qwen3 = LLM_CHAT_ALT_BASE_URL / LLM_CHAT_ALT_MODEL
#         (3) 常設の小型モデル (LLM_CHAT_* / VLLM_*)
# 各候補は /models に 1.5 秒以内に応答があるときだけ使う。確認結果は LLM_PREFER_TTL 秒 (既定 10) 使い回す。
# LLM_CHAT_PREFER_CODING=0 で (1)(2) とも無効 (常に小型モデル)。
_prefer_cache: dict = {}


def _candidates() -> list[tuple[str, str, str]]:
    key = os.getenv("VLLM_API_KEY", "not-needed")
    out = []
    for bu, mo, ak in (("LLM_CODING_BASE_URL", "LLM_CODING_MODEL", "LLM_CODING_API_KEY"),
                       ("LLM_CHAT_ALT_BASE_URL", "LLM_CHAT_ALT_MODEL", "LLM_CHAT_ALT_API_KEY")):
        base, model = os.getenv(bu, "").strip().rstrip("/"), os.getenv(mo, "").strip()
        if base and model:
            out.append((base, model, os.getenv(ak) or key))
    return out


def _alive(base: str, key: str) -> bool:
    now = time.monotonic()
    c = _prefer_cache.get(base)
    if c and now - c[0] < float(os.getenv("LLM_PREFER_TTL", "10")):
        return c[1]
    try:
        with urllib.request.urlopen(urllib.request.Request(base + "/models", headers={"Authorization": "Bearer " + key}), timeout=1.5) as r:
            ok = r.status == 200
    except Exception:
        ok = False
    _prefer_cache[base] = (now, ok)
    return ok


def _preferred_chat() -> tuple[str, str, str] | None:
    if os.getenv("LLM_CHAT_PREFER_CODING", "1").strip().lower() in ("0", "false", "no", ""):
        return None
    for base, model, key in _candidates():
        if _alive(base, key):
            return base, model, key
    return None


def active_chat_model() -> str:
    """画面の「利用モデル」表示用。実際に chat が使うモデル名を返す。"""
    p = _preferred_chat()
    return p[1] if p else (os.getenv("LLM_CHAT_MODEL") or os.getenv("VLLM_MODEL", ""))


def _endpoint(role: str) -> tuple[str, str, str]:
    """役割ごとの (base_url, model, api_key)。
    role="chat": 普段使い (Chat の応答・ツール呼び出し)。常設の小型モデルを想定。
        LLM_CHAT_BASE_URL / LLM_CHAT_MODEL / LLM_CHAT_API_KEY。未設定なら VLLM_* に戻る(従来どおり)。
    role="analysis": アプリ解析など、必要なときだけ起動する大型モデルを想定。
        LLM_ANALYSIS_* 。未設定なら chat と同じになる。"""
    if role == "coding":
        # Coding Agent 専用の vLLM (例: Qwen4)。LLM_CODING_BASE_URL があるときだけ、そちらを使う。
        # 無ければ、従来どおり chat と同じ (小型モデル)。モデル名が無いまま別のエンドポイントへ送ると、
        # 想定外のモデルで動いてしまうため、モデル名は必須にする。
        base = os.getenv("LLM_CODING_BASE_URL", "").strip()
        if base:
            model = os.getenv("LLM_CODING_MODEL", "").strip()
            if not model:
                raise RuntimeError("LLM_CODING_BASE_URL が設定されていますが、LLM_CODING_MODEL が未設定です")
            key = os.getenv("LLM_CODING_API_KEY") or os.getenv("VLLM_API_KEY", "not-needed")
            if not _alive(base.rstrip("/"), key):
                remote = coding_remote()
                if remote:
                    return remote   # 米国で確保できず、APAC の EC2 (Secret gpu-llm-remote) が応答するときは、そちらを使う
                alt = coding_fallback()
                if alt:
                    return alt      # Qwen4 が応答せず Qwen3 が応答するときは、Qwen3 で実施する
            return base, model, key
        role = "chat"
    if role == "chat":
        p = _preferred_chat()
        if p:
            return p
    prefix = "LLM_ANALYSIS_" if role == "analysis" else "LLM_CHAT_"
    base = os.getenv(prefix + "BASE_URL") or (os.getenv("LLM_CHAT_BASE_URL") if role == "analysis" else None) or os.environ["VLLM_BASE_URL"]
    model = os.getenv(prefix + "MODEL") or (os.getenv("LLM_CHAT_MODEL") if role == "analysis" else None) or os.environ["VLLM_MODEL"]
    key = os.getenv(prefix + "API_KEY") or os.getenv("VLLM_API_KEY", "not-needed")
    return base, model, key


# ─── Coding Agent だけを Claude (Sonnet) で動かす ────────────────────────────
# 既定は、他の Agent と同じ常設の小型モデル。CODING_LLM_PROVIDER=anthropic にしたときだけ、
# Coding Agent (role="coding") が Claude API を使う。他の Agent には影響しない。
# 注意: 仕様・リポジトリのコード・ツールの結果が、外部の API (api.anthropic.com) に送られる。
CODING_DEFAULT_MODEL = "claude-sonnet-5-5"
CODING_DEFAULT_MAX_TOKENS = 8192


def coding_llm_provider() -> str:
    return os.getenv("CODING_LLM_PROVIDER", "").strip().lower()


def coding_uses_claude() -> bool:
    return coding_llm_provider() == "anthropic"


def coding_remote() -> tuple[str, str, str] | None:
    """米国の Qwen4 が応答せず、APAC の EC2 の Qwen4 (Secret gpu-llm-remote) が応答するときの (base, model, key)。それ以外は None。
    接続先は起動のたびに変わるので、環境変数ではなく、呼ぶたびに Secret から読む (60 秒のキャッシュ)。LLM_CODING_REMOTE=0 で無効。"""
    if os.getenv("LLM_CODING_REMOTE", "1").strip().lower() in ("0", "false", "no", ""):
        return None
    try:
        from agent.common import gpu_remote
        info = gpu_remote.read_remote()
    except Exception:  # noqa: BLE001
        return None
    if not info:
        return None
    base = info["base_url"].rstrip("/")
    key = info.get("api_key") or "not-needed"
    return (base, info["model"], key) if _alive(base, key) else None


def coding_fallback() -> tuple[str, str, str] | None:
    """Qwen4 が応答せず、Qwen3 (LLM_CHAT_ALT_*) が応答するときの (base, model, key)。それ以外は None。
    LLM_CODING_FALLBACK_ALT=0 で無効 (Qwen4 だけを使い、止まっていれば起動を待つ)。"""
    if os.getenv("LLM_CODING_FALLBACK_ALT", "1").strip().lower() in ("0", "false", "no", ""):
        return None
    base, model = os.getenv("LLM_CHAT_ALT_BASE_URL", "").strip().rstrip("/"), os.getenv("LLM_CHAT_ALT_MODEL", "").strip()
    if not (base and model):
        return None
    key = os.getenv("LLM_CHAT_ALT_API_KEY") or os.getenv("VLLM_API_KEY", "not-needed")
    return (base, model, key) if _alive(base, key) else None


def coding_using_fallback() -> bool:
    """今の Coding が、Qwen4 ではなく Qwen3 になるか。"""
    base = os.getenv("LLM_CODING_BASE_URL", "").strip().rstrip("/")
    if not base:
        return False
    key = os.getenv("LLM_CODING_API_KEY") or os.getenv("VLLM_API_KEY", "not-needed")
    return (not _alive(base, key)) and coding_remote() is None and coding_fallback() is not None


def coding_max_len() -> int:
    """Coding 専用の vLLM の --max-model-len (Qwen4 は 65536、Qwen3 に切り替わるときは LLM_CHAT_ALT_MAX_LEN=24576)。
    未設定なら、chat と同じ LLM_MAX_LEN。"""
    name = "LLM_CHAT_ALT_MAX_LEN" if coding_using_fallback() else "LLM_CODING_MAX_LEN"
    default = "24576" if name == "LLM_CHAT_ALT_MAX_LEN" else str(MODEL_MAX_LEN)
    try:
        return max(INPUT_HEADROOM_TOKENS + 1024, int(os.getenv(name, default)))
    except ValueError:
        return MODEL_MAX_LEN


def coding_max_tokens() -> int:
    try:
        return max(1024, int(os.getenv("CODING_LLM_MAX_TOKENS", str(CODING_DEFAULT_MAX_TOKENS))))
    except ValueError:
        return CODING_DEFAULT_MAX_TOKENS


def _claude_llm(max_tokens: int):
    """Coding 用の Claude。キーが無いときは、小型モデルへ黙って切り替えず、エラーにする
    (品質の低いコードが、そのまま PR・マージまで進むのを防ぐ)。"""
    key = os.getenv("CODING_ANTHROPIC_API_KEY", "").strip()
    if not key:
        raise RuntimeError("CODING_LLM_PROVIDER=anthropic ですが、CODING_ANTHROPIC_API_KEY が未設定です")
    try:
        from langchain_anthropic import ChatAnthropic
    except ImportError as e:  # pragma: no cover - 依存の入れ忘れ
        raise RuntimeError("langchain-anthropic がインストールされていません") from e

    from agent.common.external_llm import check_and_audit, messages_to_text

    class GuardedChatAnthropic(ChatAnthropic):
        """呼ぶたびに、送る内容 (ツールの結果を含む会話全体) を検査し、監査に残す (ADR-0007)。"""

        def _generate(self, messages, *args, **kwargs):
            try:
                from agent.orchestrator import policy
                actor = (policy.actor_var.get() or ("unknown", ()))[0]
            except Exception:  # noqa: BLE001
                actor = "unknown"
            check_and_audit(messages_to_text(messages), actor=actor, model=self.model, purpose="coding")
            return super()._generate(messages, *args, **kwargs)

    return GuardedChatAnthropic(
        model=os.getenv("CODING_LLM_MODEL", CODING_DEFAULT_MODEL),
        api_key=key,
        temperature=0,
        max_tokens=max_tokens,
    )


def _is_deepseek(base_url: str | None = None) -> bool:
    return "deepseek" in (base_url if base_url is not None else os.environ.get("VLLM_BASE_URL", "")).lower()


def _extra_body(enable_thinking: bool, base_url: str | None = None) -> dict:
    if _is_deepseek(base_url):
        # DeepSeek API: chat_template_kwargs / repetition_penalty は非対応。
        # thinking は {"type": ...} で切り替える。ツール呼び出し時は過去ターンの
        # reasoning_content を返さないと 400 になる (langchain-openai は保持しない)
        # ため、既定はOFF。
        return {"thinking": {"type": "enabled" if enable_thinking else "disabled"}}
    return {
        "chat_template_kwargs": {"enable_thinking": enable_thinking},
        "repetition_penalty": 1.1,
    }


def get_llm(
    model: str | None = None,
    temperature: float = 0,
    enable_thinking: bool = False,
    max_tokens: int = 1024,
    role: str = "chat",
) -> "ChatOpenAI":
    # 呼び出し元の値に関わらず、入力側の余地がゼロにならないよう安全上限で
    # クランプする(MAX_TOKENS_LEVELS 以外の経路から呼ばれる場合の防御)。
    if role == "coding" and coding_uses_claude():
        return _claude_llm(max_tokens)      # 小型モデルの文脈長の上限は、Claude には当てはまらない
    # coding は _endpoint が、専用の vLLM か chat かを決める。文脈長は、専用の vLLM のときだけ別の値 (LLM_CODING_MAX_LEN)。
    max_len = coding_max_len() if role == "coding" and os.getenv("LLM_CODING_BASE_URL", "").strip() else MODEL_MAX_LEN
    max_tokens = min(max_tokens, max_len - INPUT_HEADROOM_TOKENS)
    # NOTE: 以前は @lru_cache で ChatOpenAI インスタンス(と内部のhttpxコネクション
    # プール)を使い回していたが、LangGraph のグラフ実行(checkpointerの有無を問わず
    # StateGraph.stream() 経由でノード関数を呼ぶ場合)内で同一クライアントを共有すると、
    # vLLM側は正常に応答を生成しているのに最終メッセージが空になる現象が発生した
    # (直接関数呼び出しでは再現せず)。LangGraphのノード実行に伴うスレッド境界を
    # 跨いだコネクション共有が疑われるため、毎回新規のクライアントを生成する。
    base_url, default_model, api_key = _endpoint(role)
    return ChatOpenAI(
        base_url=base_url,
        api_key=api_key,
        model=model or default_model,
        temperature=temperature,
        max_tokens=max_tokens,
        # Qwen3のthinking mode(<think>...</think>の推論トレース)はチャット画面の
        # トグルでオン/オフを選べるようにする(デフォルトはOFF: CPU/単一GPU推論では
        # 応答時間を大幅に伸ばすため)。
        # temperature=0 (greedy) はrepetition_penalty無しだと同じフレーズを
        # 繰り返す暴走生成に陥ることがあり(実際に26万文字超の出力を観測)、
        # 応答時間の悪化と空応答フォールバックの一因になっていたため抑制する。
        extra_body=_extra_body(enable_thinking, base_url),
    )


def sum_tokens(messages: list[BaseMessage]) -> int:
    """create_react_agentのツール呼び出しループでは複数回LLMを呼ぶことがあるため、
    このターンで新規に生成された全メッセージのトークン数を合算する"""
    total = 0
    for m in messages:
        usage = getattr(m, "usage_metadata", None)
        if usage:
            total += usage.get("total_tokens", 0)
    return total
