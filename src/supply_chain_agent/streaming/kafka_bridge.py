"""Kafka bridge: WMS consumption events (``wms-inventory-events``) → inventory + reorder alerts.

Requires the optional ``kafka`` extra (``confluent-kafka``). Offsets are committed manually after
an event is applied (at-least-once). Malformed messages and unknown items are dead-lettered and
committed; transient failures seek back to the message and retry.

Event: ``{"product_id": "MED-3017", "dc_id": "DC-TX", "quantity": 45, "reason": "dispensing",
"timestamp": "2026-01-01T12:00:00Z"}`` (``sku``/``location`` accepted for the legacy producer).
"""

import json
import threading
from typing import Any

import structlog
from pydantic import ValidationError

from supply_chain_agent.agents.reorder.alerts import dead_letter
from supply_chain_agent.agents.reorder.schemas import InventoryEvent
from supply_chain_agent.core.runtime import Runtime
from supply_chain_agent.streaming.simulator import apply_inventory_event

log = structlog.get_logger()

DEFAULT_TOPIC = "wms-inventory-events"
DEFAULT_GROUP = "reorder-alert-group"


def _confluent() -> Any:
    try:
        import confluent_kafka
    except ImportError as exc:
        raise RuntimeError("Kafka support needs the optional dependency: uv sync --extra kafka "
                           "(installs confluent-kafka)") from exc
    return confluent_kafka


def parse_event(raw: bytes | str | dict[str, Any]) -> InventoryEvent:
    """Raises ``ValueError`` (incl. ``ValidationError``) for malformed payloads."""
    data = raw if isinstance(raw, dict) else json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("event must be a JSON object")
    return InventoryEvent.model_validate(data)


def handle_message(runtime: Runtime, raw: bytes | str | dict[str, Any]) -> dict[str, Any] | None:
    """Apply one message. Returns the inventory result, or ``None`` when the message was dead-lettered.

    Transient database errors propagate so the caller can retry without committing.
    """
    try:
        evt = parse_event(raw)
    except (ValueError, ValidationError) as exc:
        log.warning("kafka_event_invalid", error=str(exc)[:200])
        payload = raw if isinstance(raw, dict) else {"raw": raw.decode("utf-8", "replace") if isinstance(raw, bytes)
                                                      else str(raw)}
        dead_letter(runtime.db, runtime.realm_id, "kafka_message", payload, str(exc), "kafka")
        return None
    try:
        return apply_inventory_event(runtime, evt.product_id, evt.dc_id, evt.quantity, evt.reason,
                                     source="kafka", ts=evt.timestamp)
    except LookupError as exc:
        dead_letter(runtime.db, runtime.realm_id, "kafka_message", evt.model_dump(mode="json"), str(exc), "kafka")
        return None


def consume(runtime: Runtime, stop: threading.Event, *, bootstrap: str, topic: str = DEFAULT_TOPIC,
            group: str = DEFAULT_GROUP, poll_timeout: float = 1.0, retry_seconds: float = 2.0) -> dict[str, int]:
    """Consume until ``stop`` is set. Returns counters."""
    ck = _confluent()
    consumer = ck.Consumer({
        "bootstrap.servers": bootstrap,
        "group.id": group,
        "enable.auto.commit": False,
        "auto.offset.reset": "latest",
    })
    consumer.subscribe([topic])
    stats = {"applied": 0, "dead_lettered": 0, "retried": 0, "alerts": 0}
    log.info("kafka_consumer_started", bootstrap=bootstrap, topic=topic, group=group)
    try:
        while not stop.is_set():
            msg = consumer.poll(poll_timeout)
            if msg is None:
                continue
            if msg.error():
                if msg.error().code() != ck.KafkaError._PARTITION_EOF:
                    log.warning("kafka_error", error=str(msg.error()))
                continue
            try:
                result = handle_message(runtime, msg.value())
            except Exception:
                log.exception("kafka_apply_failed", offset=msg.offset(), partition=msg.partition())
                stats["retried"] += 1
                consumer.seek(ck.TopicPartition(msg.topic(), msg.partition(), msg.offset()))
                stop.wait(retry_seconds)
                continue
            if result is None:
                stats["dead_lettered"] += 1
            else:
                stats["applied"] += 1
                stats["alerts"] += 1 if result.get("alert_id") else 0
            consumer.commit(message=msg, asynchronous=False)
    finally:
        consumer.close()
        log.info("kafka_consumer_stopped", **stats)
    return stats


def produce_event(bootstrap: str, topic: str, product_id: str, dc_id: str, quantity: int,
                  reason: str = "dispensing") -> dict[str, Any]:
    """Publish one consumption event (demo / load-test helper)."""
    ck = _confluent()
    evt = InventoryEvent(product_id=product_id, dc_id=dc_id, quantity=quantity, reason=reason)
    payload = evt.model_dump(mode="json", exclude_none=True)
    producer = ck.Producer({"bootstrap.servers": bootstrap})
    producer.produce(topic, key=f"{product_id}:{dc_id}", value=json.dumps(payload).encode("utf-8"))
    if producer.flush(10) > 0:
        raise TimeoutError(f"event not delivered to {topic} within 10 s")
    return payload
