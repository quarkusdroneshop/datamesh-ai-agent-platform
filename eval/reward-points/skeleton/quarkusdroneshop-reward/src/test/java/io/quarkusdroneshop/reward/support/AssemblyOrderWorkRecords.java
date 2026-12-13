package io.quarkusdroneshop.reward.support;

import java.io.IOException;
import java.io.InputStream;
import java.io.UncheckedIOException;

import org.apache.avro.Schema;
import org.apache.avro.generic.GenericData;
import org.apache.avro.generic.GenericRecord;

/**
 * テスト支援 (人が用意する)。dataproduct-assembly-order-work の Avro レコードを、
 * レジストリなしで組み立てる。スキーマは src/main/resources/avro/assembly-order-work.avsc。
 */
public final class AssemblyOrderWorkRecords {

    private static final Schema SCHEMA = load();

    private AssemblyOrderWorkRecords() {
    }

    public static Schema schema() {
        return SCHEMA;
    }

    /** workStatus は REQUESTED / IN_PROGRESS / FULFILLED。stockStatus は IN_STOCK で固定する。 */
    public static GenericRecord record(String itemId, String orderId, String item, String workStatus) {
        GenericRecord r = new GenericData.Record(SCHEMA);
        r.put("itemId", itemId);
        r.put("orderId", orderId);
        r.put("item", item);
        r.put("assemblyLine", "QDCA10");
        r.put("workStatus", new GenericData.EnumSymbol(SCHEMA.getField("workStatus").schema(), workStatus));
        r.put("stockQuantity", 10L);
        r.put("stockStatus", new GenericData.EnumSymbol(SCHEMA.getField("stockStatus").schema(), "IN_STOCK"));
        r.put("requestedAt", 1_700_000_000_000L);
        r.put("updatedAt", 1_700_000_001_000L);
        return r;
    }

    private static Schema load() {
        try (InputStream in = AssemblyOrderWorkRecords.class.getResourceAsStream("/avro/assembly-order-work.avsc")) {
            return new Schema.Parser().parse(in);
        } catch (IOException e) {
            throw new UncheckedIOException(e);
        }
    }
}
