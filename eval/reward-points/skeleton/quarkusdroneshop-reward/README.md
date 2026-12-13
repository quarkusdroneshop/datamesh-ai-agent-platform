# quarkusdroneshop-reward (評価用の雛形)

小型モデル評価 (`docs/implementation/coding-agent-small-model-evaluation.md`) の段階 C-2 で、
coding エージェントに渡す、**人が用意した雛形**。仕様は `specs/trial/reward-points.yaml`。

## 人が用意したもの (coding エージェントは、変更しない)

| ファイル | 内容 |
|---|---|
| `pom.xml` | 依存とプラグイン (Quarkus 4.0.1、Java 21、Avro + Apicurio、Panache、smallrye-testing) |
| `src/main/resources/application.properties` | チャンネル名・トピック名・接続先 (環境変数)・テスト用のインメモリ切り替え |
| `src/main/resources/avro/assembly-order-work.avsc` | 入力 `dataproduct-assembly-order-work` の Avro スキーマ (データプロダクトからのコピー) |
| `src/test/java/.../support/AssemblyOrderWorkRecords.java` | Avro レコードをレジストリなしで組み立てるテスト支援 |
| `src/test/java/.../support/SkeletonSmokeTest.java` | 雛形の健全性の確認 (これが通ることが、評価の出発点) |

## coding エージェントが書くもの

- `io.quarkusdroneshop.reward.domain` : 付与の判定 (金額・会員・全明細の完了)、ポイント計算 (切り捨て)、付与済みの記録 (Panache)
- `io.quarkusdroneshop.reward.infrastructure` :
  - `OrdersInDeserializer` (orders-in の JSON)
  - `AssemblyOrderWorkDeserializer` (Avro `GenericRecord` -> ドメインの値。`apicurio` の `AvroKafkaDeserializer` を使う)
  - 2 つの入力の `@Incoming`、出力 `reward-points-granted` への送信
- テスト: 仕様の PRE-* / POST-* / 受け入れ例に対応するもの。**クラス名は `*Test` で終えること** (そうでないと surefire が実行しない)。
  メソッド名かコメントに仕様 ID (`POST-1` など) を含める。

## 守ること

- チャンネル名・トピック名・接続先を、変えない (`application.properties` は、雛形のまま)。
- URL・認証情報を、コードに書かない。
- ビジネスロジックは、`domain` に置く。`infrastructure` には、入出力の変換だけを置く。
- Avro のレコードからドメインの値への変換は、**レジストリなしでテストできる**ように、
  `GenericRecord` を受ける純粋な関数にする (`AssemblyOrderWorkRecords.record(...)` で入力を作れる)。

## 確認済み / 未確認

- 確認済み: `mvn -o test` (オフライン、Java 24) で、`SkeletonSmokeTest` が通る。
- 未確認: `@QuarkusTest` を、この雛形に、実装を足した状態で起動できるか (デシリアライザ未実装の間は、起動しない可能性がある)。
