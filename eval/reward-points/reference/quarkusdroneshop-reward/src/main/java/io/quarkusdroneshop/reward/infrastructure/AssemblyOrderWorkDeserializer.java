package io.quarkusdroneshop.reward.infrastructure;

import java.util.Map;

import org.apache.avro.generic.GenericRecord;
import org.apache.kafka.common.header.internals.RecordHeaders;
import org.apache.kafka.common.serialization.Deserializer;
import org.jboss.logging.Logger;

import io.apicurio.registry.serde.avro.AvroKafkaDeserializer;
import io.quarkusdroneshop.reward.domain.ItemWork;

/** dataproduct-assembly-order-work (Avro) -> ItemWork。読めないレコードは null (読み飛ばす)。 */
public class AssemblyOrderWorkDeserializer implements Deserializer<ItemWork> {

    private static final Logger LOG = Logger.getLogger(AssemblyOrderWorkDeserializer.class);

    private final AvroKafkaDeserializer<GenericRecord> avro = new AvroKafkaDeserializer<>();

    @Override
    public void configure(Map<String, ?> configs, boolean isKey) {
        avro.configure(configs, isKey);
    }

    @Override
    public ItemWork deserialize(String topic, byte[] data) {
        if (data == null) {
            return null;
        }
        try {
            GenericRecord record = avro.deserialize(topic, new RecordHeaders(), data);
            return record == null ? null : ItemWork.from(record);
        } catch (Exception e) {
            LOG.warnf("assembly-order-work を読み飛ばします: %s", e.getMessage());
            return null;
        }
    }

    @Override
    public void close() {
        avro.close();
    }
}
