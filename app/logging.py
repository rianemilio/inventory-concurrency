"""Structured logging: one JSON object per line, tagged with the request and order ids.

The ids live in context variables, so any log call made while handling a request carries
them without being passed around. asyncio copies the context into every task, so
concurrent requests never see each other's ids.
"""

import json
import logging
import sys
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any, Literal

request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)
order_id_var: ContextVar[int | None] = ContextVar("order_id", default=None)

type LogFormat = Literal["json", "text"]

_HANDLER_MARK = "_estoque_handler"
_FACTORY_MARK = "_estoque_factory"
# Attributes every LogRecord has. Anything else was passed through `extra=` and is
# emitted as an additional JSON field.
_RESERVED = frozenset(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {
    "message",
    "asctime",
    "taskName",
    "request_id",
    "order_id",
}


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(
                timespec="milliseconds"
            ),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for key in ("request_id", "order_id"):
            value = getattr(record, key, None)
            if value is not None:
                payload[key] = value
        payload.update({k: v for k, v in record.__dict__.items() if k not in _RESERVED})
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


def _install_record_factory() -> None:
    """Stamp every record with the current ids at creation time, so that any handler or
    test capture (not only ours) can read them."""
    previous = logging.getLogRecordFactory()
    if getattr(previous, _FACTORY_MARK, False):
        return

    def factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
        record = previous(*args, **kwargs)
        record.request_id = request_id_var.get()
        record.order_id = order_id_var.get()
        return record

    setattr(factory, _FACTORY_MARK, True)
    logging.setLogRecordFactory(factory)


def configure_logging(level: str = "INFO", log_format: LogFormat = "json") -> None:
    """Idempotent: calling it again replaces our handler instead of adding a second one."""
    _install_record_factory()
    logger = logging.getLogger("app")
    logger.setLevel(level.upper())
    for handler in [h for h in logger.handlers if getattr(h, _HANDLER_MARK, False)]:
        logger.removeHandler(handler)
    handler = logging.StreamHandler(sys.stdout)
    setattr(handler, _HANDLER_MARK, True)
    handler.setFormatter(
        JsonFormatter()
        if log_format == "json"
        else logging.Formatter(
            "%(asctime)s %(levelname)s %(name)s [req=%(request_id)s order=%(order_id)s] %(message)s"
        )
    )
    logger.addHandler(handler)


@contextmanager
def bind_order(order_id: int) -> Generator[None]:
    """Tag every log line inside the block with the order id."""
    token = order_id_var.set(order_id)
    try:
        yield
    finally:
        order_id_var.reset(token)
