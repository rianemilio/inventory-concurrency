"""Compare the lock strategies under the same burst of concurrent orders.

    make bench                      # defaults: 100 concurrent orders, 3 runs per scenario
    uv run python -m scripts.bench --orders 200 --runs 5

It talks to the *test* database by default (disposable, see docker-compose), because it
creates throwaway products (and deletes them afterwards). Override with BENCH_DATABASE_URL.
The measurement itself lives in app/demo/runner.py, shared with the demo page.
"""

import argparse
import asyncio
import logging
import os
import statistics

from app.config import Settings
from app.demo.runner import DemoStrategy, run_demo

DEFAULT_URL = "postgresql+asyncpg://estoque:estoque@localhost:5433/estoque_test"
STRATEGIES: tuple[DemoStrategy, ...] = ("pessimistic", "optimistic", "atomic")


async def main() -> None:
    parser = argparse.ArgumentParser(description="Compare pessimistic and optimistic locking.")
    parser.add_argument("--orders", type=int, default=100, help="concurrent orders per run")
    parser.add_argument("--runs", type=int, default=3, help="runs per scenario (median shown)")
    args = parser.parse_args()

    # No handler is configured here, so Python would print every WARNING (one "order failed"
    # per rejected order) to the terminal and bury the table. Retries are still counted.
    logging.getLogger("app").setLevel(logging.ERROR)
    settings = Settings(database_url=os.environ.get("BENCH_DATABASE_URL", DEFAULT_URL))
    scenarios = {
        f"scarce ({args.orders} orders, stock 10)": 10,
        f"plentiful ({args.orders} orders, stock {args.orders})": args.orders,
    }
    print("| scenario | strategy | median time | confirmed | no stock | contention | retries |")
    print("|---|---|---|---|---|---|---|")
    for label, stock in scenarios.items():
        for strategy in STRATEGIES:
            runs = [
                await run_demo(settings, strategy, stock=stock, orders=args.orders)
                for _ in range(args.runs)
            ]
            median = statistics.median(r.seconds for r in runs)
            retries = statistics.mean(r.retries for r in runs)
            last = runs[-1]
            print(
                f"| {label} | {strategy} | {median * 1000:.0f} ms | {last.confirmed} | "
                f"{last.no_stock} | {last.contention} | {retries:.0f} |"
            )


if __name__ == "__main__":
    asyncio.run(main())
