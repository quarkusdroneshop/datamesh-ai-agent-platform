package io.quarkusdroneshop.reward.domain;

import org.apache.avro.generic.GenericRecord;

/** dataproduct-assembly-order-work の 1 レコード (明細の組立状況)。FR-2。 */
public record ItemWork(String itemId, String orderId, String workStatus) {

    public static final String FULFILLED = "FULFILLED";

    /** Avro の GenericRecord から作る (レジストリ不要で、テストできる)。 */
    public static ItemWork from(GenericRecord record) {
        return new ItemWork(
                record.get("itemId").toString(),
                record.get("orderId").toString(),
                record.get("workStatus").toString());
    }

    public boolean isFulfilled() {
        return FULFILLED.equals(workStatus);
    }
}
