# A/B/C/DH クラスターの変更とアプリの整理 (2026-12-08 〜 2026-12-15)

この 1 週間に、4 つのクラスター (A / B / C / DH) と、関連するアプリ・基盤・自動化へ行った変更を、領域ごとにまとめる。
出典は、各リポジトリのコミット履歴 (2026-12-07 以降) と、クラスターで実際に確認した状態。
時刻は、クラスターの表示が UTC、日本時間 (JST) は UTC+9。

> 秘密情報 (パスワード・トークン・API キー) は、この文書に含めない。取得先は、各リポジトリの手順と、クラスターの Secret を参照。

## 1. 全体像

### 1.1 クラスター

| 略称 | 役割 | OpenShift | ノード | ドメインの識別子 |
|---|---|---|---|---|
| A | quarkusdroneshop の web など (サイト A)。Flink / Lakekeeper / MinIO / Trino などの基盤は、A / B / C の各サイトにある | 4.21.44 | 1 | sandbox3948 |
| B | qdca10 / inventory、Debezium (CDC)、Kafka Connect | 4.21.44 | 1 | sandbox136 |
| C | homeoffice-backend / homeoffice-ui / homecustomer-ui | 4.21.44 | 1 | sandbox417 |
| DH | Developer Hub (RHDH)、Datamesh Console、AI Agent Platform、OpenShift AI、モデルのサービング | 4.22.24 | 1 (GPU ノードは、必要なときだけ、増やす) | sandbox213 |

- 4 クラスターは、サンドボックス環境で、12/08 に新しい環境へ切り替わった (ドメインの更新コミット多数)。
- 4.22 では、Kafka (Strimzi) が NotReady になる問題があったため、A / B / C は 4.21 で作る方針 (DH のみ 4.22)。
- サイト間は Skupper でつなぎ、トピックは MirrorMaker2 でミラーする。

### 1.2 データの流れ (概略。コミット履歴からの要約で、実際の構成の完全な図ではない)

```
web (A) ─ orders-in ─▶ Assembly Order Work (Flink) ─▶ qdca10 / qdca10pro (B) ─▶ order-up ─▶ counter (A)
                                    │
inventory (B) ── Debezium (outbox) ──┘            各データプロダクト (Flink) ─▶ Kafka (dataproduct-*) ─▶ Iceberg (Lakekeeper/MinIO) ─▶ Trino
homeoffice-backend (C) ── GraphQL / Customer360 ──▶ homeoffice-ui / homecustomer-ui (C)

Datamesh Console / OpsManager (DH) ◀── watcher (15 分おき) ── A / B / C の状態
AI Agent Platform (DH) ── Console の API ── Developer Hub (DH) / OpenMetadata
```

## 2. 変更の一覧 (領域別)

### 2.1 アプリ (quarkusdroneshop-*)

| 項目 | 内容 | 日付 |
|---|---|---|
| Quarkus 4.0.1 / UBI 10 / Java 25 | counter、inventory、qdca10、qdca10pro、homeoffice、web、skeleton、business-api (Java 21) を更新。Dockerfile は fast-jar に対応 | 12/08 |
| web | UI の再設計、リワードのページ、注文エラーの扱い、ロゴ・favicon、SSE の切断時の終了、OpenAPI (`openapi.yaml/json`、OIDC の securitySchemes)、`REWARD_HEALTH_URL` (reward が動いている間だけ表示) | 12/08〜12/14 |
| counter / inventory / qdca10 / qdca10pro | Kafka トピックの API に `kafka` / `kafka-topic` タグを追加 | 12/09 |
| qdca10 / qdca10pro | 購読先を `dataproduct-assembly-dispatch` に切り替え (`ORDERS_IN_REGISTRY_URL` を追加) | 12/09 |
| inventory | 起動時に、初期在庫を `component-stock` のデータプロダクトへ発行 | 12/08 |
| homeoffice | 失敗した注文を、Kafka の DLQ トピックに受ける。GraphQL スキーマと Customer360 の取得。OpenAPI (`/q/openapi`)。読めない Avro は警告して読み飛ばす。分析コンシューマーは `commit-strategy=ignore` (Pod ごとの古いグループが残らない) | 12/08〜12/14 |
| homeoffice-ui | OpenShift コンソール風のダークテーマ、グラフの調整 | 12/08 |
| homecustomer-ui (新規) | 初回コミット、`catalog-info.yaml` と TechDocs。C サイトのアプリ・Developer Hub の取得対象に追加。Tekton の Pipeline / PVC / ArgoCD Application を追加 | 12/14 |

### 2.2 データプロダクト (datamesh-dataproducts、Flink / Iceberg)

- **Assembly Order Work**: `orders-in` を受けて、QDCA へ振り分ける Flink ジョブに変更 (12/09)。Counter と QDCA の間に挟む。
- **Iceberg への書き込み**: `order-events`、`component-stock` に追加 (12/13)。lead-time の結果も Iceberg へ。Iceberg に書くジョブは、チェックポイントを有効化 (12/12)。
- `inventory-analytics` は、B サイトで、ローカルの inventory トピックを読む。Flink の TaskManager を 4Gi に増やした (12/13)。
- Trino の coordinator に `http-server.process-forwarded=true` を追加 (12/13)。

### 2.3 基盤の自動化 (quarkusdroneshop-ansible)

- `droneshop.sh` (4 クラスターの up / down / redeploy / init) と、runbook を追加 (12/07〜12/08)。`SITE_<X>_KUBECONFIG`、接続先クラスターの取り違えを防ぐガード (12/10)。
- `config` ステージ: サイト間共有の `droneshop-config` を作る。PipelineRun の再作成の競合を解消。
- Keycloak: `rhdh` レルムを設定。動いている Keycloak は、作り直さない。
- OpenMetadata: ルートで TLS を終端 (エッジ)、常に最新リリースを導入。ヘルパースクリプト (テスト、カバレッジ、パイプライン、データ契約)。`order-events` / `component-stock` の has-data テスト。
- AI Agent Platform を、一括で導入 (オープンモデルの vLLM、Pipelines、イメージ、自動の Secret) (12/09)。
- Connectivity Link (`agent-gateway`): DH の orchestrator API を、Gateway の下に置くマニフェスト。全経路で JWT 必須 (除外条件は、接続切断の原因だったため廃止)。
- Developer Hub: DataProduct のサイドバー、Topology 用の `instance` ラベルの自動補正、RHDH 2.1 への切り替え (後述)。
- GPU: watcher の権限と環境変数を、`GPU_TARGETS` から作る。GPU の MachineSet を、種類ごとに作るスクリプト (12/14)。
- PostgreSQL (PGO): `droneshopdb-watchdog` の改修、論理スロットの永続化 (後述 2.9)。pgAdmin は、プロビジョニングから削除 (12/14)。
- Debezium: inventory outbox のコネクタを **v6** に更新 (v5 のスロット喪失・LSN 不整合からの復旧) (12/14)。
- Skupper: `postgres` コネクタのセレクタを、primary の Pod に限定 (12/12)。`skupper_console` の存在しない Prometheus の待ちを削除 (12/14)。
- `delete-reward.sh` (reward の関連リソースの一括削除) を追加し、古い `reset-reward.sh` を削除 (12/14)。

### 2.4 Datamesh Console / OpsManager (datamesh-console、DH)

Console (データプロダクトの一覧・地図・承認) と、OpsManager (基盤の稼働状況) の 2 画面。

| 区分 | 内容 |
|---|---|
| 認証・運用 | Keycloak 認証、承認時の登録、監査ログの画面、鐘 (承認待ちの通知)、ツール権限・利用制限の設定。Argo CD で管理 (kustomize、自動同期) |
| 変更検知 | API の変更を検知して、AI が再分析 → 人が承認 → 登録。GraphQL のスキーマも対象。Route を持つ新しいバックエンドも、新アプリの候補として検知 |
| AI チャット | Console に統合 (chat-ui は廃止。Keycloak のクライアントは残す)。依頼文の巻き戻し・コピー、Enter 2 回で送信。**12/15 から、OpsManager の画面の中でも、メニューはそのままに本文だけを切り替えて表示 (本体は共通の `chat.js` / `auth.js`)** |
| OpsManager: 基盤 | Kafka (トピック、ブローカーの CPU・メモリ・ディスク、コンシューマーのラグ、オフセット)、Apicurio、Flink (ジョブ状態、構成図、TaskManager の CPU・メモリ)、Lakekeeper、MinIO、Trino、Skupper、Debezium、PostgreSQL |
| OpsManager: 追加 (12/14〜12/15) | Debezium の状態、PostgreSQL の状態とテーブル一覧・データ (先頭 20 行、個人情報に当たる列は隠す)、Iceberg ノードに Lakekeeper のテーブル情報、Lakekeeper の CPU・メモリ・ディスク、Trino の状態とヒープ・CPU の履歴グラフ (30 秒おき、3 時間、PVC に保存) |
| 運用上の問題の一覧 | `/api/ops-summary` を追加。基盤・Flink・出力トピックの鮮度・スキーマ・Debezium・PostgreSQL・承認待ちを、問題のある箇所に絞って返す (12/15) |

### 2.5 AI Agent Platform (datamesh-ai-agent-platform、DH)

- エージェント: search / schema / registration / governance / workflow / coding / planning / validation / **operations** (旧 platform-ops を整理)。ルーターが、キーワードで、意図を判定する。
- **運用の質問への対応 (12/15)**: 「いま運用上の問題はあるか」などは operations へ。ツール `get_ops_status` が、Console の `/api/ops-summary` を読んで答える (対象を聞き返さない)。
- ガードレールと監査: 入出力のガードレール、レート・コスト制限、ツール認可、メトリクスの集約、監査ログの永続化、`/ws/chat` の認証。外部 LLM に送る前の検査と監査 (ADR-0007)。
- Coding Agent: clone / push / PR / 初期 PR のマージ、`code-writer` ロール、PR の前に Maven のテストが通ることを要求。クラスター内の Qwen4 (`LLM_CODING_*`) が既定。外部の Claude (Sonnet) で動かす選択も可能 (ADR-0006 の例外)。作業場所 `/workspace`、git・JDK・Maven をイメージに入れた。
- GPU ツール: チャットから、GPU の状態確認・確保・延長・停止。容量不足のときは、待って再試行し、確保先を `g6e.12xlarge → g6e.24xlarge → p4d.24xlarge` の順に広げる。
- watcher (CronJob `datamesh-watcher`、15 分おき): GPU の滞り、Strimzi KafkaConnector (Debezium)、PostgresCluster、PostgreSQL のテーブル (Pod の psql、読み取り専用)、Lakekeeper の Pod・資源を、Console に送る。
- デプロイ: Argo CD で自動同期 (prune / selfHeal)、NetworkPolicy を分離。orchestrator の送信先に、Qwen4 (`llm-family=qwen4`、8000) を許可。
- 評価: Coding Agent の小型モデル (Gemma 4 E2B) の評価は見送り、Qwen 系での再評価の方針 (12/13)。

### 2.6 Developer Hub (developerhub-skeleton、rhdh-plugin-test-report、DH)

- **RHDH 2.1 (Backstage 1.54.9) へ切り替え**。切り替えとロールバックの手順書あり。プラグインは、OCI パッケージに切り替え、フロントエンドは新しい形式で再梱包。dynamic-plugins の integrity は、再ビルドのたびに更新する (`update-plugin-21`)。
- プラグイン: test-report、data-catalog (新フロントエンドシステム)、menu-links、coding-spec-field。クラスターのドメインは、app-config から読む。
- スキャフォルダー: ウィザードから、Coding Agent に最初の機能を実装させる (Qwen4 前提、契約外入力と金額表現の欄、記入例)。
- skeleton の reward 固有の実装を除去 (12/11)。

### 2.7 CI/CD (tekton-pipelines、Argo CD)

- builder イメージを `ubi10/openjdk-25` へ。reword のパイプラインは削除。
- API 変更検知のパイプラインとタスクを追加 (コミット履歴とメッセージ全文を記録)。
- homeoffice: `BSITE_APICURIO_REGISTRY_URL` を ConfigMap から Deployment に反映。homecustomer-ui のパイプラインを追加。
- Console と AI Agent Platform は、Argo CD の kustomize で管理 (自動同期)。

### 2.8 OpenShift AI (DH、12/15)

- **2.25.8 → 3.5.6 を、入れ直し**。2.25 から 3.x への直接の移行は、3.3 以降と 3.5 のみ (3.5 は、2.25.10 以上が必要で、カタログは 2.25.8 まで)。使用中のデータが 0 件のため、2.25 を撤去して、3.5 を新規に導入した。
- 導入: Subscription `rhods-operator` (チャンネル `stable-3.5`、更新承認は手動)、DataScienceCluster (`v2`、`dashboard` と `kserve` のみ Managed)。
- 撤去: DataScienceCluster / DSCInitialization / Subscription / CSV / ネームスペース 4 つ / CRD 23 個 / 残った Webhook。設定の退避は、スクラッチ領域 (Secret は含めない)。
- モデル: AI チャット用 `llama-gemma4-e2b` (llama.cpp、CPU) は、普通の Deployment のまま。KServe の試験 (InferenceService) は、認証の付き添い (kube-rbac-proxy) を外せず、不採用。Qwen4 (GPU) は、LLMInferenceService へ載せる予定 (GPU 確保待ち)。
- 詳細: [rhoai-3.5-migration-plan.md](rhoai-3.5-migration-plan.md)

### 2.9 運用上のインシデントと対処

| 日付 | 事象 | 原因 | 対処 |
|---|---|---|---|
| 12/12 | A / B / C の PostgreSQL (PGO) が同時に起動不能 | PGO が OpenShift を誤判定 (`openshift=false`) → StatefulSet に `fsGroup:26` が入り、SCC が拒否 | `pgo` を再起動 (`oc rollout restart deploy/pgo`)。記録を残した |
| 12/14 | ノードの再起動 (21:19 UTC) 後に、同じ症状 | 同上 (PGO が再起動直後に誤判定) | 同じく `pgo` を再起動。A=3 / B=5 / C=13 テーブルを確認 |
| 12/14〜 | B の Debezium コネクタ (`inventory-outbox-connector-v6`) が FAILED | DB の再起動で、論理スロット `inventory_outbox_slot_v6` が、Patroni に、削除された | スロットを Patroni の永続スロットに登録 (`spec.patroni.dynamicConfiguration.slots`)。コネクタのオフセットをリセットして再開。ansible に `postgres_logical_slots` (既定でこのスロット) を追加 |
| 12/15 | (予防) | 同じ原因の再発 | `droneshopdb-watchdog` を改修: Ready にならない状態を検知し、2 回続いて、原因が `fsGroup` か `openshift=false` のときだけ、`pgo` を再起動 (30 分のクールダウン、状態は ConfigMap)。**再起動の分岐は、実クラスターで未試験** |
| (解決済み) | counter の orders-up が停滞 | ConfigMap `droneshop-config` に `APICURIO_REGISTRY_URL` が無く、空文字列になり、liveness の再起動ループ | `oc set env` / `oc patch configmap` で修正 |
| (解決済み) | 3scale の移行後に 404 | Route と DB のドメインが旧環境のまま | `oc patch route` と Rails コンソールで更新 |
| (継続) | OpenShift 4.22 で Kafka が NotReady | 4.22 固有 | A / B / C は 4.21 で作る |
| (継続) | Qwen3 と GPU 1 枚の構成は廃止 | — | Qwen3 は停止。Coding Agent は Qwen4 (GPU 4 枚) |

## 3. 運用上の注意

1. **PGO の誤判定**: ノードの再起動のあとに、PostgreSQL が上がらないときは、`pgo` のログ (`openshift=true|false`) を確認し、`false` なら `pgo` を再起動する。watchdog が、自動で行うが、5 分おきの確認で 2 回続いたあと (約 10 分)。
2. **Debezium**: スロットが消えると、FAILED になる。Patroni に登録していないスロットは、DB の再起動で、削除される。スロットがない間の変更は、取りこぼす (outbox は、9 行だった)。
3. **watcher のデータは、15 分おき**。Debezium・PostgreSQL・Lakekeeper の表示は、その時点の値 (Kafka・Flink・Trino は、Console が直接取得)。
4. **orchestrator のイメージは `:dev` 固定**。ビルドしても、Pod は、自動で入れ替わらない。`oc rollout restart deploy/ai-agent-orchestrator` が、要る (watcher の CronJob は、毎回、最新を取得する)。
5. **GPU**: GPU ノードは、いま 0 台。Qwen4 は、GPU の確保 (チャットのツールか Console) のあとに動く。
6. **OpenShift AI 3.5**: Subscription は手動承認。3.5.6 から先へは、勝手に更新されない。公式の導入ガイドは、OpenShift 4.19〜4.20 と書くが、対応構成の記事は 4.22 を含む (DH は 4.22.24)。
7. **機密**: KafkaConnector の `spec.config.database.password` は、CR に平文で入る。画面と文書には、許可したキーだけを出す。

## 4. 未対応・今後

- Qwen4 (GPU) の LLMInferenceService への移行と、Console の GPU 制御のコード修正 (GPU の確保が前提)。
- Lakekeeper の実ディスク使用量 (`pg_database_size`) の表示 (いまは PVC の割り当てのみ)。
- watchdog の `pgo` 再起動の分岐を、実クラスターで試験する (承認が必要)。
- C サイト: `itemSalesTotalsByDate` が "System error"、`homeoffice-ui-2/-3/-4` の古いビルドが Error のまま。
- `reward` アプリの Console への登録 (今はしない)。`vllm-qwen4-35b-a3b` のスケール 0 (今はしない)。
- Lakekeeper の認証・ルートの変更 (今はしない)。B のディスク逼迫の調査 (今はしない)。
- Debezium のスロットなしの期間 (12/14 21:45 UTC 以降) の取りこぼしの確認。

## 5. 関連する文書

- [rhoai-3.5-migration-plan.md](rhoai-3.5-migration-plan.md): OpenShift AI の入れ直しの記録と、モデル移行の方針。
- `docs/adr/` の ADR-0006 (外部 LLM API の例外)、ADR-0007 (外部 LLM に送る前の検査と監査)。
- `quarkusdroneshop-ansible` の runbook (`droneshop.sh`、RHDH 2.1 の切り替えとロールバック、PGO の再起動)。
- `datamesh-ai-agent-platform/docs/implementation/` (小型モデルの評価)、`docs/design/` (GPU の確保ツールの設計)。
