package io.quarkusdroneshop.reward.support;

import static org.junit.jupiter.api.Assertions.assertEquals;

import org.apache.avro.generic.GenericRecord;
import org.junit.jupiter.api.Test;

/** 雛形の健全性だけを見る (Quarkus は起動しない)。ビルド環境と Avro スキーマの読み込みが通ることの確認。 */
class SkeletonSmokeTest {

    @Test
    void avroSchemaLoadsAndRecordBuilds() {
        GenericRecord r = AssemblyOrderWorkRecords.record("i-1", "o-1", "QDC_A101", "FULFILLED");
        assertEquals("o-1", r.get("orderId"));
        assertEquals("FULFILLED", r.get("workStatus").toString());
        assertEquals("AssemblyOrderWork", AssemblyOrderWorkRecords.schema().getName());
    }
}
