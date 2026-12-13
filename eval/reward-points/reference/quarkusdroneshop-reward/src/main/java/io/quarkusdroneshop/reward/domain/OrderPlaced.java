package io.quarkusdroneshop.reward.domain;

import java.math.BigDecimal;
import java.util.LinkedHashSet;
import java.util.Set;

import com.fasterxml.jackson.databind.JsonNode;

/** orders-in の注文から、このサービスに必要な値だけを取り出したもの。FR-1。 */
public record OrderPlaced(String orderId, String loyaltyMemberId, BigDecimal orderTotal, Set<String> itemIds) {

    /** orders-in の JSON (id, loyaltyMemberId, qdca10LineItems[], qdca10proLineItems[]) から作る。 */
    public static OrderPlaced fromJson(JsonNode json) {
        String orderId = text(json, "id");
        if (orderId == null) {
            throw new IllegalArgumentException("orders-in に id がありません");
        }
        BigDecimal total = BigDecimal.ZERO;
        Set<String> items = new LinkedHashSet<>();
        for (String field : new String[] {"qdca10LineItems", "qdca10proLineItems"}) {
            JsonNode lines = json.get(field);
            if (lines == null || !lines.isArray()) {
                continue;
            }
            for (JsonNode line : lines) {
                String itemId = text(line, "itemId");
                if (itemId != null) {
                    items.add(itemId);
                }
                JsonNode price = line.get("price");
                if (price != null && price.isNumber()) {
                    total = total.add(price.decimalValue());
                }
            }
        }
        return new OrderPlaced(orderId, text(json, "loyaltyMemberId"), total, items);
    }

    private static String text(JsonNode node, String field) {
        JsonNode v = node.get(field);
        if (v == null || v.isNull() || v.asText().isBlank()) {
            return null;
        }
        return v.asText();
    }
}
