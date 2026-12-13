package io.quarkusdroneshop.reward.domain;

import java.math.BigDecimal;
import java.util.HashSet;
import java.util.Set;

import io.quarkus.hibernate.orm.panache.PanacheEntityBase;
import jakarta.persistence.CollectionTable;
import jakarta.persistence.Column;
import jakarta.persistence.ElementCollection;
import jakarta.persistence.Entity;
import jakarta.persistence.FetchType;
import jakarta.persistence.Id;
import jakarta.persistence.Table;

/** 注文ごとの状態。2 つの入力 (orders-in / assembly-order-work) の到着順に依存しないよう、どちらからでも作る。POST-2。 */
@Entity
@Table(name = "reward_orders")
public class RewardOrder extends PanacheEntityBase {

    @Id
    @Column(name = "order_id")
    public String orderId;

    public String loyaltyMemberId;

    public BigDecimal orderTotal;

    /** orders-in を受信済みか。 */
    public boolean placed;

    /** 付与済みか (冪等: PRE-3)。 */
    public boolean granted;

    @ElementCollection(fetch = FetchType.EAGER)
    @CollectionTable(name = "reward_order_items")
    public Set<String> itemIds = new HashSet<>();

    @ElementCollection(fetch = FetchType.EAGER)
    @CollectionTable(name = "reward_order_fulfilled")
    public Set<String> fulfilledItemIds = new HashSet<>();
}
