from app.config import LockStrategy
from app.stock.base import StockReserver
from app.stock.pessimistic import PessimisticStockReserver

__all__ = ["StockReserver", "build_reserver"]


def build_reserver(strategy: LockStrategy) -> StockReserver:
    match strategy:
        case "pessimistic":
            return PessimisticStockReserver()
        case "optimistic":
            raise NotImplementedError("optimistic strategy is added in a following commit")
