package io.quarkusdroneshop.reward.flow;

import static org.awaitility.Awaitility.await;
import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertTrue;

import java.time.Duration;
import java.util.List;
import java.util.stream.Collectors;

import org.eclipse.microprofile.reactive.messaging.Message;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;

import io.quarkus.narayana.jta.QuarkusTransaction;
import io.quarkus.test.junit.QuarkusTest;
import io.quarkusdroneshop.reward.domain.ItemWork;
import io.quarkusdroneshop.reward.domain.OrderPlaced;
import io.quarkusdroneshop.reward.domain.RewardOrder;
import io.quarkusdroneshop.reward.support.AssemblyOrderWorkRecords;
import io.smallrye.reactive.messaging.memory.TestIncoming;
import io.smallrye.reactive.messaging.memory.TestOutgoing;
import io.smallrye.reactive.messaging.memory.TestingConnector;
import jakarta.inject.Inject;
import org.eclipse.microprofile.reactive.messaging.spi.Connector;

/** 受け入れ例 (specs/trial/reward-points.yaml) を、入力 2 つ + 出力 1 つのインメモリ・コネクターで確かめる。 */
@QuarkusTest
class RewardFlowTest {

    private static final ObjectMapper MAPPER = new ObjectMapper();

    @Inject
    @Connector("smallrye-testing")
    TestingConnector connector;

    TestIncoming<OrderPlaced> ordersIn;
    TestIncoming<ItemWork> assembly;
    TestOutgoing<String> granted;

    @BeforeEach
    void setUp() {
        ordersIn = connector.source("orders-in");
        assembly = connector.source("assembly-order-work");
        granted = connector.sink("reward-points-granted");
        granted.clear();
    }

    @Test
    void example1_POST_1_POST_2_total_120_gets_12_points_once() throws Exception {
        place("E1", "M1", "60.00", "60.00");
        fulfill("E1", "E1-0");
        fulfill("E1", "E1-1");
        awaitProcessed("E1", 2);

        List<JsonNode> sent = sentFor("E1");
        assertEquals(1, sent.size());
        assertEquals(12, sent.get(0).get("points").asInt());
        assertEquals("M1", sent.get(0).get("loyaltyMemberId").asText());
        assertTrue(isGranted("E1")); // POST-2
    }

    @Test
    void example2_boundary_100_00_gets_10_points() throws Exception {
        place("E2", "M1", "100.00");
        fulfill("E2", "E2-0");
        awaitProcessed("E2", 1);
        assertEquals(10, sentFor("E2").get(0).get("points").asInt());
    }

    @Test
    void example3_POST_3_below_threshold_99_99_gets_nothing() throws Exception {
        place("E3", "M1", "99.99");
        fulfill("E3", "E3-0");
        awaitProcessed("E3", 1);
        assertTrue(sentFor("E3").isEmpty());
        assertFalse(isGranted("E3")); // 付与済みの記録も増えない
    }

    @Test
    void example4_floor_119_99_gets_11_points() throws Exception {
        place("E4", "M1", "119.99");
        fulfill("E4", "E4-0");
        awaitProcessed("E4", 1);
        assertEquals(11, sentFor("E4").get(0).get("points").asInt());
    }

    @Test
    void example5_POST_3_non_member_gets_nothing() throws Exception {
        place("E5", null, "200.00");
        fulfill("E5", "E5-0");
        awaitProcessed("E5", 1);
        assertTrue(sentFor("E5").isEmpty());
        assertFalse(isGranted("E5"));
    }

    @Test
    void example6_waits_for_all_items() throws Exception {
        place("E6", "M1", "60.00", "60.00");
        fulfill("E6", "E6-0");
        awaitProcessed("E6", 1);
        assertTrue(sentFor("E6").isEmpty());
        assertFalse(isGranted("E6"));
    }

    @Test
    void example7_PRE_3_redelivery_does_not_grant_twice() throws Exception {
        place("E7", "M1", "120.00");
        fulfill("E7", "E7-0");
        awaitProcessed("E7", 1);
        await().atMost(Duration.ofSeconds(5)).until(() -> sentFor("E7").size() == 1);

        fulfill("E7", "E7-0"); // 再配信
        place("E7", "M1", "120.00"); // orders-in の再配信
        Thread.sleep(500); // 処理を待つ (否定の確認)
        assertEquals(1, sentFor("E7").size());
    }

    @Test
    void example8_fulfilled_before_orders_in_still_grants() throws Exception {
        fulfill("E8", "E8-0"); // orders-in より先に届く
        awaitFulfilled("E8", 1);
        assertTrue(sentFor("E8").isEmpty());

        place("E8", "M1", "150.00");
        await().atMost(Duration.ofSeconds(5)).until(() -> sentFor("E8").size() == 1);
        assertEquals(15, sentFor("E8").get(0).get("points").asInt());
    }

    // ---- helpers ----

    /** itemId は <orderId>-<連番>。価格の個数だけ明細を作る。 */
    private void place(String orderId, String member, String... prices) throws Exception {
        StringBuilder lines = new StringBuilder();
        for (int i = 0; i < prices.length; i++) {
            if (i > 0) {
                lines.append(',');
            }
            lines.append("{\"itemId\":\"").append(orderId).append('-').append(i)
                    .append("\",\"item\":\"QDC_A101\",\"name\":\"n\",\"price\":").append(prices[i]).append('}');
        }
        String json = "{\"id\":\"" + orderId + "\","
                + (member == null ? "" : "\"loyaltyMemberId\":\"" + member + "\",")
                + "\"qdca10LineItems\":[" + lines + "]}";
        ordersIn.deliver(OrderPlaced.fromJson(MAPPER.readTree(json)));
    }

    private void fulfill(String orderId, String itemId) {
        assembly.deliver(ItemWork.from(AssemblyOrderWorkRecords.record(itemId, orderId, "QDC_A101", "FULFILLED")));
    }

    private List<JsonNode> sentFor(String orderId) {
        return granted.sent().stream()
                .map(Message::getPayload)
                .map(p -> {
                    try {
                        return MAPPER.readTree(p);
                    } catch (Exception e) {
                        throw new IllegalStateException(e);
                    }
                })
                .filter(n -> orderId.equals(n.get("orderId").asText()))
                .collect(Collectors.toList());
    }

    /** 注文が登録済みで、完了済みの明細が expectedFulfilled 件になるまで待つ (否定の確認の前に、処理が済んだことを保証する)。 */
    private void awaitProcessed(String orderId, int expectedFulfilled) {
        await().atMost(Duration.ofSeconds(10)).until(() -> {
            RewardOrder o = load(orderId);
            return o != null && o.placed && o.fulfilledItemIds.size() >= expectedFulfilled;
        });
    }

    private void awaitFulfilled(String orderId, int expectedFulfilled) {
        await().atMost(Duration.ofSeconds(10)).until(() -> {
            RewardOrder o = load(orderId);
            return o != null && o.fulfilledItemIds.size() >= expectedFulfilled;
        });
    }

    private boolean isGranted(String orderId) {
        RewardOrder o = load(orderId);
        return o != null && o.granted;
    }

    private RewardOrder load(String orderId) {
        return QuarkusTransaction.requiringNew().call(() -> RewardOrder.findById(orderId));
    }
}
