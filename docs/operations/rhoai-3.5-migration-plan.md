# DH クラスター: OpenShift AI 2.25 → 3.5 (入れ直し) と、モデルの OpenShift AI 上での稼働

状態: **フェーズ 0・1・2 は完了。フェーズ 3 は、gemma の試験を終え、方針を決定 (2026-12-15)。Qwen4 の移行は、GPU の確保待ち。** 実行の前に、各フェーズで、実行者の明示的な承認を取る。

実行済み (2026-12-15):
- 設定の退避 (スクラッチ領域 `rhoai-backup-20261215/`。Secret は含めない)。
- 2.25 の撤去: DataScienceCluster / DSCInitialization / Subscription / CSV / ネームスペース 4 つ / CRD 23 個 / 残った Webhook `mutating.odh-model-controller.opendatahub.io` を削除。
- 3.5.6 の導入 (チャンネル `stable-3.5`、更新承認は手動): `redhat-ods-operator` / OperatorGroup / Subscription を作り、InstallPlan を承認。DSCInitialization は、Operator が自動作成。DataScienceCluster (`v2`) は、`dashboard` と `kserve` のみ `Managed`。Ready を確認。ダッシュボードは `https://rh-ai.apps.ocp.7pfxz.sandbox213.opentlc.com`。
  なお、公式の撤去手順 (第 11 章) は、CRD を残す前提 (動作はしないが残る)。今回は、使用中のデータがないため、CRD も削除した。

## 1. 現状 (DH クラスター、読み取りで確認済み)

| 項目 | 現状 |
|---|---|
| OpenShift | 4.22.24 |
| OpenShift AI | 2.25.8 (`rhods-operator`、チャンネル `stable`、承認 Automatic、`redhat-ods-operator`) |
| DataScienceCluster `default-dsc` | 有効: `dashboard`、`workbenches`。`kserve` / `datasciencepipelines` / `codeflare` / `ray` / `modelmeshserving` / `trainingoperator` / `trustyai` は `Removed` |
| 使用中のデータ | Notebook 0 件、データサイエンスプロジェクト 0 件 (引き継ぐ利用データなし) |
| 関連 Operator | cert-manager 1.21.0、NFD、NVIDIA GPU Operator 26.7.3 (`gpu-cluster-policy` ready)、Authorino 1.4.3、Connectivity Link (`rhcl`) 1.4.3、dns / limitador。**Kueue Operator と Leader Worker Set Operator は未導入** |
| Gateway API | `openshift-gateway` (GatewayClass) あり |
| モデル | 普通の Deployment で稼働 (OpenShift AI は未使用)。`ai-model-serving` ネームスペース |

モデルの現状:

| Deployment | 内容 | 状態 |
|---|---|---|
| `llama-gemma4-e2b` | llama.cpp (CPU)。AI チャットの `LLM_CHAT_*` | Running |
| `vllm-qwen4-35b-a3b` (+ `-2a`、`-2c`) | vLLM、GPU 4 枚 (`vllm-openai:qwen4`)。Coding Agent の `LLM_CODING_*` | GPU ノード 0 台のため Pending / 0 台 |
| `vllm-qwen3-32b` | 廃止済み (0 台) | 0 台 |

PVC: `model-storage` 80Gi、`model-storage-qwen4` 120Gi (gp3-model-fast)、`-2a`、`-2c`。

接続先 (orchestrator の環境変数): `LLM_CHAT_BASE_URL` / `LLM_CHAT_MODEL`、`LLM_CODING_BASE_URL` / `LLM_CODING_MODEL`、`LLM_CHAT_ALT_*`、`GPU_TARGETS` (Console の GPU 制御が、Deployment を直接 scale する)。

## 2. 選んだ方針: 3.5 を、2.25 を外してから入れ直す

理由:
- 2.25 → 3.x の正式な移行パスは、**3.3.2 以降** (2.25.4 以上から) と **3.5** (2.25.10 以上から) のみ。3.0〜3.2 と 3.4 には、道がない。
- 3.5 への移行は、2.25.10 以上が前提。カタログ上の 2.25 は 2.25.8 までで、入口に立てない。
- 3.3 は、対応表に OpenShift 4.22 の記載がなく (3.4 / 3.5 の表のみ)、長期サポート (EUS) でもない。
- 引き継ぐ利用データがないため、入れ直しの損失がほぼない。3.5 は 4.22 対応で、EUS (`eus-3.5`)。

出典:
- 移行パス: https://access.redhat.com/articles/7133758
- 対応構成: https://access.redhat.com/articles/7137904

## 3. 3.5 の公式ドキュメントで確認できたこと (Installing and uninstalling OpenShift AI Self-Managed 3.5、PDF)

- **対応 OpenShift**: 本文の要件は「OpenShift Container Platform 4.19 〜 4.20」(llm-d は 4.20 以上)。一方、Red Hat の対応構成の記事 (2026-12-12 更新) は、3.5 に対して 4.19.9+ / 4.20 / 4.21 / 4.22 / 5.0 と記載。**本文と記事が食い違う。DH は 4.22.24。** 記事の方が新しく具体的だが、導入前に、この不一致を、了承する必要がある。
- **チャンネル**: `stable-3.5` (7 か月のフル サポート)、`eus-3.5` (7 か月 + 延長サポート 11 か月)。`embedded` と `beta` は、新規では使わない。
- **Operator の導入 (CLI)**: ネームスペース `redhat-ods-operator`、OperatorGroup `rhods-operator` (AllNamespaces)、Subscription `rhods-operator` (`source: redhat-operators`、`sourceNamespace: openshift-marketplace`、`channel`、任意で `startingCSV`)。
- **前提**: `cluster-admin` で操作 (`kubeadmin` は不可)。Open Data Hub が、入っていないこと。既定のストレージクラスがあること (DH は `gp3-csi` が既定)。シングルノードは、32 CPU・128 GiB 以上 (DH は 1 ノード、32 CPU、約 123 GiB 表示 — 公称 128 GiB。ぎりぎり)。
- **KServe (モデル提供)** に必要な Operator: **cert-manager のみ** (DH は 1.21.0 導入済み)。
- llm-d (分散推論) には、cert-manager + Connectivity Link (導入済み) + **Leader Worker Set (未導入)**。Kueue を使う分散ワークロードは Kueue Operator (未導入)。今回の用途 (単一モデルの vLLM) では、どちらも不要。
- **DataScienceCluster は `apiVersion: datasciencecluster.opendatahub.io/v2`**。コンポーネント: `aipipelines`、`dashboard`、`feastoperator`、`kserve`、`kueue`、`ogx`、`mlflowoperator`、`modelregistry`、`ray`、`trainer`、`trainingoperator`、`trustyai`、`workbenches` (それぞれ `managementState: Managed` か `Removed`)。2.25 にあった `codeflare` / `datasciencepipelines` / `modelmeshserving` / `llamastackoperator` は、なくなっている。
- DSCInitialization は、導入手順には出てこない (Operator が自動で作る可能性があり、導入後に確認する)。

## 3.1 モデルの現状の起動方法 (フェーズ 3 の設計材料)

- `llama-gemma4-e2b`: llama.cpp (`ghcr.io/ggml-org/llama.cpp:server`)。起動時に Hugging Face から `ggml-org/gemma-4-E2B-it-GGUF` を取得し、`emptyDir` (`/cache`) に置く。ポート 8080、PVC なし。`--alias gemma4-e2b -c 16384 --threads 6 --jinja`。
- `vllm-qwen4-35b-a3b`: 内部イメージ `vllm-openai:qwen4`、PVC `model-storage-qwen4` を `/mnt/models` に、`/dev/shm` 16Gi、`--tensor-parallel-size=4 --max-model-len=65536 --enable-auto-tool-choice --tool-call-parser=qwen4 --reasoning-parser=qwen4`、ゾーン `us-east-2b` 固定、GPU 4 枚。
- 公式の「Configuring your model-serving platform」(3.5) は、ServingRuntime / InferenceService の構造と、ダッシュボードでのランタイム追加を説明するが、**モデルのデプロイ手順 (認証、エンドポイント名) は含まない** (別の文書「Deploying models」)。例の YAML は、knative / istio の注釈を含み、3.x の標準 (Raw) とは、合わない部分がある。

## 3.2 gemma4-e2b の試験結果と方針 (案 E)

- InferenceService (カスタムコンテナ、llama.cpp) で、Pod は動き、チャット応答も返った。
- ただし、(1) orchestrator の NetworkPolicy (`ai-agent-policy`) は、`ai-model-serving` の特定ラベルの Pod にだけ通信を許す。(2) KServe は、認証の付き添いコンテナ (kube-rbac-proxy、8443、TLS) を付け、`security.opendatahub.io/enable-auth: "false"` は、普通の InferenceService では、効かなかった (作成時に付けても同じ)。この注釈は、3.5 の資料では、LLMInferenceService のものとして説明されている。
- 方針 (案 E): **gemma4-e2b は、普通の Deployment のまま残す** (CPU のモデルで、OpenShift AI の機能を使わず、認証付きにする利点が小さいため)。試験用の InferenceService は、削除済み。
- 代案 (案 B、不採用): 認証ありのまま使う。orchestrator に、サービスアカウントのトークンとサービス CA を渡し、NetworkPolicy に 8443 を足す。

## 3.3 Qwen4 (GPU) を LLMInferenceService へ載せるための情報 (3.5 の llm-d の資料より)

- LLMInferenceService (`serving.kserve.io/v1alpha1`) は、vLLM が前提。`spec.model.uri` に、`pvc://<claim>/<path>`、`hf://...`、`s3://...`、`oci://...` を指定できる。
- 認証は、`security.opendatahub.io/enable-auth: "false"` を、LLMInferenceService に付けて、外せる (資料に記載)。
- Gateway / ルーター / スケジューラーの設定を伴う (`spec.router.{route,gateway,scheduler}`)。Connectivity Link は、導入済み。
- 実際の動作確認には、GPU ノード (現状 0 台) が要る。

## 4. まだ確認できていない事項

1. 3.5 で vLLM を KServe に載せる具体的な書き方 (ServingRuntime + InferenceService か、LLMInferenceService か) — 別の文書「Serving models」が必要 (フェーズ 3 の前に)。
2. DSCInitialization が自動作成されるか (フェーズ 2 の途中で確認)。

## 5. 手順 (案)


各フェーズの終わりに、結果を報告し、次のフェーズの承認を取る。

### フェーズ 0: 事前確認 (読み取りのみ)
- 0-1. 3.5 の公式ドキュメント (Installing and uninstalling) を読んで、導入の条件を確定した (3 章)。「Serving models」は、フェーズ 3 の前に、必要。
- 0-2. 現在の設定を、退避する (DataScienceCluster、DSCInitialization、HardwareProfile、dashboard の設定、`rhods-operator` の Subscription) — Secret は、値を保存しない。
- 0-3. 2.25 の移行アセスメント (`rhai-cli`) は、入れ直しのため不要だが、念のため、公式資料で、入れ直しの場合の注意点を確認する。
- 0-4. 現在動いているもの (`llama-gemma4-e2b` ほか) は、フェーズ 3 まで、そのまま動かし続ける (OpenShift AI を外しても、止まらない。普通の Deployment のため)。

### フェーズ 1: 2.25 の撤去 (取り消せない。承認必須)
- DataScienceCluster `default-dsc`、DSCInitialization `default-dsci` を削除する。
- Subscription `rhods-operator` と CSV を削除する。
- `redhat-ods-*` ネームスペースの片付け、残った CRD・Webhook の確認 (公式の順序に従う)。
- 影響: ダッシュボード、ワークベンチのコントローラーが、一時的に、なくなる。モデルの Deployment・AI チャットには、影響しない想定 (要・実行前の再確認)。

### フェーズ 2: 3.5 の導入 (承認必須)
- 必要な Operator を足す (未導入の Kueue、Leader Worker Set など。0-1 の結果による)。
- Subscription を作る: `redhat-ods-operator`、チャンネル `stable-3.5` (または `eus-3.5`)。承認は **Manual** にし、勝手な更新を防ぐ。
- DSCInitialization と DataScienceCluster を作る (dashboard + kserve)。

### フェーズ 3: モデルを OpenShift AI 上へ (承認必須。1 モデルずつ)
- 順序: (1) `gemma4-e2b` (CPU、AI チャット用) → (2) `qwen4-35b-a3b` (GPU、Coding Agent 用)。
- (1) では、同じモデルファイル (`model-storage` の PVC) を使い、OpenShift AI 側にデプロイして、新しい Service の URL で動作を確認してから、orchestrator の `LLM_CHAT_BASE_URL` を切り替える。切り替えは、`oc set env` の 1 コマンドで戻せる (戻し方を、実行前に提示)。
- (2) は、GPU ノードの確保が必要 (現状 0 台)。GPU のスケールは、実費・クォータが絡むため、別途、承認を取る。Console の GPU 制御 (`GPU_TARGETS`) は、Deployment を直接 scale する前提なので、InferenceService 化したあとの対象 (InferenceService の `minReplicas`、またはその下の Deployment) を、確認して直す必要がある (コード変更を伴う)。
- 古い Deployment は、新しい方で、確認が済んでから、止める。削除は、さらに別の承認を取る。

### フェーズ 4: 後始末と確認
- 旧 Deployment・Service の撤去 (承認必須)。
- AI チャット (「現在運用上問題となっている箇所はあるか？」)、Coding Agent の動作確認。
- Console の GPU 制御と、OpsManager の表示の確認。

## 6. リスクと戻し方

| リスク | 内容 | 戻し方 |
|---|---|---|
| 撤去後に、3.5 が入らない | 依存 Operator の不足、CRD の残り | 0-2 の退避から、2.25 を再導入できるが、2.25 は、カタログ上の最終版 (2.25.8) まで |
| モデルの切り替えで、チャットが止まる | 新 URL に、まだ応答できない | `oc set env` で、元の URL に戻す (旧 Deployment を、確認が済むまで、残すため) |
| GPU が確保できない | クォータ・在庫 | 現状と同じ (Pending)。OpenShift AI への移行とは、無関係 |
| Console の GPU 制御が、InferenceService の下で動かない | scale の対象が変わる | 旧 Deployment を残し、制御は、新しいものに、コード修正してから切り替える |
