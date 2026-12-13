package io.quarkusdroneshop.reward.infrastructure;

import org.apache.kafka.common.serialization.Deserializer;
import org.jboss.logging.Logger;

import com.fasterxml.jackson.databind.ObjectMapper;

import io.quarkusdroneshop.reward.domain.OrderPlaced;

/** orders-in (JSON) -> OrderPlaced。読めないレコードは null (読み飛ばす)。 */
public class OrdersInDeserializer implements Deserializer<OrderPlaced> {

    private static final Logger LOG = Logger.getLogger(OrdersInDeserializer.class);
    private static final ObjectMapper MAPPER = new ObjectMapper();

    @Override
    public OrderPlaced deserialize(String topic, byte[] data) {
        if (data == null) {
            return null;
        }
        try {
            return OrderPlaced.fromJson(MAPPER.readTree(data));
        } catch (Exception e) {
            LOG.warnf("orders-in を読み飛ばします: %s", e.getMessage());
            return null;
        }
    }
}
