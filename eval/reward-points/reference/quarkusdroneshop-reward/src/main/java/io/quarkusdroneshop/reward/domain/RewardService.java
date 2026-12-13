package io.quarkusdroneshop.reward.domain;

import java.time.Instant;
import java.util.Optional;

import org.jboss.logging.Logger;

import io.micrometer.core.instrument.MeterRegistry;
import jakarta.enterprise.context.ApplicationScoped;
import jakarta.inject.Inject;
import jakarta.transaction.Transactional;

/** 付与の業務ロジック。入出力 (Kafka) には依存しない。FR-1〜FR-3。 */
@ApplicationScoped
public class RewardService {

    private static final Logger LOG = Logger.getLogger(RewardService.class);

    @Inject
    MeterRegistry registry;

    @Transactional
    public Optional<RewardGranted> onOrderPlaced(OrderPlaced placed) {
        RewardOrder order = findOrCreate(placed.orderId());
        order.placed = true;
        order.loyaltyMemberId = placed.loyaltyMemberId();
        order.orderTotal = placed.orderTotal();
        order.itemIds.clear();
        order.itemIds.addAll(placed.itemIds());
        return evaluate(order);
    }

    @Transactional
    public Optional<RewardGranted> onItemFulfilled(String orderId, String itemId) {
        RewardOrder order = findOrCreate(orderId);
        order.fulfilledItemIds.add(itemId);
        return evaluate(order);
    }

    private Optional<RewardGranted> evaluate(RewardOrder order) {
        if (order.granted) { // PRE-3
            LOG.infof("skip orderId=%s reason=ALREADY_GRANTED", order.orderId);
            return Optional.empty();
        }
        if (!order.placed || order.itemIds.isEmpty() || !order.fulfilledItemIds.containsAll(order.itemIds)) {
            return Optional.empty(); // 全明細の完了を待つ
        }
        if (!RewardPolicy.meetsThreshold(order.orderTotal)) { // PRE-1
            LOG.infof("skip orderId=%s reason=BELOW_THRESHOLD", order.orderId);
            return Optional.empty();
        }
        if (order.loyaltyMemberId == null) { // PRE-2
            LOG.infof("skip orderId=%s reason=NO_MEMBER", order.orderId);
            return Optional.empty();
        }
        int points = RewardPolicy.points(order.orderTotal);
        order.granted = true; // POST-2
        registry.counter("reward.granted.orders").increment();
        LOG.infof("granted orderId=%s points=%d", order.orderId, points);
        return Optional.of(new RewardGranted(order.orderId, order.loyaltyMemberId, order.orderTotal, points, Instant.now()));
    }

    private RewardOrder findOrCreate(String orderId) {
        RewardOrder order = RewardOrder.findById(orderId);
        if (order == null) {
            order = new RewardOrder();
            order.orderId = orderId;
            order.persist();
        }
        return order;
    }
}
