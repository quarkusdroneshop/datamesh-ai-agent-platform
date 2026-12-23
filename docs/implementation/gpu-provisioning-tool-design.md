# チャットから GPU ノードを確保・解放するツールの設計

状態: 実装済み (2026-12-14)。作成日: 2026-12-13。

> **2026-12-14 の変更 (この設計からの差分)**
> - ツールは、`gpu_status` / `gpu_up` / `gpu_extend` / `gpu_down` の 4 つ (`tools/gpu/gpu_tools.py`、Workflow Agent)。`gpu_extend` を追加した。
> - 確保は、`coding_gpu.request_up` が作る ensure Job が行う。容量不足なら、`ENSURE_RETRY_MINUTES` 待って `ENSURE_MAX_ATTEMPTS` 回まで再試行する。
> - 確保先は、安い順の 9 候補 (g6e.12xlarge → g6e.24xlarge → p4d.24xlarge、各 3 AZ)。`GPU_TARGETS` (Orchestrator の env) が唯一の定義。
>   MachineSet は `quarkusdroneshop-ansible/script/gpu-machinesets.sh`、権限 (Role) は `aiagent-watcher.sh deploy` が、`GPU_TARGETS` から作る。
> - **第 2 優先 (3.1.1 の `g6e.2xlarge` + Qwen3) は、廃止した。** 1 枚 GPU の MachineSet (`-gpu`) と Qwen3 は、起動しない。
> - 延長・停止は、所有者が ensure (`coding-ensure`) のものだけを対象にする。人が手で増やしたものは、触らない。

> **2026-12-23 の追記 (設計のみ。未実装)**: 米国で GPU が取れないときに、APAC のリージョンの単体 EC2 に切り替える設計を、末尾の「7. APAC の EC2 への切り替え」に書いた。シェル側 (`quarkusdroneshop-ansible` の `gpu-acquire.sh` / `gpu-ec2-vllm.sh` / `gpu-iam.sh`) は実装済み。

## 1. 目的

AI チャットからエージェントに頼んで、vLLM 用の GPU ノードを起動・停止できるようにする。
いまは、GPU の確保は watcher (CronJob) の内部処理か、人が `oc` で行う手作業に限られる。

## 2. 現状 (2026-12-13 に、読み取りと実機で確認した事実)

### 2.1 起動ロジックの所在
- `agent/watcher/watcher.py` の `node_up()` / `node_down()` が、GPU ノードの確保と解放を行う。
  - `GPU_TARGETS` (MachineSet:Deployment の組、先頭から順) を AZ ごとに試す。
    7pfxz の設定は `2a → 2c-g6e → 2b` の順 (`ocp-bxfrr-gpu-us-east-2a:vllm-qwen4-35b-a3b-2a`, ...)。
  - MachineSet を 1 にし、Deployment も先に 1 にして (ノードが来るまで Pending)、イメージ取得とモデル読み込みを前倒しする。
  - 容量不足など (`InsufficientInstanceCapacity` / `VcpuLimitExceeded` / `InstanceLimitExceeded`) を、
    Machine の状態欄と **Warning イベントの両方**から検出し、60 秒以降は待たずに次の AZ へ移る。
  - 所有者の注釈 `datamesh-watcher/owner` を付け、他のジョブが増やした MachineSet は解放しない。
- チャットの Orchestrator から呼ぶ入口は無い。Console が受けるのは、停滞の通知 (`/api/watch/gpu-stall`) だけ。

### 2.2 エージェントのツールとポリシー
- Workflow Agent に `scale_deployment` / `restart_deployment` / `apply_manifest` がある。いずれも承認が必要で、`policy.py` で `admin_only`。
- **MachineSet を操作するツールは無い。** Deployment だけ 1 にしても、GPU ノードが無ければ Pod は Pending のまま。
- 承認の流れ: 応答に「承認」の語を含めて確認を求め、承認の返信を受けてから実行する。

### 2.3 権限 (RBAC)。名前を限定して、すでに付与されている
`ai-agent-sa` (Orchestrator と watcher が共用) の権限:

| 対象 | 変更できる | 変更できない |
|---|---|---|
| MachineSet (`openshift-machine-api`) | `ocp-bxfrr-gpu-us-east-2a` / `2b` / `2c-g6e` (すべて `g6e.12xlarge`) | `2a-gpu` (`g6e.2xlarge`)、`2c` (`p5.4xlarge`) |
| Deployment の scale (`ai-model-serving`) | `vllm-qwen4-35b-a3b` ほか Qwen4 系 | `vllm-qwen3-32b` |
| Machine / Event の読み取り、Node の読み取り | 可 | |

つまり、**Qwen4 (4GPU) の確保に必要な権限は、すでにある。** 新しい対象を扱うときだけ、名前を追加する。

### 2.4 実測 (2026-12-13、7pfxz)
- `g6e.12xlarge` を 2a / 2b / 2c で、14:23 と 15:03 の 2 回試した。**6 回すべて `InsufficientInstanceCapacity`**。
- `p5.4xlarge` (2c) は、11 秒で容量不足。
- `g6e.2xlarge` (2a) は、11 秒でインスタンスが起動した。
- 容量不足は、Machine の `phase` には出ず、`FailedCreate` の Warning イベントにだけ出る。phase は `Provisioning` のまま。
- 新ノードの参加から、GPU が Pod に割り当て可能になるまで、約 5〜7 分 (GPU オペレーターの初期化)。その間、Pod は `Insufficient nvidia.com/gpu` で Pending。
- 手作業の最初のスクリプトは、状態欄だけを見ていて、容量不足を 10 分以上見逃した (watcher は、イベントも読むので、この問題は無い)。

## 3. 設計

### 3.1 ツール
Workflow Agent に、3 つのツールを追加する。

| ツール | 種別 | 内容 |
|---|---|---|
| `gpu_status` | 読み取り | GPU ノード数 (Ready かつ GPU 認識済み)、各 MachineSet の replicas と所有者、vLLM Deployment の replicas / ready、起動時刻、自動停止の期限、直近の失敗理由 |
| `gpu_up(model, hours)` | 変更 (承認、admin のみ) | `model` (例: `qwen4-35b-a3b`) に対応する (MachineSet, Deployment) の組を、AZ の順に試して確保する。`hours` は自動停止までの時間 |
| `gpu_down` | 変更 (承認、admin のみ) | 自分が確保した MachineSet と Deployment を 0 に戻す。所有者が別なら拒否 |

`model` と (MachineSet, Deployment) の対応は、watcher と同じ `GPU_TARGETS` 形式の設定を共有する。コードに書かない。

### 3.1.1 GPU プラン (確保先の優先順)。ウォッチャーとチャットで共有する
2026-12-13 に実際に取れた `g6e.2xlarge` (2a) を、第 2 優先の確保先として含める。
プランは 1 か所の設定 (`GPU_TARGETS` の拡張) に置き、watcher とチャットのツールが同じものを読む。

| 優先 | MachineSet | タイプ / GPU | vLLM Deployment | モデル | 備考 |
|---|---|---|---|---|---|
| 1 | `ocp-bxfrr-gpu-us-east-2a` | g6e.12xlarge / 4 | `vllm-qwen4-35b-a3b-2a` | qwen4-35b-a3b | 2026-12-13 は容量不足 |
| 1 | `ocp-bxfrr-gpu-us-east-2c-g6e` | g6e.12xlarge / 4 | `vllm-qwen4-35b-a3b-2c` | qwen4-35b-a3b | 同上 |
| 1 | `ocp-bxfrr-gpu-us-east-2b` | g6e.12xlarge / 4 | `vllm-qwen4-35b-a3b` | qwen4-35b-a3b | 同上 |
| 2 | `ocp-bxfrr-gpu-us-east-2a-gpu` | g6e.2xlarge / 1 | `vllm-qwen3-32b` | qwen3-32b | **2026-12-13 に取得できた**。モデルが Qwen3 に変わる |

- **第 2 優先は、モデルが変わる。** 4GPU 用の Qwen4 は、1GPU (48GB) に載らない。1GPU で動くのは、1GPU 用に設定済みの `vllm-qwen3-32b` (Qwen3-32B) だけ。
  このため、`GPU_TARGETS` は (MachineSet, Deployment) の 2 つ組から、**(MachineSet, Deployment, モデル名) の 3 つ組**に拡張する。
  watcher は、いまモデル名を `VLLM_MODEL` の 1 つで固定しているため、確保できた組のモデル名を、以降の呼び出しに使うよう直す。
- **品質の差を黙って受けない。**
  - watcher: 第 2 優先で確保した場合、判定結果の `note` に、使ったモデル名を残す (既存の Claude API のときの注記と同じ方式)。
  - チャット: 第 1 優先がすべて取れなかったとき、「Qwen3-32B (1GPU) なら取れる可能性があります。モデルが変わりますが、進めますか」と、**確認してから**第 2 優先を試す。承認文に、モデルの変更と課金を書く。
- **除外するもの:** `ocp-bxfrr-gpu-us-east-2c` (`p5.4xlarge`)。2026-12-13 は、11 秒で容量不足。また、Deployment が 4GPU 前提で、1GPU 用の設定が無い。取れるようになり、用の Deployment を用意したら、第 3 優先に加える。
- **前提 (未確認):** `vllm-qwen3-32b` が、`g6e.2xlarge` で実際に Ready になること。重みが量子化済みかは、起動の結果で確かめる (2026-12-13 に、起動を試験中)。確認できるまで、第 2 優先は「暫定」とする。

### 3.2 実行方式: 非同期にする
確保には、10〜40 分かかりうる。チャットの 1 回の応答で待たない。

1. `gpu_up` は、承認後に、**要求を登録して、すぐ返る** (「要求を受け付けました。進捗は gpu_status で確認できます」)。
2. 実際の確保は、watcher のコード (`node_up()`) を再利用した Job が行う。チャットの切断や Orchestrator の再起動に影響されない。
3. 進捗は、MachineSet / Deployment の注釈 (状態、試行中の AZ、失敗理由) に書き、`gpu_status` が読む。
4. 全 AZ で失敗したら、各 AZ の理由 (容量不足など) と、代替案を、`gpu_status` の結果に残す。

代替案としては、Orchestrator 内のバックグラウンドスレッドも考えられるが、再起動で途中経過が失われるため採らない。

### 3.3 自動停止 (課金の安全策)
GPU は、借りている間、課金される。チャットで起動したまま忘れる事故を防ぐ。

- `gpu_up` は、MachineSet に期限の注釈 `datamesh-watcher/expires-at` を付ける。既定 4 時間、上限 12 時間 (設定で変更)。
- 定期実行の Job (reaper) が、期限切れの MachineSet と Deployment を 0 に戻す。reaper は、チャットとは独立に動く。
- `gpu_up` の応答と `gpu_status` に、期限を必ず表示する。延長は、`gpu_up` の再実行 (承認つき) で行う。
- 解放に失敗したら、Console に通知する (課金が続くため)。

### 3.4 失敗時の返答
全 AZ で確保できなかったとき、チャットは次を返す。
- 試した AZ とインスタンスタイプ、各々の理由 (容量不足など)。
- 取れる可能性のある代替 (別タイプの MachineSet がある場合、時間をおいた再試行)。
- 代替のうち、権限が無いもの (2.3 の「変更できない」) は、その旨と、追加に必要な操作。

### 3.5 ポリシー
- `gpu_up` / `gpu_down` を、`DEFAULT_POLICY["admin_only"]` に加える。`code-writer` ロールには許さない。
- 承認の手順は、既存と同じ (応答に「承認」を含め、承認の返信後に実行)。承認文には、**対象の MachineSet、インスタンスタイプ、期限、課金が始まること**を書く。

### 3.6 権限の追加
- 既存の権限で、`g6e.12xlarge` の 3 つと Qwen4 系 Deployment は扱える。**追加は不要。**
- **GPU プランの第 2 優先 (3.1.1) を使うには、次の 2 つの名前を足す必要がある** (どちらも、いまの権限に無い):
  - `openshift-machine-api` の Role (`datamesh-watcher-node-az` など) の MachineSet の `resourceNames` に、`ocp-bxfrr-gpu-us-east-2a-gpu` (`machinesets` と `machinesets/scale`)。
  - `ai-model-serving` の Role (`datamesh-watcher-gpu-az` など) の Deployment の `resourceNames` に、`vllm-qwen3-32b` (`deployments/scale`)。
  - ワイルドカードは使わない。
- `2c` (`p5.4xlarge`) は、プランに含めないので、権限も足さない。
- reaper の Job も、同じ ServiceAccount と権限で動かす。権限の拡大は、これ以上しない。

## 4. 安全性の規則

| 規則 | 内容 |
|---|---|
| 二重起動の防止 | 既に replicas が 1 以上の MachineSet は、重ねて増やさない。待つだけで、解放もしない |
| 所有者 | 注釈で所有者を記録する。解放は所有者だけが行う (手動 `oc` による起動は `claude-manual` などの名前を付ける運用) |
| 台数の上限 | 同時に確保するのは 1 組まで |
| 監査 | `gpu_up` / `gpu_down` / 自動停止を、既存の監査ログに残す (実行者、承認者、対象、期限) |
| 外部 API への切り替え | GPU が取れないときに、Claude API へ自動で切り替えない。仕様やコードが外部に出るため、人の判断にする |

## 5. 実装の順序

1. `watcher.py` の確保・解放を、ツールからも使える形に分ける (副作用のある関数と、状態の読み取りを分離)。単体テストは、Kubernetes API をモックして、容量不足の検出、AZ の切り替え、所有者の扱いを確かめる。
2. `gpu_status` (読み取り) を先に作り、実機で確認する。
3. reaper を作り、期限切れで 0 に戻ることを確認する (期限を短くして)。
4. `gpu_up` / `gpu_down` を作り、policy と承認を通す。
5. 実機で、容量不足の経路 (今日の実測で再現済み) と、確保の成功の経路 (取れたとき) を確認する。
6. チャットの文面 (承認文、失敗時の返答) を整える。

## 6. 未確定・要確認

- watcher の CronJob の失敗した Job (3 日前、2.5 日前、2 日前) の原因。確保が動くかどうかの実績が、まだ確認できていない。
- 既定の自動停止の時間 (4 時間で良いか)。
- `gpu_up` の既定のモデルは Qwen4 (第 1 優先)。第 2 優先の Qwen3-32B は、`g6e.2xlarge` で Ready になるかを確認してから、プランを確定する。
- watcher の `GPU_TARGETS` を 3 つ組に拡張する変更 (CronJob の環境変数と、`watcher.py` の `_parse_targets()` / `_use_deploy()` / `VLLM_MODEL` の扱い)。これはクラスタと watcher のコードの変更なので、実施はあなたの判断による。
- Job の起動を、Orchestrator から行う方法 (ServiceAccount に Job の作成権限が要る。これは権限の追加になる)。注釈の要求を、watcher の CronJob が拾う方式なら、権限の追加は不要。
- 課金の単価の表示 (承認文に出すか)。単価は、環境ごとの設定値にする。実測や推測の値は、書かない。

## 7. APAC の EC2 への切り替え (設計。2026-12-23。未実装)

### 7.1 目的と前提
- 米国のクラスターで、`GPU_TARGETS` の全候補が容量不足のとき、APAC のリージョンの**単体の EC2** で、同じ Qwen4-35B-A3B-FP8 を動かして使う。
- OpenShift のクラスターは 1 つのリージョンにしか置けないため、別リージョンのノードは足せない。LLM は HTTP の API で呼ぶだけなので、クラスターの外に置く。
- シェル側は実装済み (`quarkusdroneshop-ansible`):
  - `script/gpu-ec2-vllm.sh`: リージョン → タイプ → AZ の順に EC2 を試す。vLLM と Caddy (TLS) を、起動時の初期化で立てる。API キーは自動生成。`ENSURE_HOURS` で自動終了。
  - `script/gpu-acquire.sh`: 米国 (`gpu-setup.sh node`) → APAC (`gpu-ec2-vllm.sh up`) の順。
  - `script/gpu-iam.sh`: AI Agent 用の専用 IAM ユーザーと、DH の Secret `ai-agent-platform/aws-gpu-agent` を作る。
- この節は、同じことを、AI Agent (ensure Job とチャットのツール) が行うための設計。

### 7.2 確保の順序
1. 米国: `GPU_TARGETS` の全候補 (g6e.12xlarge → g6e.24xlarge → p4d.24xlarge、各 AZ) を、1 周試す。
2. 全部だめなら、**待たずに**、APAC のリージョンを順に試す (既定のリージョン: 東京 → 大阪 → ソウル → シンガポール → シドニー → ムンバイ。タイプは、米国と同じ順)。
3. APAC もだめなら、`ENSURE_RETRY_MINUTES` 待って、1 から繰り返す (`ENSURE_MAX_ATTEMPTS` 回まで)。
- 現在の既定は、米国だけで 20 分おき 6 回 (約 2 時間) 再試行する。APAC を足すと、2 時間待ってから切り替えることになり、遅い。そのため、「米国を 1 周してだめなら、APAC を 1 周」を 1 回の試行とし、その試行を `ENSURE_MAX_ATTEMPTS` 回まで繰り返す。
- APAC を使わない設定 (`ENSURE_APAC=0`、既定は、Secret `aws-gpu-agent` があるときだけ有効) を用意する。

### 7.3 接続先の受け渡し (核心)
米国の確保は、固定の Service (`vllm-qwen4…:8000`) を使う。APAC の EC2 は、起動のたびに、接続先 (`https://<公開 IP>.sslip.io/v1`) とキーが変わる。Coding Agent は、いま、接続先を環境変数 `LLM_CODING_BASE_URL` で、起動時に 1 回だけ読む (`agent/common/llm.py` の `_endpoint`)。

- ensure Job は、確保したら、Secret `ai-agent-platform/gpu-llm-remote` に書く: `base_url` / `model` / `api_key` / `region` / `instance_id` / `security_group` / `expires_at` / `owner=coding-ensure`。
- `_endpoint("coding")` は、呼ぶたびに (60 秒のキャッシュ付きで)、次の順に決める。
  1. 米国の Deployment が Ready なら、従来どおり `LLM_CODING_BASE_URL`。
  2. そうでなく、`gpu-llm-remote` があり、期限内で、応答するなら (`_alive`)、その `base_url` / `api_key`。
  3. どちらもだめなら、従来のフォールバック (Qwen3 が応答すれば Qwen3)。
- Secret は、環境変数ではなく、API (または、マウントしたファイル) から読む。環境変数は、起動時に固定されるため。
- `coding_using_fallback` と `coding_max_len` も、同じ決め方に合わせる (APAC のときの文脈長は、`LLM_CODING_MAX_LEN` と同じ 65536)。

### 7.4 状態の表示
- `coding_gpu.status()` の `ready` に、`location` (`us` または `apac`) を足す。APAC のときは、`region` / `instance_id` / `expires_at` も。
- `gpu_status` (チャット) は、APAC のインスタンスも、「確保している GPU」として表示し、**自動停止の期限**を出す。
- `gpu_extend` は、APAC のときは、`gpu-llm-remote` の `expires_at` を延ばすだけでは足りない (EC2 は、起動時に `shutdown -h +<時間>` を設定している)。APAC のインスタンスは、延長できない。必要なら、新しく確保し直す (承認文に、そう書く)。

### 7.5 停止
- 期限が来たら、`reap_expired` が、EC2 を終了し (`TerminateInstances`)、セキュリティグループを削除し、`gpu-llm-remote` を消す。対象は、タグ `Project=droneshop-gpu-llm` で、Secret に記録した `instance_id` のものだけ。
- `gpu_down` も、同じ。米国の MachineSet と、APAC の EC2 の両方を対象にする (所有者が ensure のものだけ)。
- 二重の安全策として、EC2 自身が、`ENSURE_HOURS` で終了する (`shutdown -h` と、終了時の動作 terminate)。Job や Secret が失われても、課金は残らない。
- 終了に失敗したら、Console に通知する (課金が続くため。米国側と同じ扱い)。

### 7.6 AWS の認証情報
- 使うのは、`gpu-iam.sh` が作る専用の IAM ユーザーのキー (Secret `aws-gpu-agent`) だけ。**クラスターに保存されている AWS の認証情報 (`kube-system/aws-creds`) は、使わない。**
- 権限は、APAC のリージョンだけ。起動と SG の作成のほかは、タグ付きのものだけを終了・削除できる。
- キーを渡す先は、**ensure Job だけ** (CronJob のテンプレートから作る Job に、`secretKeyRef` (`optional: true`) で足す)。Orchestrator の Pod には、渡さない (チャットのプロンプトインジェクションで、AWS が操作されるのを防ぐ)。
- ensure Job は、`gpu-llm-remote` を書くために、Secret の作成・更新・削除の権限が要る。名前を `gpu-llm-remote` に限定した Role を、`ai-agent-platform` に足す (ワイルドカードは使わない)。

### 7.7 実装の方法
- AWS の操作は、Python の `boto3` で書く (テストで、`botocore` をモックしやすい)。**Job のイメージに `boto3` があるかは、未確認** (依存の定義ファイルが見つからなかった)。無ければ、イメージに足す。ビルドと配布が要る。
- `gpu-ec2-vllm.sh` の起動時の初期化 (user-data) は、同じ内容を、Python からも渡す。**2 か所に同じ内容が重複する**ので、user-data のテンプレートを、1 つのファイルに置き、シェルと Python の両方が読む形にする (どちらも、このリポジトリから読めるよう、`datamesh-ai-agent-platform` 側にも、同じファイルを置く)。

### 7.8 安全性の規則 (4 章への追加)

| 規則 | 内容 |
|---|---|
| 同時に 1 か所 | 米国の MachineSet と APAC の EC2 を、同時には、確保しない。どちらかがあれば、`gpu_up` は、何も作らない |
| 台数 | APAC は、1 インスタンスまで |
| 上限 | `ENSURE_MAX_HOURS` (既定 12) を超えない |
| 外部 API | APAC の EC2 は、**自分の AWS アカウント内**で、自分の IAM で動くものであり、4 章の「外部 API への自動の切り替えをしない」の対象ではない。ただし、コードや仕様は、国外のリージョンに送られる。**承認文に、リージョンを書く** |
| 承認文 | リージョン、インスタンスタイプ、期限、課金が始まること、米国で確保できなかったこと。取得できたタイプと単価は、実際の値を、表示する (推測の値は、書かない) |
| 認証情報 | 7.6 のとおり。ensure Job だけ |

### 7.9 テスト
- 単体 (`tests/unit`): `boto3` をモックして、(1) 米国が全部だめなら、APAC に進む、(2) 米国で取れたら、APAC を試さない、(3) 容量不足 (`InsufficientInstanceCapacity`) は、次の AZ に進む、(4) 全部だめなら、失敗で終わり、何も残さない、(5) 期限切れで、タグ付きのものだけを終了する、(6) `_endpoint` が、Secret の有無と期限で、正しく切り替わる。
- 実機: クラスターの再作成後に、短い期限 (`ENSURE_HOURS=1`) で、`g6e.12xlarge` を 1 台だけ起動して確認する (承認のあと)。モデルのダウンロード時間は、実測する (起動時の初期化は、実際の EC2 では、未確認)。

### 7.10 未確定・要確認
- Job のイメージの `boto3` の有無。
- `sslip.io` (公開 IP を、そのままホスト名にする、外部の DNS サービス) に、TLS の証明書の発行 (Let's Encrypt、ポート 80 と 443) が依存している。自前のドメイン (Route 53 など) に替える案もある。
- 起動の所要時間: モデル (約 60 GB) のダウンロードと、vLLM の起動に、数十分かかる。米国の「10〜40 分」より、長くなる可能性がある。EBS のスナップショットで、短くできる (未検討)。
- 遅延: 米国のクラスターから、APAC を呼ぶと、片道 100〜150 ms 増える。ツール呼び出しの往復が多い Coding Agent では、効く。`CODING_MAX_TOOL_ITERATIONS` の見直しが、要るかもしれない。
- IAM ユーザーのキーの更新 (ローテーション) の運用。
- 実装の順序: (1) `_endpoint` の切り替え (Secret の読み取り) と単体テスト、(2) `boto3` での確保・終了と単体テスト、(3) ensure Job と reaper への組み込み、(4) `gpu_status` / `gpu_down` の対応、(5) 権限 (Role) と Job への Secret の追加、(6) 実機での確認。

### 7.11 実装での決定と、残る前提 (2026-12-23 実装)
実装 (ブランチ `feat/gpu-apac-fallback`) で、7.1〜7.10 から変えた点と、まだ満たされていない前提。

- **AWS の認証情報は、ensure Job と remote-down Job だけ**に渡す (`coding_gpu._aws_env`。Secret `aws-gpu-agent`、`optional: true`)。定期実行 (CronJob) には、渡さない。
  - このため、定期実行の `reap_expired` は、期限が切れた記録 (Secret) を**消すだけ**で、EC2 は終了しない (EC2 は、起動時の `shutdown -h` で、自分で終了する)。AWS の認証情報があるときだけ、終了も行う。
  - チャットの `gpu_down` は、`WATCHER_MODE=remote-down` の Job を作り、その Job が EC2 を終了する。Orchestrator 自身は、AWS を操作しない。
- **権限**: Role `coding-gpu-remote` (`deployment/kustomize/base/coding-gpu-rbac.yaml`)。Secret `gpu-llm-remote` の `get/update/patch/delete` は名前を限定する。`create` だけは、RBAC で名前を限定できず、`ai-agent-platform` の Secret を作る権限を持つ (読めはしない)。避けるには、空の Secret を先に置き、`update` だけにする方法がある (Argo CD の差分の扱いに注意)。
- **イメージ**: `agent/requirements.txt` に `boto3==1.38.23` を足した。**ensure Job のイメージの再ビルドと配布が要る。** 配布するまでは、`boto3` が無く、APAC への切り替えは失敗する (米国の確保には、影響しない)。
- **起動時の初期化 (user-data)**: 7.7 のテンプレートの共有は、見送り、`gpu_remote.user_data` に、シェルと同じ内容を複製した。変更するときは、両方を直す (テストが、主要な行を確かめる)。
- **NetworkPolicy (未対応。適用前に、判断が要る)**: `ai-agent-policy` (Orchestrator) と、watcher の Pod の egress は、許可した宛先に限られている。次が通らない。
  1. ensure Job から、AWS の API (`ec2.<リージョン>.amazonaws.com`、`ssm.<リージョン>.amazonaws.com`、443)。
  2. ensure Job と Orchestrator から、APAC の EC2 (443)。**起動のたびに IP が変わる**ため、IP の許可リストでは、書けない。
  - 満たすには、これらの宛先への、443 の egress を広げる必要がある (NetworkPolicy の緩和)。案: (a) 443 を全宛先に許可する (簡単だが、広い)。(b) NetworkPolicy は 443 を広く許可し、OpenShift の EgressFirewall で、DNS 名 (`*.amazonaws.com`、`*.sslip.io`) に絞る (対応するバージョンか、要確認)。(c) クラスター内に固定の出口 (プロキシ) を置き、そこだけを許可する。
  - **これはセキュリティ設定の緩和なので、あなたの判断なしには、適用しない。** それまでは、APAC への切り替えは、クラスター上では動かない (単体テストと、シェル側の `gpu-acquire.sh` は、影響を受けない)。
- チャットの Qwen4 優先 (`_candidates`) は、APAC の接続先を見ない (Coding Agent の `_endpoint("coding")` だけが、APAC を使う)。

### 7.12 NetworkPolicy の方針 (2026-12-23 決定)
7.11 の案のうち、**案 (b) で進める**: NetworkPolicy は 443 の外向きを広く許可し、OpenShift の EgressFirewall で、宛先を DNS 名に絞る。
- 絞る宛先 (案): `ec2.<リージョン>.amazonaws.com` / `ssm.<リージョン>.amazonaws.com` (APAC のリージョンのみ)、`*.sslip.io` (APAC の EC2 の接続先)。
- 対象の Pod: ensure / remote-down の Job (`datamesh-watcher`)、Orchestrator (`ai-agent-orchestrator`)。ほかの Pod の通信は、変えない。
- **未実施 (クラスターの再作成中のため)。** 再作成後に、次を確認してから、manifest を作る。
  1. OpenShift のバージョンと、ネットワークプロバイダー (OVN-Kubernetes か)。EgressFirewall の DNS 名のワイルドカード (`*.amazonaws.com` のような形) に、対応しているか。対応しなければ、リージョンごとの完全なホスト名を、列挙する。
  2. EgressFirewall は、namespace の単位で、Pod を選べない。`ai-agent-platform` 全体に効くため、既存の通信 (Kafka、各サイトの API、Console など) を、塞がないことを確認する (最後に、`Deny` の規則を置かない設計にするか、必要な宛先を、すべて Allow に並べる)。
  3. `sslip.io` は外部のサービス。依存を避けるなら、自前のドメインに替える (7.10)。
- 適用は、`oc diff` で差分を見せ、あなたの承認を得てから行う。
