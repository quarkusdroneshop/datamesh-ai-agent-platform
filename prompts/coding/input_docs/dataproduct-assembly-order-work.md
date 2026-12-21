# dataproduct-assembly-order-work (入力の意味)

- 1 メッセージ = **1 明細 (itemId) の現在の状態**です。注文 (orderId) は、複数の明細 (複数のメッセージ) からなります。キーは itemId (upsert、同じ itemId は上書き)。
- 同じ itemId の状態は、REQUESTED → FULFILLED と、更新されて届きます (OUT_OF_STOCK は欠品)。値が null のメッセージ (削除マーカー) は、読み飛ばします。
- `orderItemCount`: その**注文の明細の総数**です。1 メッセージだけを見て、注文の完了は判定できません。
- **注文の完了** = 同じ orderId で、workStatus が FULFILLED の **itemId (重複なし)** の数が、orderItemCount に達したとき。
  そのため、orderId ごとに、FULFILLED を受けた itemId の集合 (Set) を、メモリに持って、数えます。同じ itemId の再配信は、数を増やしません。
- `orderTotal`: 注文全体の合計金額 (全明細の価格の合計)。明細ごとの `price` を足し合わせ直さず、orderTotal をそのまま使います。
- `loyaltyMemberId`: 会員 ID。会員でない注文は null (null のときは、何もしません)。
- 金額 (price / orderTotal) は decimal (bytes)。AvroFields.getDecimal で読みます (スケールはスキーマから)。
- 付与などの副作用は、注文の完了を判定したとき (orderId ごとに)、1 回だけ行います (orderId の処理済み集合を持つ)。
