import asyncio
import json
import logging
import sys

import pytest

from app.logging import (
    JsonFormatter,
    bind_order,
    configure_logging,
    order_id_var,
    request_id_var,
)


def _record(message: str = "hello", **extra: object) -> logging.LogRecord:
    record = logging.LogRecord("app.test", logging.INFO, __file__, 1, message, (), None)
    for key, value in extra.items():
        setattr(record, key, value)
    return record


def test_json_formatter_emits_one_json_object_with_the_basics() -> None:
    line = JsonFormatter().format(_record("order created"))

    payload = json.loads(line)
    assert "\n" not in line
    assert payload["message"] == "order created"
    assert payload["level"] == "INFO"
    assert payload["logger"] == "app.test"
    assert payload["timestamp"].endswith("+00:00")  # always UTC
    assert "request_id" not in payload and "order_id" not in payload  # absent, not null


def test_json_formatter_includes_ids_and_extra_fields() -> None:
    record = _record("order failed", request_id="abc", order_id=7, reason="no stock", product_id=3)

    payload = json.loads(JsonFormatter().format(record))

    assert payload["request_id"] == "abc"
    assert payload["order_id"] == 7
    assert (payload["reason"], payload["product_id"]) == ("no stock", 3)


def test_json_formatter_includes_the_traceback() -> None:
    try:
        raise ValueError("boom")
    except ValueError:
        record = _record("crashed")
        record.exc_info = sys.exc_info()

    payload = json.loads(JsonFormatter().format(record))

    assert "ValueError: boom" in payload["exception"]


def test_json_formatter_survives_values_that_are_not_json_serializable() -> None:
    payload = json.loads(JsonFormatter().format(_record("x", thing=object())))

    assert payload["thing"].startswith("<object object")


def test_configure_logging_is_idempotent_and_stamps_context_ids(
    capsys: pytest.CaptureFixture[str],
) -> None:
    configure_logging("INFO", "json")
    configure_logging("INFO", "json")
    app_logger = logging.getLogger("app")
    ours = [h for h in app_logger.handlers if getattr(h, "_estoque_handler", False)]
    assert len(ours) == 1

    token = request_id_var.set("req-1")
    try:
        with bind_order(42):
            logging.getLogger("app.unit").info("inside")
        logging.getLogger("app.unit").info("outside")
    finally:
        request_id_var.reset(token)

    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line]
    inside = next(entry for entry in lines if entry["message"] == "inside")
    outside = next(entry for entry in lines if entry["message"] == "outside")
    assert (inside["request_id"], inside["order_id"]) == ("req-1", 42)
    assert outside["request_id"] == "req-1"
    assert "order_id" not in outside  # bind_order restored the previous value


def test_bind_order_restores_the_previous_value_even_on_error() -> None:
    with pytest.raises(RuntimeError), bind_order(1):
        raise RuntimeError

    assert order_id_var.get() is None


async def test_concurrent_tasks_do_not_see_each_others_order_ids() -> None:
    seen: dict[int, int | None] = {}

    async def work(order_id: int) -> None:
        with bind_order(order_id):
            await asyncio.sleep(0.01)  # let the other tasks run in between
            seen[order_id] = order_id_var.get()

    await asyncio.gather(*(work(i) for i in range(20)))

    assert seen == {i: i for i in range(20)}
