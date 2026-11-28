# Estoque

Inventory management API focused on **concurrency and consistency**: stock must never go
negative, multi-item orders are atomic, and every stock change is auditable.

> Work in progress. The full README (architecture, lock strategy comparison, trade-offs,
> known limitations) comes in the final phase. Portuguese version: [README.pt-BR.md](README.pt-BR.md).

## Quick start

```bash
docker compose up --build      # or podman-compose; API on http://localhost:8000 (docs at /docs), runs migrations
make install                   # local dev dependencies (requires uv)
make lint typecheck test       # what CI runs
```
