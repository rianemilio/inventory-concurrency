"""Compare the lock strategies under the same burst of concurrent orders.

    make bench                      # defaults: 100 concurrent orders, 3 runs per scenario
    uv run python -m scripts.bench --orders 200 --runs 5

It talks to the *test* database by default (disposable, see docker-compose), because it
creates products. Override with BENCH_DATABASE_URL.
"""

import argparse
import asyncio
import logging
import os
import statistics
import time
import uuid
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import LockStrategy, Settings
from app.db.retry import RetryPolicy
from app.db.session import build_engine, build_sessionmaker
from app.domain.errors import OrderFailedError
from app.payment.gateway import FakePaymentGateway
from app.services.orders import OrderLine, OrderService
from app.services.products import create_product
from app.stock import build_reserver

DEFAULT_URL = "postgresql+asyncpg://estoque:estoque@localhost:5433/estoque_test"
STRATEGIES: tuple[LockStrategy, ...] = ("pessimistic", "optimistic")


class _RetryCounter(logging.Handler):
    """Counts retries without touching the code under test: it just listens to its log."""

    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self.count = 0

    def emit(self, record: logging.LogRecord) -> None:
        self.count += 1


@dataclass(frozen=True, slots=True)
class Run:
    seconds: float
    confirmed: int
    no_stock: int
    contention: int  # failed because the retries ran out
    retries: int


async def _run_once(
    service: OrderService,
    sessionmaker: async_sessionmaker[AsyncSession],
    sku: str,
    orders: int,
    stock: int,
) -> Run:
    async with sessionmaker() as session:
        product = await create_product(
            session, sku=sku, name=sku, price=Decimal("10.00"), initial_quantity=stock
        )
    counter = _RetryCounter()
    logger = logging.getLogger("app.db.retry")
    logger.addHandler(counter)
    logger.setLevel(logging.INFO)
    try:
        started = time.perf_counter()
        results = await asyncio.gather(
            *(service.place_order([OrderLine(product.id, 1)]) for _ in range(orders)),
            return_exceptions=True,
        )
        elapsed = time.perf_counter() - started
    finally:
        logger.removeHandler(counter)

    confirmed = no_stock = contention = 0
    for result in results:
        if isinstance(result, OrderFailedError):
            if "Insufficient stock" in result.reason:
                no_stock += 1
            else:
                contention += 1
        elif isinstance(result, BaseException):
            raise result
        else:
            confirmed += 1
    return Run(elapsed, confirmed, no_stock, contention, counter.count)


async def main() -> None:
    parser = argparse.ArgumentParser(description="Compare pessimistic and optimistic locking.")
    parser.add_argument("--orders", type=int, default=100, help="concurrent orders per run")
    parser.add_argument("--runs", type=int, default=3, help="runs per scenario (median shown)")
    args = parser.parse_args()

    settings = Settings(
        database_url=os.environ.get("BENCH_DATABASE_URL", DEFAULT_URL),
        db_pool_size=args.orders + 20,
        db_max_overflow=0,
    )
    engine = build_engine(settings)
    sessionmaker = build_sessionmaker(engine)
    run_id = uuid.uuid4().hex[:8]
    policy = RetryPolicy(
        max_retries=settings.max_retries, base_delay_ms=settings.retry_base_delay_ms
    )

    scenarios = {
        f"scarce ({args.orders} orders, stock 10)": 10,
        f"plentiful ({args.orders} orders, stock {args.orders})": args.orders,
    }
    print("| scenario | strategy | median time | confirmed | no stock | contention | retries |")
    print("|---|---|---|---|---|---|---|")
    try:
        for label, stock in scenarios.items():
            for strategy in STRATEGIES:
                service = OrderService(
                    sessionmaker, FakePaymentGateway(), build_reserver(strategy), policy
                )
                runs = [
                    await _run_once(
                        service,
                        sessionmaker,
                        f"{run_id}-{strategy}-{stock}-{n}",
                        args.orders,
                        stock,
                    )
                    for n in range(args.runs)
                ]
                median = statistics.median(r.seconds for r in runs)
                retries = statistics.mean(r.retries for r in runs)
                last = runs[-1]
                print(
                    f"| {label} | {strategy} | {median * 1000:.0f} ms | {last.confirmed} | "
                    f"{last.no_stock} | {last.contention} | {retries:.0f} |"
                )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
