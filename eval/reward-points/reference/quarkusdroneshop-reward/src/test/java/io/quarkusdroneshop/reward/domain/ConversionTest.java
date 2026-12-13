package io.quarkusdroneshop.reward.domain;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

import java.math.BigDecimal;
import java.util.Set;

import org.junit.jupiter.api.Test;

import com.fasterxml.jackson.databind.ObjectMapper;

import io.quarkusdroneshop.reward.support.AssemblyOrderWorkRecords;

class ConversionTest {

    private static final ObjectMapper MAPPER = new ObjectMapper();

    @Test
    void FR_1_orders_in_total_sums_both_lines_and_collects_item_ids() throws Exception {
        String json = """
                {"id":"O-1","loyaltyMemberId":"M-1",
                 "qdca10LineItems":[{"itemId":"i1","item":"QDC_A101","name":"a","price":60.00}],
                 "qdca10proLineItems":[{"itemId":"i2","item":"QDC_A105_Pro01","name":"b","price":59.99}]}""";
        OrderPlaced p = OrderPlaced.fromJson(MAPPER.readTree(json));
        assertEquals("O-1", p.orderId());
        assertEquals("M-1", p.loyaltyMemberId());
        assertEquals(0, new BigDecimal("119.99").compareTo(p.orderTotal()));
        assertEquals(Set.of("i1", "i2"), p.itemIds());
    }

    @Test
    void PRE_2_missing_or_null_member_is_null() throws Exception {
        OrderPlaced a = OrderPlaced.fromJson(MAPPER.readTree("{\"id\":\"O-2\",\"qdca10LineItems\":[]}"));
        OrderPlaced b = OrderPlaced.fromJson(MAPPER.readTree("{\"id\":\"O-3\",\"loyaltyMemberId\":null}"));
        assertNull(a.loyaltyMemberId());
        assertNull(b.loyaltyMemberId());
    }

    @Test
    void orders_in_without_id_is_rejected() {
        assertThrows(IllegalArgumentException.class, () -> OrderPlaced.fromJson(MAPPER.readTree("{}")));
    }

    @Test
    void FR_2_avro_record_converts_to_item_work() {
        ItemWork done = ItemWork.from(AssemblyOrderWorkRecords.record("i1", "O-1", "QDC_A101", "FULFILLED"));
        ItemWork wip = ItemWork.from(AssemblyOrderWorkRecords.record("i2", "O-1", "QDC_A101", "IN_PROGRESS"));
        assertEquals("O-1", done.orderId());
        assertEquals("i1", done.itemId());
        assertTrue(done.isFulfilled());
        assertFalse(wip.isFulfilled());
    }
}
