"""Single place where domain errors become HTTP responses."""

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.domain.errors import (
    DuplicateSkuError,
    IdempotencyKeyReusedError,
    InvalidOrderError,
    OrderFailedError,
    OrderNotCancellableError,
    OrderNotFoundError,
    OrderNotPendingError,
    ProductNotFoundError,
    RefundFailedError,
    RequestInProgressError,
    StockLimitExceededError,
)


def _detail(code: int, exc: Exception) -> JSONResponse:
    return JSONResponse(status_code=code, content={"detail": str(exc)})


def register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(ProductNotFoundError)
    async def product_not_found(_: Request, exc: ProductNotFoundError) -> JSONResponse:
        return _detail(status.HTTP_404_NOT_FOUND, exc)

    @app.exception_handler(OrderNotFoundError)
    async def order_not_found(_: Request, exc: OrderNotFoundError) -> JSONResponse:
        return _detail(status.HTTP_404_NOT_FOUND, exc)

    @app.exception_handler(DuplicateSkuError)
    async def duplicate_sku(_: Request, exc: DuplicateSkuError) -> JSONResponse:
        return _detail(status.HTTP_409_CONFLICT, exc)

    @app.exception_handler(OrderNotPendingError)
    async def order_not_pending(_: Request, exc: OrderNotPendingError) -> JSONResponse:
        return _detail(status.HTTP_409_CONFLICT, exc)

    @app.exception_handler(OrderNotCancellableError)
    async def order_not_cancellable(_: Request, exc: OrderNotCancellableError) -> JSONResponse:
        return _detail(status.HTTP_409_CONFLICT, exc)

    @app.exception_handler(InvalidOrderError)
    async def invalid_order(_: Request, exc: InvalidOrderError) -> JSONResponse:
        return _detail(status.HTTP_422_UNPROCESSABLE_CONTENT, exc)

    @app.exception_handler(StockLimitExceededError)
    async def stock_limit_exceeded(_: Request, exc: StockLimitExceededError) -> JSONResponse:
        return _detail(status.HTTP_409_CONFLICT, exc)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_: Request, exc: RequestValidationError) -> JSONResponse:
        # FastAPI's default response echoes the rejected value back ("input"). That is
        # noisy for big payloads and crashes the encoder on text that cannot be UTF-8
        # (a lone surrogate), turning a 422 into a 500. Keep only where and why.
        errors = [{"type": e["type"], "loc": list(e["loc"]), "msg": e["msg"]} for e in exc.errors()]
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, content={"detail": errors}
        )

    @app.exception_handler(RefundFailedError)
    async def refund_failed(_: Request, exc: RefundFailedError) -> JSONResponse:
        # The provider failed, not the request: the order is untouched and can be cancelled again.
        return _detail(status.HTTP_502_BAD_GATEWAY, exc)

    @app.exception_handler(IdempotencyKeyReusedError)
    async def idempotency_key_reused(_: Request, exc: IdempotencyKeyReusedError) -> JSONResponse:
        return _detail(status.HTTP_422_UNPROCESSABLE_CONTENT, exc)

    @app.exception_handler(RequestInProgressError)
    async def request_in_progress(_: Request, exc: RequestInProgressError) -> JSONResponse:
        # The first request is still running: the client should come back in a moment.
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={"detail": str(exc)},
            headers={"Retry-After": "1"},
        )

    @app.exception_handler(OrderFailedError)
    async def order_failed(_: Request, exc: OrderFailedError) -> JSONResponse:
        # 409: the request was valid but conflicts with the current state (stock/payment).
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={
                "order_id": exc.order_id,
                "status": "FAILED",
                "reason": exc.reason,
                "product_id": exc.product_id,
            },
            headers={"Idempotent-Replayed": "true"} if exc.replayed else None,
        )
