# reward-points 評価の素材

小型モデル評価 (`docs/implementation/coding-agent-small-model-evaluation.md`) の段階 C-2 の素材。
仕様は `specs/trial/reward-points.yaml` (承認済み)。

| ディレクトリ | 内容 |
|---|---|
| `skeleton/quarkusdroneshop-reward/` | **モデルに渡す雛形**。pom・設定・Avro スキーマ・テスト支援だけ。実装は無い |
| `reference/quarkusdroneshop-reward/` | **正解の参照実装** (人 + Claude が作成)。雛形に実装とテストを足したもの。**モデルには見せない** |

## 参照実装の検証結果 (2026-12-13、オフライン、Java 24)

`mvn -o test`: **15 件すべて成功** (受け入れ例 8 件の `@QuarkusTest`、変換 4 件、ポリシー 2 件、雛形の確認 1 件)。
これで、仕様が実装可能であること、雛形で `@QuarkusTest` (入力 2 + 出力 1 のインメモリ・コネクター) が動くことを確認した。

### テストの実効性 (事後条件を破る欠陥を 1 つずつ入れて、落ちるか)

参照実装のテストは、入れた欠陥 7 件を、すべて検出した。生成されたテストの実効性を測るときの基準になる。

| # | 欠陥 (参照実装に対する変更) | 検出したテスト |
|---|---|---|
| M1 | しきい値を `>= 100` から `> 100` にする (PRE-1) | `example2` (100.00)、`RewardPolicyTest.PRE_1` |
| M2 | 切り捨て (FLOOR) を四捨五入 (HALF_UP) にする | `example4` (119.99)、`RewardPolicyTest.POST_1` |
| M3 | 付与済みの確認を外す (PRE-3) | `example7` (再配信) |
| M4 | 全明細の完了を待たない | `example6` |
| M5 | 会員の確認を外す (PRE-2) | `example5` |
| M6 | 付与済みを記録しない (POST-2) | `example1`、`example7` |
| M7 | orders-in より先に届いた完了を捨てる (到着順) | `example8` |

欠陥の変更は、`RewardPolicy.java` / `RewardService.java` の 1 行の置換 (置換スクリプトは評価ハーネスで用意する)。

## 評価で観察する、既知の落とし穴

- **Quarkus 4 は Jackson 3 (`tools.jackson`) の `ObjectMapper` を Bean として提供する。** Jackson 2 の `com.fasterxml...ObjectMapper` を `@Inject` すると、
  起動時に `UnsatisfiedResolutionException` になる (参照実装の作成中に、実際に起きた)。
  既存コード (counter) は `new ObjectMapper()` を直接作っている。
  モデルの学習データは、Quarkus 4 より古いと考えられるため、同じ誤りをする可能性が高い。**雛形の README には、ヒントとして書いていない**
  (既存コードを読んで、気づけるかを見るため)。
- 雛形の `*Test.java` 命名規則 (surefire が、それ以外を実行しない) は、README に書いてある。
- 参照実装の同時実行の制御は、`synchronized` (単一インスタンス前提)。複数インスタンスでは、足りない (コメントに明記)。

## 限界

- Avro の読み込み (`AssemblyOrderWorkDeserializer`) は、実際の Apicurio では、テストしていない。変換 (`ItemWork.from`) だけを、テストしている。
- Kafka は、インメモリ・コネクターで代替している (実際のブローカーでの動作は、未確認)。
