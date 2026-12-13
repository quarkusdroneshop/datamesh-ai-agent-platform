package io.quarkusdroneshop.reward.domain;

import java.math.BigDecimal;
import java.time.Instant;

/** reward-points-granted へ出力する 1 件。FR-4。 */
public record RewardGranted(String orderId, String loyaltyMemberId, BigDecimal orderTotal, int points, Instant grantedAt) {
}
