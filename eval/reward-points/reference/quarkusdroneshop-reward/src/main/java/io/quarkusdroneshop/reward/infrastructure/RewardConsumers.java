package io.quarkusdroneshop.reward.infrastructure;

import java.util.Optional;

import org.eclipse.microprofile.reactive.messaging.Channel;
import org.eclipse.microprofile.reactive.messaging.Emitter;
import org.eclipse.microprofile.reactive.messaging.Incoming;
import org.eclipse.microprofile.reactive.messaging.Message;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;

import io.quarkusdroneshop.reward.domain.ItemWork;
import io.quarkusdroneshop.reward.domain.OrderPlaced;
import io.quarkusdroneshop.reward.domain.RewardGranted;
import io.quarkusdroneshop.reward.domain.RewardService;
import io.smallrye.reactive.messaging.kafka.api.OutgoingKafkaRecordMetadata;
import io.smallrye.common.annotation.Blocking;
import jakarta.enterprise.context.ApplicationScoped;
import jakarta.inject.Inject;

/** 入出力 (Kafka) だけを扱う。業務ロジックは RewardService にある。 */
@ApplicationScoped
public class RewardConsumers {

    /**
     * 2 つの入力が同じ注文に同時に届いても、判定が競合しないようにする。
     * 単一インスタンス前提 (複数インスタンスなら、注文 ID でパーティションを揃えるか、DB のロックを使う)。
     */
    private static final Object LOCK = new Object();

    @Inject
    RewardService service;

    // Quarkus 4 の Bean は Jackson 3 (tools.jackson)。Jackson 2 の ObjectMapper は注入できないため、直接作る (counter と同じ)。
    private static final ObjectMapper MAPPER = new ObjectMapper();

    @Inject
    @Channel("reward-points-granted")
    Emitter<String> emitter;

    @Incoming("orders-in")
    @Blocking
    public void onOrdersIn(OrderPlaced placed) {
        if (placed == null) {
            return;
        }
        Optional<RewardGranted> granted;
        synchronized (LOCK) {
            granted = service.onOrderPlaced(placed);
        }
        granted.ifPresent(this::publish);
    }

    @Incoming("assembly-order-work")
    @Blocking
    public void onAssemblyOrderWork(ItemWork work) {
        if (work == null || !work.isFulfilled()) {
            return;
        }
        Optional<RewardGranted> granted;
        synchronized (LOCK) {
            granted = service.onItemFulfilled(work.orderId(), work.itemId());
        }
        granted.ifPresent(this::publish);
    }

    private void publish(RewardGranted g) {
        ObjectNode json = MAPPER.createObjectNode()
                .put("orderId", g.orderId())
                .put("loyaltyMemberId", g.loyaltyMemberId())
                .put("orderTotal", g.orderTotal())
                .put("points", g.points())
                .put("grantedAt", g.grantedAt().toEpochMilli());
        emitter.send(Message.of(json.toString())
                .addMetadata(OutgoingKafkaRecordMetadata.<String>builder().withKey(g.orderId()).build()));
    }
}
