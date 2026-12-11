# Datamesh AI Agent Platform

OpenShift AI 上で動作する、OpenMetadata を中心としたエンタープライズ AI エージェントプラットフォームである。

## アーキテクチャ概要

```
            OpenShift AI
          (Qwen3 / Llama)
                 │
          AI Agent (LangGraph)
                 │
  ┌──────────────┴──────────────┐
  │                             │
OpenMetadata Tool         Business Tool
  │                             │
REST API                   REST API
  │                             │
OpenMetadata             Quarkus API
                               │
              ┌────────────────┼──────────────┐
              │                │              │
          PostgreSQL         Kafka        他システム
```

## エージェント構成

`agent/orchestrator/` の LangGraph `StateGraph` が、ユーザー発話を意図分類(`router.py`)して各専門エージェント(`create_react_agent`)にルーティングする。破壊的な Tool 呼び出しは `human_approval_node` で `interrupt_before` により一時停止し、Human-in-the-Loop の承認を経てから実行される。

| エージェント | ディレクトリ | 主な Tool | 承認必須の Tool |
|---|---|---|---|
| Orchestrator | `agent/orchestrator/` | (ルーティングのみ、Tool は持たない) | — |
| Schema Agent | `agent/schema_agent/` | OpenMetadata スキーマ/トピック登録、Kafka トピック作成・削除、GitHub 検索 | Kafka トピック作成・削除など実ブローカーへの書き込みを伴う操作 |
| Search Agent | `agent/search_agent/` | データ資産検索、リネージ、データ品質メトリクス、顧客/BOM検索、会話履歴検索 | なし(読み取り専用) |
| Registration Agent | `agent/registration_agent/` | 顧客/BOM の登録・検索・更新(Business API 経由) | `update_customer`, `register_bom` |
| Operations Agent | `agent/operations-agent/` | OpenShift(Pod/Deployment/Route/Event/ログ/複数サイト状態確認)、Git(検索/読み取り)、Filesystem(読み取り/検索)、必須設定の検査。**読み取り専用** | なし(変更は Workflow / Coding エージェントが承認付きで担当) |
| Validation Agent | `agent/validation-agent/` | 変更後の受け入れ検証。仕様の受け入れ例・事後条件を実環境の観測(GET の API、ログ、データ品質)で判定し、Avro スキーマの後方互換を Apicurio Registry(サイトごと)に対して確認する。**読み取り専用**。操作が要る確認は、必要な操作を示して実施後に観測する | なし |
| Governance Agent | `agent/governance-agent/` | 必須設定(ConfigMap/Secret)の漏れ、catalog-info と Topology/Tekton アノテーション、仕様とテストの対応の検査。**読み取り専用** | なし |
| Planning Agent | `agent/planning-agent/` | 曖昧な依頼を機能仕様(前提条件・事後条件・機能要件)のドラフトに整える。未決事項は `open_questions` に残す | `save_feature_spec_draft` |
| Coding Agent | `agent/coding-agent/` | 仕様を検証してから実装・テスト。空欄や未決事項があれば質問を返す | `write_file`, `git_create_branch`, `git_commit` |
| Workflow Agent | `agent/workflow-agent/` | `workflows/runbooks/` のランブックに従う手順実行と、完了条件の検証(Deployment の Ready、Connectivity Link の Policy) | `restart_deployment`, `scale_deployment`, `apply_manifest` |

Chitchat(挨拶等)は `router.py` のキーワードパターンで最優先に検出し、LLM/Tool を介さず固定応答するノードに直接ルーティングする(ReAct ループによる無駄な往復を避けるため)。

### Platform Ops Agent から Operations Agent への整理

旧 `platform-ops-agent` は、グラフに接続されておらず(`platform_ops` 意図にルーティングされても実行されなかった)、書き込みツール(`restart_deployment` / `scale_deployment` / `apply_manifest` / `write_file` / `git_commit` / `git_create_branch`)が Workflow / Coding エージェントと重複していた。
読み取りツールを `operations-agent` に移して**読み取り専用**でグラフに接続し、書き込みは承認付きの Workflow(クラスター変更)と Coding(コード変更)に一本化した。ルーターでは、状態確認(`operations`)と、変更を伴う「再起動・スケール」(`workflow`)、「コミット」(`coding`)に意図を分けている。

### 未実装のエージェント(ディレクトリのみ存在)

以下は `agent/` 配下にディレクトリのみ作成されており、まだ中身(`agent.py`)が実装されていない:

```
agent/coding-agent/
agent/governance-agent/
agent/operations-agent/
agent/planning-agent/
agent/validation-agent/
agent/workflow-agent/
```

## ガードレールアーキテクチャ
```

                User
                  │
                  ▼
        API Gateway / MCP Gateway
                  │
        +----------------------+
        | Input Guardrail      |
        +----------------------+
                  │
                  ▼
          Planner Agent
                  │
                  ▼
          Policy Engine
        (OPA + Keycloak)
                  │
      ┌───────────┴────────────┐
      ▼                        ▼
 MCP Tool                REST Tool
 Camel Tool             SQL Tool
 Git Tool               Shell Tool
      │                        │
      └───────────┬────────────┘
                  ▼
        Output Guardrail
                  │
          Human Approval
                  │
             Audit Log

```
## ガードレール構成案
```
datamesh-ai-agent-platform

├── planner-agent
├── memory
├── mcp-client
├── mcp-server
├── tool-wrapper
├── ai-policy-gateway   ← 新規
│      ├── input filter
│      ├── OPA client
│      ├── tool policy
│      ├── output filter
│      ├── audit
│      └── cost limiter
├── opa
├── keycloak
├── opentelemetry
└── approval-service
```

## MCP Gateway (Red Hat Connectivity Link)

上図の「API Gateway / MCP Gateway」は **Red Hat Connectivity Link (rhcl-operator)** で実装する。

- **単位**: MCP サーバーはクラスタ(サイト)ごとに論理的にまとまった単位とする。サイトごとに `Gateway` を 1 つ、その配下に `mcp-server` への `HTTPRoute` を 1 本配置する。
- **Gateway API 実行基盤**: OpenShift 4.21 はネイティブに Gateway API をサポートしており(`GatewayClass.controllerName: openshift.io/gateway-controller/v1`)、Istio/OSSM の個別インストールは不要。
- **認証**: `AuthPolicy` で Keycloak (realm: `drone-platform`) に完全に委任する。`issuerUrl` を指定するだけで Authorino が JWKS を自動解決しトークン署名検証を行うため、Gateway 側に認証ロジックを自前実装しない。検証済み claim (`sub` / `preferred_username`) は下流ヘッダーに引き渡す。
- **認可**: Gateway 層では行わず、Planner Agent 後段の **OPA Policy Engine** の責務のまま残す(Tool policy はコード側)。
- **コスト制御**: `RateLimitPolicy` でユーザー単位に呼び出し回数の下限の歯止めをかける。トークン課金など詳細なコスト計算は `ai-policy-gateway` の cost limiter が担う。
- **Audit Log**: Gateway (Envoy) のアクセスログを OpenTelemetry Collector 経由で Audit Log に統合する。

導入コマンド(`ocpdeploy.sh` とは独立した専用スクリプト。サイトごとに実行):

```bash
./script/connectivitylink.sh setup     # rhcl-operator インストール
./script/connectivitylink.sh deploy    # Gateway / HTTPRoute / AuthPolicy / RateLimitPolicy デプロイ
./script/connectivitylink.sh status    # ステータス確認
./script/connectivitylink.sh cleanup   # Gateway 関連リソースの削除 (operator 本体は削除しない)
```

マニフェスト一式は `quarkusdroneshop-ansible/openshift/` 配下:

```
connectivitylink-operator.yaml    # rhcl-operator Subscription
mcp-gateway.yaml                  # GatewayClass + Gateway
mcp-httproute.yaml                # mcp-server への HTTPRoute
mcp-gateway-authpolicy.yaml       # Keycloak OIDC AuthPolicy
mcp-gateway-ratelimitpolicy.yaml  # ユーザー単位 RateLimitPolicy
```

### mcp-server 実体

`mcp-server/` に実装済み。既存の `tools/openmetadata/search_tools.py` の LangChain
`@tool` をそのまま呼び出す薄いラッパーとして、Model Context Protocol
(streamable-http, port 8000) を公開する(ビジネスロジックは重複実装しない)。

```
mcp-server/
├── server.py         # FastMCP (streamable-http) 本体。/healthz も公開
├── requirements.txt  # mcp / uvicorn / starlette
└── Dockerfile
```

デプロイ先は既存の business-api と同じ `ai-agent-platform` namespace
(`deployment/kustomize/base/mcp-server/`)。Gateway 本体は別 namespace
(`connectivitylink`) のため、HTTPRoute の backendRef はクロス namespace 参照になり、
`mcp-httproute-referencegrant.yaml` の `ReferenceGrant` で許可している。
Ingress は `mcp-server-policy` (NetworkPolicy) で `connectivitylink` namespace
からの 8000 番のみに制限。

### 未着手・持ち越し事項

- `mcp-server` イメージの build/push (Tekton パイプライン未整備) と、`ai-agent-platform`
  namespace 自体の実クラスタへのデプロイ(現状 kustomize 定義のみで未適用)
- `Gateway` の TLS 用 Secret (`mcp-gateway-tls`) は検証用に自己署名証明書で作成済み。
  実運用では cert-manager 等に置き換え推奨
- `ai-policy-gateway` (input/output filter, OPA 連携) 側の実装

## 主要ユースケース

| ユースケース | 説明 |
|---|---|
| スキーマ自動登録 | DB スキーマ・API スペックを OpenMetadata に自動登録 |
| メタデータ検索 | 自然言語で OpenMetadata のアセットを検索・取得 |
| ビジネスデータ登録 | 顧客・BOM 等のビジネスデータをメタデータと紐付けて登録 |
| データ品質管理 | データ品質ルールの自動設定・検証 |

## 技術スタック

| レイヤー | 技術 |
|---|---|
| AI 基盤 | OpenShift AI, vLLM, IBM Granite |
| エージェント | LangGraph (Python) |
| バックエンド | Quarkus (Java) |
| メタデータ | OpenMetadata |
| メッセージング | Apache Kafka |
| データベース | PostgreSQL |
| ID 管理 | Keycloak |
| デプロイ | OpenShift, ArgoCD, Tekton |

## ドキュメント

- [book/](book/) — 詳細設計ドキュメント (全17章)
- [docs/architecture/](docs/architecture/) — アーキテクチャ設計
- [docs/implementation/](docs/implementation/) — 実装ガイド
- [docs/deployment/](docs/deployment/) — デプロイ手順
- [docs/adr/](docs/adr/) — アーキテクチャ決定記録

## クイックスタート

```bash
# 開発環境起動
./scripts/dev.sh

# デプロイ
./scripts/deploy.sh
```

## Bug List

LangGraphの入れ子実行(グラフの中でさらに別のコンパイル済みグラフを呼び出す)自体にバグがあるため、stream()/.invoke()どちらでも、外側グラフ経由でノード関数を実行すると必ず失敗する。代わりにそのままPython関数として直接呼んだ場合は毎回成功する。これはcreate_react_agentが内部でコンパイル済みグラフを作る仕組みのため、サブエージェントをLangGraphの外側グラフの中で使う限り避けられないことがわかっている。対策として、サブエージェントのツール呼び出しループをLangGraphのネストしたグラフを使わず、LLM+ツールバインディングによる手動ループに置き換えることで回避する。

---

# Datamesh AI Agent Platform

An enterprise AI agent platform centered on OpenMetadata, running on OpenShift AI.

## Architecture Overview

```
            OpenShift AI
          (Qwen3 / Llama)
                 │
          AI Agent (LangGraph)
                 │
  ┌──────────────┴──────────────┐
  │                             │
OpenMetadata Tool         Business Tool
  │                             │
REST API                   REST API
  │                             │
OpenMetadata             Quarkus API
                               │
              ┌────────────────┼──────────────┐
              │                │              │
          PostgreSQL         Kafka        Other Systems
```

## Key Use Cases

| Use Case | Description |
|---|---|
| Automatic schema registration | Automatically register DB schemas and API specs into OpenMetadata |
| Metadata search | Search and retrieve OpenMetadata assets using natural language |
| Business data registration | Register business data (customers, BOM, etc.) linked to metadata |
| Data quality management | Automatically configure and validate data quality rules |

## Technology Stack

| Layer | Technology |
|---|---|
| AI Platform | OpenShift AI, vLLM, IBM Granite |
| Agent | LangGraph (Python) |
| Backend | Quarkus (Java) |
| Metadata | OpenMetadata |
| Messaging | Apache Kafka |
| Database | PostgreSQL |
| Identity Management | Keycloak |
| Deployment | OpenShift, ArgoCD, Tekton |

## Documentation

- [book/](book/) — Detailed design documentation (17 chapters)
- [docs/architecture/](docs/architecture/) — Architecture design
- [docs/implementation/](docs/implementation/) — Implementation guide
- [docs/deployment/](docs/deployment/) — Deployment instructions
- [docs/adr/](docs/adr/) — Architecture decision records

## Quick Start

```bash
# Start the development environment
./scripts/dev.sh

# Deploy
./scripts/deploy.sh
```

