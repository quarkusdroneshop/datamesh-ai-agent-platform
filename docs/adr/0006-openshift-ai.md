# ADR-0006: OpenShift AI (RHOAI) を LLM 基盤として採用

## ステータス

採用済み (2024-01-01)。2026-12-11 に一部改訂 (外部 LLM API を使う例外を追記。「改訂」の節を参照)

## コンテキスト

AI エージェントが使用する LLM の実行環境を選定する。
候補: OpenShift AI (vLLM), OpenAI API (外部), Azure OpenAI, AWS Bedrock, Ollama

## 決定

**OpenShift AI (RHOAI) + vLLM を採用する**

モデル: IBM Granite 20B Code Instruct (コード・スキーマ分析), Meta Llama 3 8B Instruct (汎用会話)

## 比較

| 項目 | RHOAI + vLLM | OpenAI API | Azure OpenAI | Ollama |
|---|---|---|---|---|
| データセキュリティ | ✅ オンプレ | ❌ 外部送信 | △ Azure 上 | ✅ ローカル |
| コスト | GPU 固定費 | トークン課金 | トークン課金 | 無料 |
| エンタープライズサポート | ✅ Red Hat | ✅ OpenAI | ✅ Microsoft | ❌ |
| カスタムモデル | ✅ | ❌ | △ | ✅ |
| スケーラビリティ | ✅ | ✅ | ✅ | △ |
| OpenAI API 互換 | ✅ vLLM | ✅ (本家) | ✅ | ✅ |
| 日本語対応 | ✅ Granite | ✅ GPT-4 | ✅ GPT-4 | △ |

## 理由

1. **データセキュリティ**: 機密性の高いビジネスデータを外部 LLM API に送信しない (原則。例外は「改訂」の節に限る)
2. **コスト予測可能性**: トークン課金でなく GPU 固定費で予算管理が容易
3. **OpenAI API 互換**: vLLM の互換 API により LangChain コードを変更なく使用可能
4. **モデル柔軟性**: Granite / Llama など複数モデルを切り替えて使用可能
5. **Red Hat サポート**: OpenShift AI に対するエンタープライズサポート

## 結果

- LLM は `ChatOpenAI(base_url=VLLM_BASE_URL, ...)` で呼び出す（OpenAI API 互換）
- モデルは環境変数 `VLLM_MODEL` で指定し、コードに直接書かない
- GPU ノードは NVIDIA A100 (1枚/推論サービス) を使用
- 開発環境では Ollama で代替可能（API 互換のため）

## リスクと軽減策

| リスク | 軽減策 |
|---|---|
| GPU ノード障害 | vLLM を複数 GPU ノードに分散 (将来) |
| モデル精度不足 | Granite 34B への移行パスを確保 |
| GPU コスト超過 | リクエストレート制限 + モニタリング |

## 改訂 (2026-12-11): 外部 LLM API (Claude) を使う例外

原則は変えない。LLM は OpenShift AI / vLLM など、自分たちの環境で動くモデルを使う。
ただし実際には、次の 2 つの場合に限り、Anthropic の Claude API (`api.anthropic.com`) を使っている。
どちらも、環境変数と Secret で明示的に有効にしたときだけ動く。既定は無効。

| 場合 | 有効にする設定 | 何が送られるか | キーが無いとき |
|---|---|---|---|
| GPU が AWS で確保できないときの、watcher の代替 | `LLM_FALLBACK=anthropic` と `ANTHROPIC_API_KEY` | watcher が組み立てる分析用のプロンプト | 使わない (従来のモデルのまま) |
| Coding Agent の実装 (Developer Hub のウィザードから) | `CODING_LLM_PROVIDER=anthropic` と `CODING_ANTHROPIC_API_KEY` | 仕様、リポジトリのコード、ツールの結果 | 小型モデルに切り替えず、エラーで止まる |

- モデルは、watcher が `CLAUDE_MODEL`、Coding Agent が `CODING_LLM_MODEL` で指定する。既定はどちらも `claude-sonnet-5-5`。
- watcher は、どの AI で判定したかを、承認者に分かるよう結果の note に残す (`[Claude API: <モデル>]`)。
- Coding Agent だけが対象で、他の Agent は常設の小型モデル (LLM_CHAT_*) のまま。
- 外部への HTTPS (443) は、NetworkPolicy で許可済み。

### 現在の運用 (ADR 作成時からの変更)

- 常設の小型モデルは `gemma4-e2b` (llama.cpp)。大型モデルは `qwen4-35b-a3b` で、watcher が GPU を確保して起動する。
  いずれも `InferenceService` ではなく、素の Deployment で動いている (クラスターでの確認は未実施。リポジトリの設定から読み取った内容)。
- 「結果」の `ChatOpenAI(base_url=VLLM_BASE_URL)` は、既定の経路の説明として今も正しい。上の例外では `ChatAnthropic` を使う。

### 未決事項

- **外部に送ってよいデータの範囲の基準が、まだ無い。** 仕様、ソースコード、トピック名やスキーマなどのメタデータは送ってよいが、
  顧客データや認証情報は送らない、といった基準を決めて、この ADR に書く必要がある。
- 外部 API に送った内容の監査 (何を、いつ、誰の依頼で送ったか) を、どこまで残すか。
