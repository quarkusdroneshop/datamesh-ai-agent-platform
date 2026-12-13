package io.quarkusdroneshop.reward.domain;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertTrue;

import java.math.BigDecimal;

import org.junit.jupiter.api.Test;

class RewardPolicyTest {

    @Test
    void PRE_1_threshold_includes_100() {
        assertTrue(RewardPolicy.meetsThreshold(new BigDecimal("100.00")));
        assertTrue(RewardPolicy.meetsThreshold(new BigDecimal("100")));
        assertFalse(RewardPolicy.meetsThreshold(new BigDecimal("99.99")));
        assertFalse(RewardPolicy.meetsThreshold(null));
    }

    @Test
    void POST_1_points_are_floor_of_ten_percent() {
        assertEquals(12, RewardPolicy.points(new BigDecimal("120.00")));
        assertEquals(10, RewardPolicy.points(new BigDecimal("100.00")));
        assertEquals(11, RewardPolicy.points(new BigDecimal("119.99"))); // 11.999 -> 11
        assertEquals(0, RewardPolicy.points(BigDecimal.ZERO));
    }
}
