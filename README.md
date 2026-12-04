# Estoque

[![CI](https://github.com/rianemilio/inventory-concurrency/actions/workflows/ci.yml/badge.svg)](https://github.com/rianemilio/inventory-concurrency/actions/workflows/ci.yml)

Inventory management API focused on **concurrency and consistency**. Stock never goes
negative, multi-item orders are atomic, every stock change is recorded in an auditable
ledger, and three locking strategies (pessimistic, optimistic and atomic) can be compared with the
same tests and the same benchmark.

Portuguese version: [README.pt-BR.md](README.pt-BR.md).

**Stack:** Python 3.12, FastAPI, SQLAlchemy 2.0 (async), asyncpg, PostgreSQL 16, Alembic,
pytest, Ruff, Pyright (strict).

![The demo page running the four strategies: 150 simultaneous orders for 100 units](docs/demo.png)

*The demo page (see [Demo page](#demo-page)): 150 simultaneous orders for 100 units, one run per
strategy. The naive one oversells by 50, the optimistic one loses 118 orders to contention, and
the pessimistic and atomic ones sell exactly 100. One run on one machine: the times and the
optimistic counts vary.*

## The problem

A hundred customers click "buy" on the last ten units at the same time. A naive
read-check-write implementation reads `10` in all hundred requests, accepts all of them and
writes back a wrong number: the shop sold stock it did not have. This project exists to
show how to prevent that, how to prove it with real concurrent tests, and what each
solution costs.

The repository includes the *bug itself* as a control experiment
(`app/demo/naive.py`, not selectable through `LOCK_STRATEGY`): the same concurrency test
that passes for all three strategies fails for the naive one by confirming more orders than
there were units.

## Quick start

```bash
make up                  # API + databases, runs migrations (Docker or Podman, auto-detected)
# API on http://localhost:8000, interactive docs on /docs

make install             # local dev dependencies (requires uv)
make check               # lint + strict typing + all tests (what CI runs)
make bench               # compare the three lock strategies on your machine
```

Everything needs a container engine for PostgreSQL. `make` uses `docker compose` when
`docker` exists and `podman-compose` otherwise. Tests run against a **real PostgreSQL**
(never SQLite: lock behavior differs) on port 5433, in a disposable tmpfs database.

Example:

```bash
curl -X POST localhost:8000/products -H 'content-type: application/json' \
  -d '{"sku": "MUG-1", "name": "Mug", "price": "9.90", "initial_quantity": 10}'

curl -X POST localhost:8000/orders -H 'content-type: application/json' \
  -d '{"items": [{"product_id": 1, "quantity": 3}]}'
```

## API

| Method and path | Description |
|---|---|
| `GET /health` | Liveness plus a database check |
| `POST /products` | Create a product; `initial_quantity` is recorded as an `INITIAL` movement. `409` on duplicate SKU |
| `GET /products` | List (active only by default; `include_inactive`, `limit`, `offset`) |
| `GET /products/{id}` | One product (inactive ones included) |
| `PATCH /products/{id}` | Change `name`, `price`, `active`. Stock and SKU are rejected with `422` |
| `DELETE /products/{id}` | Soft delete (`active = false`), idempotent |
| `POST /products/{id}/restock` | Add incoming stock (`RESTOCK` movement). Accepts an `Idempotency-Key` header, see [Idempotency](#idempotency) |
| `GET /products/{id}/movements` | Stock ledger, newest first, paginated |
| `POST /orders` | Place an order. `201` when confirmed; `409` with `order_id`, `status`, `reason`, `product_id` when it was recorded as `FAILED`; `422` for invalid requests. Accepts an `Idempotency-Key` header, see [Idempotency](#idempotency) |
| `GET /orders/{id}` | Order with items (price snapshot) and total; a failed order also shows `failure_reason` and `failure_product_id` |
| `POST /orders/{id}/cancel` | Cancel a `PENDING` or `CONFIRMED` order: the stock is returned and, for a `CONFIRMED` one, the payment is refunded (`502` if the provider fails, and nothing changes); `409` otherwise |

## How an order is processed

```mermaid
sequenceDiagram
    participant C as Client
    participant S as OrderService
    participant DB as PostgreSQL
    C->>S: POST /orders
    Note over S: validate (duplicates, quantity)
    S->>DB: Tx1: check products, INSERT order PENDING + items (price snapshot)
    DB-->>S: committed
    loop retry on transient conflict (up to 20, backoff + jitter)
        S->>DB: Tx2: SELECT order FOR UPDATE
        S->>DB: reserve stock (strategy) + ORDER movements
        S->>DB: charge payment, order = CONFIRMED
    end
    alt Tx2 committed
        S-->>C: 201 CONFIRMED
    else no stock / payment declined / retries exhausted
        Note over DB: Tx2 rolled back: nothing was reserved
        S->>DB: Tx3: order = FAILED + reason
        S-->>C: 409 FAILED (order_id, reason, product_id)
    end
```

Why **three** transactions and not one? If a single transaction rolled back after a
failure, the `FAILED` order would be rolled back with it. We want a durable record of what
the customer tried, so the `PENDING` row is committed first (Tx1) and the failure is
written after Tx2's rollback (Tx3). The price snapshot (`unit_price`) keeps old orders
intact when a product's price changes later.

### Cancelling an order

Cancelling takes the same first lock as Tx2 (the order row), so a cancellation racing the
confirmation of the same order resolves cleanly either way. A `PENDING` order only changes
status: nothing was reserved or charged. A `CONFIRMED` order gets its stock back and its payment
refunded, in this order: lock the order, give the stock back, and call the payment provider
**last**. Anything that can fail on our side has already happened and rolls back with no effect
outside; if the refund itself fails, the whole cancellation rolls back, so the order stays
`CONFIRMED` with its stock still reserved, the client gets a `502`, and cancelling again is safe.
Both `charge` and `refund` are keyed by the order id, and the gateway contract requires them to be
idempotent per order, so a refund repeated after an unknown outcome does not pay twice. The refund
amount is the sum of the order's price snapshots, exactly what was charged.

### Idempotency

A client that retries after a timeout must not create a second order. `POST /orders` accepts an
`Idempotency-Key` header (1 to 128 characters of `A-Z a-z 0-9 . _ : -`; a UUID is the usual
choice). What a repeated key answers:

| Same key, and... | Answer |
|---|---|
| the original order was confirmed or cancelled | `201` with that order as it is now, plus `Idempotent-Replayed: true` |
| the original order failed (stock, payment) | the same `409` (same `order_id`, `reason`, `product_id`) plus `Idempotent-Replayed: true`; no second `FAILED` order |
| the original request is still running | `409` with `Retry-After: 1` |
| different items | `422`, nothing changes |

How it stays correct under concurrency: the key is inserted in the **same transaction as the
order** (Tx1) with `INSERT ... ON CONFLICT DO NOTHING`. So a key never exists without its order,
a crash cannot leave one pointing at nothing, and two simultaneous requests cannot both claim
it: the second waits for the first to commit and is then told it lost. The answer is derived from
the order, not stored, so it cannot drift from the truth. A request that Tx1 rejects (an unknown
or duplicated product) does not consume the key, and an unexpected error (a database failure)
releases it, since the order is closed and nothing was reserved: the retry starts over.

Things to know: keys are global, because the project has no accounts, so clients should use
random keys (a UUID). To try again after a failure, send a **new** key: a failure is the
recorded answer for its key, even if stock comes back later. Keys are forgotten after
`IDEMPOTENCY_TTL_HOURS` (24 by default).

`POST /products/{id}/restock` takes the same header with a simpler contract: a repeated key does
not add the stock again and returns the product as it is now (with `Idempotent-Replayed: true`);
the same key with another product or quantity is a `422`. A restock creates no order, so its keys
live in their own table and are scoped to the endpoint: the same string used for an order and for
a restock does not collide. The key is inserted in the same transaction that adds the stock, so
there is no "still running" case, and a restock that fails (unknown product, stock limit) rolls
the key back with it and does not consume it.

### Orders left PENDING

Tx1 commits the order as `PENDING` before Tx2 starts, so a crash in between would leave it that
way forever. A background task, the *reaper*, started with the app, runs every
`REAPER_INTERVAL_SECONDS` (60) and marks the orders still `PENDING` after
`PENDING_TIMEOUT_SECONDS` (300) as `FAILED` with an `Expired: ...` reason.

- **No stock is given back**: stock is only taken inside Tx2, in the transaction that confirms
  the order, so a `PENDING` order never reserved anything.
- **It never expires an order that is being processed.** It selects with
  `FOR UPDATE SKIP LOCKED`: an order that a Tx2 or a cancellation holds is skipped, and several
  reapers (several workers) never take the same order. If a slow Tx2 does arrive after the
  expiry, it finds the order no longer `PENDING` and aborts without taking stock.
- **The timeout must be longer than the slowest legitimate Tx2**, retries included.
- **It expires orders instead of finishing them**: the client that created the order is long
  gone, and charging it later would surprise them.

The same task deletes idempotency keys older than the TTL.

### Data model

```mermaid
erDiagram
    products ||--o{ order_items : "sold in"
    orders ||--|{ order_items : contains
    products ||--o{ stock_movements : "ledger of"
    orders |o--o{ stock_movements : "caused by"
    orders ||--o| idempotency_keys : "has key"
    products |o--o{ orders : "failed on"
    products {
        bigint id PK
        varchar sku UK
        varchar name
        numeric price "CHECK >= 0"
        int available_quantity "CHECK >= 0"
        int version "bumped on every stock change"
        bool active "soft delete"
    }
    orders {
        bigint id PK
        varchar status "PENDING CONFIRMED CANCELLED FAILED"
        varchar failure_reason
        bigint failure_product_id FK
        timestamptz created_at
        timestamptz updated_at
    }
    order_items {
        bigint order_id PK
        bigint product_id PK
        int quantity "CHECK > 0"
        numeric unit_price "snapshot"
    }
    stock_movements {
        bigint id PK
        bigint product_id FK
        int delta "CHECK <> 0"
        varchar reason "INITIAL RESTOCK ORDER CANCELLATION"
        bigint order_id FK
        timestamptz created_at
    }
    idempotency_keys {
        varchar key PK "chosen by the client"
        varchar request_hash "sha256 of the items"
        bigint order_id FK
        timestamptz created_at
    }
    restock_idempotency_keys {
        varchar key PK "chosen by the client"
        varchar request_hash "sha256 of product and quantity"
        bigint product_id "not a foreign key"
        timestamptz created_at
    }
```

**Invariant:** for every product, `SUM(stock_movements.delta) = available_quantity`, and a
stock change and its movement are always written in the same transaction. The tests check
it three independent ways (the column, the sum of the ledger, and incoming stock minus the
quantity of `CONFIRMED` orders computed from `order_items`).

The database is the last line of defense, independent of application code: `CHECK`
constraints reject negative stock, negative prices, empty movements and non-positive
quantities, and the composite primary key of `order_items` rejects the same product twice
in one order.

## Locking strategies

Select with `LOCK_STRATEGY=pessimistic|optimistic|atomic`. All three implement the same
`StockReserver` interface (`reserve`, `release`, `restock`) and pass the same tests.

**Pessimistic** (default): `SELECT ... FOR UPDATE` on every product of the order, then
check and debit. Concurrent orders for a product queue on the row lock, so the check and
the debit can never interleave. Simple and always correct; the cost is waiting while
someone else holds the lock.

**Optimistic**: no lock is held while deciding. Read `(quantity, version)`, then one atomic
statement:

```sql
UPDATE products SET available_quantity = available_quantity - :q, version = version + 1
WHERE id = :id AND version = :seen_version AND available_quantity >= :q
```

Zero rows updated means someone else changed the product first. (The `UPDATE` itself still
takes the row lock until the transaction ends, so concurrent attempts on the *same* row queue
up in PostgreSQL even here; see the next section.) The code re-reads to tell
a real shortage (business failure, never retried) from a lost race (the whole Tx2 is
re-run after an exponential backoff with full jitter, up to `MAX_RETRIES` times).

**Atomic**: check and debit in a single statement, with no read first and no version:

```sql
UPDATE products SET available_quantity = available_quantity - :q, version = version + 1
WHERE id = :id AND available_quantity >= :q
```

Under `READ COMMITTED` a concurrent `UPDATE` of the same row waits for the first one to finish
and then re-evaluates its `WHERE` against the newest committed row. Because the "is there
enough?" test and the debit are the same statement, nothing can slip in between them, so no
update can be lost without any version column. Zero rows updated can only mean there is really
not enough stock, so there is nothing to retry. It was added after the measurements below
showed the version-based strategy collapsing on a hot row.

**Deadlock avoidance:** the order row is always locked first, then products in ascending
id order (the atomic strategy updates rows in that order too). Orders `(A, B)` and `(B, A)` therefore queue instead of deadlocking (there is a
test with 100 of them at once).

### Benchmark

`make bench`: 100 simultaneous orders of one unit on a single product, median of 7 runs
(the counts are from the last run). Measured on an 8-core WSL2 machine with PostgreSQL 16 in
Podman; take the absolute numbers as indicative and the ratios as the interesting part.

| Scenario | Strategy | Time | Confirmed | No stock | Contention | Retries |
|---|---|---|---|---|---|---|
| 100 orders, stock 10 | pessimistic | 1191 ms | 10 | 90 | 0 | 0 |
| 100 orders, stock 10 | optimistic | 2848 ms | 10 | 90 | 0 | 317 |
| 100 orders, stock 10 | atomic | 1518 ms | 10 | 90 | 0 | 0 |
| 100 orders, stock 100 | pessimistic | 1800 ms | 100 | 0 | 0 | 0 |
| 100 orders, stock 100 | optimistic | 9019 ms | 75 | 0 | 25 | 1409 |
| 100 orders, stock 100 | atomic | 1788 ms | 100 | 0 | 0 | 0 |

What to take from it:

- All three strategies keep the stock and the ledger consistent. What differs is the cost
  and, for the optimistic one, how many orders it loses.
- **Pessimistic and atomic perform alike** and never retry: both just queue on the row.
  With plenty of stock they tie (1800 against 1788 ms); with scarce stock the atomic one was
  about 25% slower here, which I have not investigated.
- **Optimistic is the outlier on one hot product.** Every order can succeed when stock is
  plentiful, so every loser retries (1409 retries for 100 orders), it is five times slower,
  and it can **fail orders by contention**: an order loses more races than the retry limit
  allows and is recorded as `FAILED` with a reason that is *not* "insufficient stock". That
  varies from run to run (25 of 100 here, 0 in an earlier run) and grows quickly with the
  number of simultaneous orders: with 150 orders for 150 units and the default
  `MAX_RETRIES=20`, only 37 to 44 orders were confirmed in six runs (the stock stayed
  consistent, but about 110 sales were lost). Raising `MAX_RETRIES` to 200 confirmed all 150,
  at the price of about 25 s against 2.2 s for the pessimistic strategy.
- Optimistic pays off when conflicts are **rare** (many products, few buyers each): no lock
  is held while deciding, and almost every `UPDATE` succeeds on the first try. This benchmark
  deliberately measures the opposite, the hardest case.

## Demo page

A single page (plain HTML and JavaScript, no build step) to watch the race happen instead
of reading about it:

```bash
ENABLE_DEMO=true make up         # or: ENABLE_DEMO=true make run
# then open http://localhost:8000/demo
```

Pick a strategy, the initial stock and the number of simultaneous orders (default: 100
orders for 10 units), and press **Run**, or **Compare all four** to run them one after the
other. Each run appends a row with the confirmed and failed counts, the time, the retries
and a verdict. With the pessimistic, optimistic and atomic strategies you get exactly 10 confirmed
orders and a consistent ledger (try 150 orders for 150 units to see the optimistic strategy
lose orders to contention, flagged in the verdict, while the atomic one confirms all of them);
with the **naive** one you get far more than 10 confirmed orders for 10 units, and the ledger
no longer explains the stock.

It is meant for local demonstrations only: it is off unless `ENABLE_DEMO=true`, runs one
burst at a time, caps a burst at 150 orders, and each run creates a temporary product and
deletes it (and its orders) afterwards. The same runner (`app/demo/runner.py`) powers
`make bench`.

### Why optimistic collapses on one hot row

Measured with the demo (optimistic, `MAX_RETRIES=20`, stock equal to the number of orders,
so every order could succeed; one run per column, so the shape is stable but the exact
numbers vary):

| Simultaneous orders | 20 | 40 | 60 | 80 | 100 | 120 | 150 |
|---|---|---|---|---|---|---|---|
| Confirmed | 20 | 40 | 60 | 75 | 53 | 49 | 37 |
| Time | 0.6 s | 1.6 s | 2.8 s | 5.4 s | 7.3 s | 9.2 s | 12.1 s |

There is a cliff between 60 and 80, and past it **more contenders confirm fewer orders**.
What the logs and `pg_stat_activity` show during a 150-order burst:

- 80 to 137 database sessions wait on one row lock (`Lock / tuple`) at the same time, with
  a single session holding it. All the attempts queue on the product row.
- An attempt therefore takes about 0.5 s, not the few milliseconds of its own work, and the
  backoff (tens of milliseconds) is negligible next to the queue.
- When an attempt finally gets the lock it usually finds that someone else bumped the
  version, so it fails and joins the back of the queue. Each order has 21 attempts, which
  last about 10 s, and in that time only about 40 orders get through. Every order that did
  not win made exactly 20 retries and gave up within about a second of the others.

So the loss is arithmetic, not bad luck: it is set by the retry budget and the length of the
queue, not by the stock, which is why the result barely changes from run to run. The
pessimistic strategy also queues on the row, but each order passes through the queue once
and leaves; the optimistic one passes through it up to 21 times, mostly to be told to retry.
Raising `MAX_RETRIES` to 200 confirms all 150 (in about 25 s).

The atomic strategy removes the cause instead of tuning around it: it has no version to lose
a race on, so with the same 150 orders for 150 units it confirms all of them in about 2.4 s
with zero retries, like the pessimistic one (60 orders: 0.9 s, 100 orders: 1.5 s).

## Tests

```bash
make test        # everything (starts and migrates the test database)
make test-unit   # only tests that need no database
```

- `tests/unit`: validation, retry/backoff (with injected clock and randomness), logging.
- `tests/integration`: the HTTP API and the database constraints against real PostgreSQL.
- `tests/concurrency`: real simultaneous orders with a 120-connection pool, so that every
  order holds its own connection:
  - 100 orders for 10 units on all three strategies: exactly 10 confirmed, 90 failed for lack of
    stock, nothing left `PENDING`, ledger equal to stock;
  - the naive reserver as a control experiment (it oversells);
  - crossed lock order, cancel racing the confirmation of the same order, restock racing
    orders, and a mixed battery followed by the three-way invariant check;
  - one smaller end-to-end test through HTTP.

## Configuration

Environment variables (or a `.env` file, see `.env.example`):

| Variable | Default | Meaning |
|---|---|---|
| `DATABASE_URL` | local PostgreSQL | SQLAlchemy async URL |
| `DB_POOL_SIZE`, `DB_MAX_OVERFLOW` | 10, 10 | Connection pool |
| `LOCK_STRATEGY` | `pessimistic` | `pessimistic`, `optimistic` or `atomic` |
| `MAX_RETRIES` | 20 | Extra attempts after a transient conflict |
| `RETRY_BASE_DELAY_MS` | 5 | Backoff base (doubles each retry, capped at 250 ms) |
| `LOG_LEVEL`, `LOG_FORMAT` | `INFO`, `json` | `json` or `text` |
| `REAPER_ENABLED` | `true` | Run the background task that expires stuck orders and old idempotency keys |
| `REAPER_INTERVAL_SECONDS` | 60 | How often it runs |
| `PENDING_TIMEOUT_SECONDS` | 300 | Age after which a `PENDING` order is expired (longer than the slowest Tx2) |
| `IDEMPOTENCY_TTL_HOURS` | 24 | How long an `Idempotency-Key` is remembered |
| `ENABLE_DEMO` | `false` | Serve `/demo` and `POST /demo/run` (local demonstrations only) |

## Observability

Logs are one JSON object per line. Every line made while handling a request carries its
`request_id` (taken from `X-Request-ID` when the client sends a sane one, generated
otherwise, and returned in the response), and every line about an order carries its
`order_id`, so a single order can be followed from the request to the retries to the
outcome.

## Project layout

```
app/
  api/        HTTP layer: routers, central error handling, middleware, dependencies
  domain/     models, enums, domain errors
  services/   OrderService (Tx1/Tx2/Tx3, cancel, idempotency), StockService (restock, history),
              reaper (expires stuck orders), products
  stock/      StockReserver interface, pessimistic, optimistic and atomic strategies
  payment/    PaymentGateway interface and a fake implementation
  demo/       burst runner, the naive strategy and the demo page (ENABLE_DEMO)
  db/         engine and sessions, retry with backoff
migrations/   Alembic
scripts/      benchmark (uses the demo runner)
tests/        unit, integration, concurrency, support
```

## Known limitations

These are deliberate scope cuts, not oversights:

- **The payment runs inside Tx2**, while the row locks are held, so a slow provider holds
  up other orders for the same products. A real system would reserve, release the locks,
  charge, and confirm or compensate. Also, a retry after the charge (deadlock or
  serialization failure) would charge again, and so would a Tx2 that dies after charging: the
  charge itself needs an idempotency key (the order id would do), and nothing refunds a charge
  whose Tx2 died before confirming the order. The refund has the same limitation: it runs
  under the order's row lock.
- **Stuck orders are expired, not finished.** The reaper marks them `FAILED`; it never
  completes them, and it cannot refund a charge made by a Tx2 that then died (previous point).
- **Idempotency covers `POST /orders` and restock.** The other writes are safe to repeat on
  their own: a repeated cancellation is a `409` (the order is already cancelled), a repeated
  product creation a `409` on the unique SKU, a repeated `PATCH` or `DELETE` changes nothing
  further. Keys are global per endpoint, since there are no accounts, and are forgotten after
  24 hours.
- **A single hot row is a throughput ceiling for every strategy:** they serialize on it
  (by waiting, or by retrying in the optimistic case). Sharding the stock of very hot products would be
  the next step.
- **Optimistic can fail orders by contention** after exhausting its retries (see the
  benchmark).
- No authentication, rate limiting, cache or read replicas; one PostgreSQL instance with
  `READ COMMITTED` isolation and explicit locks.

## License

MIT, see [LICENSE](LICENSE).
