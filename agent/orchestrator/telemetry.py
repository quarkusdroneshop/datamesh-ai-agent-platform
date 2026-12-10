"""メトリクスの集約 (OpenTelemetry)。監査イベントを 1 か所で数え、OTLP と Prometheus 形式の両方に出せる。

- すべての audit() が、agent_audit_events_total{event,outcome} に 1 件ずつ足される (ここが集約点)。
  ラベルは、種類と結果だけ (ユーザー名・メッセージなどの個人情報や、無限に増える値は入れない)。
- OTEL_EXPORTER_OTLP_ENDPOINT があれば、OTLP (collector など) へ定期的に送る。
- GET /api/v1/metrics (admin 限定) で、Prometheus 形式のテキストを返す。
- opentelemetry が入っていない、または初期化に失敗しても、何もしない (業務の処理は止めない)。
"""
from __future__ import annotations

import os

_counter = None
_reader_ok = False


def init() -> bool:
    global _counter, _reader_ok
    if _counter is not None:
        return True
    if os.getenv("TELEMETRY", "on").lower() == "off":
        return False
    try:
        from opentelemetry import metrics
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.resources import Resource

        readers = []
        try:
            from opentelemetry.exporter.prometheus import PrometheusMetricReader
            readers.append(PrometheusMetricReader())
            _reader_ok = True
        except Exception:  # noqa: BLE001
            pass
        if os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT"):
            try:
                from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter
                from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
                readers.append(PeriodicExportingMetricReader(OTLPMetricExporter(), export_interval_millis=30000))
            except Exception:  # noqa: BLE001
                pass
        provider = MeterProvider(
            resource=Resource.create({"service.name": os.getenv("OTEL_SERVICE_NAME", "ai-agent-orchestrator")}),
            metric_readers=readers)
        metrics.set_meter_provider(provider)
        _counter = metrics.get_meter("ai-agent.audit").create_counter(
            "agent_audit_events", unit="1", description="監査イベントの件数 (種類・結果別)")
        return True
    except Exception:  # noqa: BLE001
        return False


def count(event: str, outcome: str) -> None:
    if _counter is None:
        return
    try:
        _counter.add(1, {"event": event or "unknown", "outcome": outcome or "unknown"})
    except Exception:  # noqa: BLE001
        pass


def prometheus_text() -> str | None:
    """Prometheus のテキスト形式。使えないときは None。"""
    if not _reader_ok:
        return None
    try:
        from prometheus_client import generate_latest
        return generate_latest().decode("utf-8")
    except Exception:  # noqa: BLE001
        return None
