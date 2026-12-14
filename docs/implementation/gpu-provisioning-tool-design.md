# チャットから GPU ノードを確保・解放するツールの設計

状態: 実装済み (2026-12-14)。作成日: 2026-12-13。

> **2026-12-14 の変更 (この設計からの差分)**
> - ツールは、`gpu_status` / `gpu_up` / `gpu_extend` / `gpu_down` の 4 つ (`tools/gpu/gpu_tools.py`、Workflow Agent)。`gpu_extend` を追加した。
> - 確保は、`coding_gpu.request_up` が作る ensure Job が行う。容量不足なら、`ENSURE_RETRY_MINUTES` 待って `ENSURE_MAX_ATTEMPTS` 回まで再試行する。
> - 確保先は、安い順の 9 候補 (g6e.12xlarge → g6e.24xlarge → p4d.24xlarge、各 3 AZ)。`GPU_TARGETS` (Orchestrator の env) が唯一の定義。
>   MachineSet は `quarkusdroneshop-ansible/script/gpu-machinesets.sh`、権限 (Role) は `aiagent-watcher.sh deploy` が、`GPU_TARGETS` から作る。
> - **第 2 優先 (3.1.1 の `g6e.2xlarge` + Qwen3) は、廃止した。** 1 枚 GPU の MachineSet (`-gpu`) と Qwen3 は、起動しない。
> - 延長・停止は、所有者が ensure (`coding-ensure`) のものだけを対象にする。人が手で増やしたものは、触らない。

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
