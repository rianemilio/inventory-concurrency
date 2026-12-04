import logging

import pytest
from httpx import AsyncClient

from app.api.middleware import REQUEST_ID_HEADER


@pytest.fixture(autouse=True)
def capture_app_logs(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="app")


async def _product(client: AsyncClient, stock: int = 5) -> int:
    response = await client.post(
        "/products", json={"sku": "A", "name": "A", "price": "10.00", "initial_quantity": stock}
    )
    return response.json()["id"]


async def test_a_request_id_is_generated_and_returned(client: AsyncClient) -> None:
    first = await client.get("/health")
    second = await client.get("/health")

    assert len(first.headers[REQUEST_ID_HEADER]) == 32
    assert first.headers[REQUEST_ID_HEADER] != second.headers[REQUEST_ID_HEADER]


async def test_a_reasonable_client_request_id_is_kept(client: AsyncClient) -> None:
    response = await client.get("/health", headers={REQUEST_ID_HEADER: "trace-123.abc_9"})

    assert response.headers[REQUEST_ID_HEADER] == "trace-123.abc_9"


@pytest.mark.parametrize("bad", ["x" * 65, "has space", "semi;colon", 'quote"'])
async def test_an_unsafe_client_request_id_is_replaced(client: AsyncClient, bad: str) -> None:
    response = await client.get("/health", headers={REQUEST_ID_HEADER: bad})

    assert response.headers[REQUEST_ID_HEADER] != bad
    assert len(response.headers[REQUEST_ID_HEADER]) == 32


async def test_every_request_is_logged_with_its_outcome(
    client: AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    response = await client.get("/products/999", headers={REQUEST_ID_HEADER: "rid-1"})

    record = next(r for r in caplog.records if r.getMessage() == "request handled")
    assert response.status_code == 404
    assert (record.request_id, record.method, record.path) == (  # type: ignore[attr-defined]
        "rid-1",
        "GET",
        "/products/999",
    )
    assert record.status == 404  # type: ignore[attr-defined]
    assert record.duration_ms >= 0  # type: ignore[attr-defined]


async def test_order_logs_carry_the_request_id_and_the_order_id(
    client: AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    product_id = await _product(client)
    caplog.clear()

    response = await client.post(
        "/orders",
        json={"items": [{"product_id": product_id, "quantity": 2}]},
        headers={REQUEST_ID_HEADER: "rid-order"},
    )

    order_id = response.json()["id"]
    order_logs = [r for r in caplog.records if r.name == "app.services.orders"]
    assert [r.getMessage() for r in order_logs] == ["order created", "order confirmed"]
    assert all(r.order_id == order_id for r in order_logs)  # type: ignore[attr-defined]
    assert all(r.request_id == "rid-order" for r in order_logs)  # type: ignore[attr-defined]


async def test_a_failed_order_logs_a_warning_with_the_reason(
    client: AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    product_id = await _product(client, stock=1)
    caplog.clear()

    response = await client.post(
        "/orders", json={"items": [{"product_id": product_id, "quantity": 5}]}
    )

    warning = next(r for r in caplog.records if r.levelno == logging.WARNING)
    assert warning.getMessage() == "order failed"
    assert warning.order_id == response.json()["order_id"]  # type: ignore[attr-defined]
    assert warning.product_id == product_id  # type: ignore[attr-defined]
    assert "Insufficient stock" in warning.reason  # type: ignore[attr-defined]


async def test_cancellation_and_restock_are_logged(
    client: AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    product_id = await _product(client)
    order_id = (
        await client.post("/orders", json={"items": [{"product_id": product_id, "quantity": 1}]})
    ).json()["id"]
    caplog.clear()

    await client.post(f"/orders/{order_id}/cancel")
    await client.post(f"/products/{product_id}/restock", json={"quantity": 3})

    cancelled = next(r for r in caplog.records if r.getMessage() == "order cancelled")
    restocked = next(r for r in caplog.records if r.getMessage() == "stock restocked")
    assert cancelled.order_id == order_id  # type: ignore[attr-defined]
    assert (restocked.product_id, restocked.quantity) == (product_id, 3)  # type: ignore[attr-defined]
