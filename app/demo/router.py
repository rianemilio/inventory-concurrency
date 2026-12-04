from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from app.config import Settings
from app.demo.runner import DemoStrategy, run_demo

router = APIRouter(prefix="/demo", tags=["demo"])

_PAGE = (Path(__file__).parent / "static" / "index.html").read_text(encoding="utf-8")

# The runner opens one connection per order, and the development database allows 200.
MAX_ORDERS = 150
MAX_STOCK = 100_000


class DemoRunRequest(BaseModel):
    strategy: DemoStrategy
    stock: Annotated[int, Field(ge=1, le=MAX_STOCK)] = 10
    orders: Annotated[int, Field(ge=1, le=MAX_ORDERS)] = 100


class DemoRunResponse(BaseModel):
    strategy: DemoStrategy
    stock: int
    orders: int
    seconds: float
    confirmed: int
    no_stock: int
    contention: int
    errors: int
    retries: int
    final_stock: int
    ledger: int
    expected: int
    invariant_ok: bool
    oversold: bool


@router.get("", response_class=HTMLResponse, include_in_schema=False)
async def page() -> str:
    return _PAGE


@router.post("/run")
async def run(body: DemoRunRequest, request: Request) -> DemoRunResponse:
    lock = request.app.state.demo_lock
    # One run at a time: they would compete for the database and distort each other.
    if lock.locked():
        raise HTTPException(status.HTTP_409_CONFLICT, detail="A demo run is already in progress")
    settings: Settings = request.app.state.settings
    async with lock:
        result = await run_demo(settings, body.strategy, stock=body.stock, orders=body.orders)
    return DemoRunResponse(
        strategy=result.strategy,
        stock=result.stock,
        orders=result.orders,
        seconds=result.seconds,
        confirmed=result.confirmed,
        no_stock=result.no_stock,
        contention=result.contention,
        errors=result.errors,
        retries=result.retries,
        final_stock=result.final_stock,
        ledger=result.ledger,
        expected=result.expected,
        invariant_ok=result.invariant_ok,
        oversold=result.oversold,
    )
