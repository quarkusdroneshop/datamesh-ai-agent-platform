package io.quarkusdroneshop.reward.domain;

import java.math.BigDecimal;
import java.math.RoundingMode;

/** 付与の判定とポイント計算 (純粋関数)。FR-3, PRE-1。 */
public final class RewardPolicy {

    /** 注文合計がこの額以上 (含む) で付与対象。 */
    public static final BigDecimal THRESHOLD = new BigDecimal("100.00");
    /** 還元率 10%。 */
    public static final BigDecimal RATE = new BigDecimal("0.10");

    private RewardPolicy() {
    }

    public static boolean meetsThreshold(BigDecimal orderTotal) {
        return orderTotal != null && orderTotal.compareTo(THRESHOLD) >= 0;
    }

    /** floor(注文合計 x 0.10)。0 以上の整数。 */
    public static int points(BigDecimal orderTotal) {
        return orderTotal.multiply(RATE).setScale(0, RoundingMode.FLOOR).intValueExact();
    }
}
