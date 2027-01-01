"""Single-writer ledger mutations and venue events for Binance Paper."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass

from event.type import ExchangeAccountUpdate, ExchangeOrderUpdate
from infrastructure.logger import logger

from .paper_matching import PaperVenueState
from .paper_state import (
    TERMINAL_ORDER_STATUSES,
    PaperOrder,
    PaperPosition,
)


@dataclass(frozen=True, slots=True)
class PaperLedgerConfig:
    balance_asset: str
    max_order_history: int


@dataclass(frozen=True, slots=True)
class PaperLedgerPort:
    """Calculations and effects the single-writer ledger may request."""

    reduce_only_fill_cap: Callable[[PaperOrder], float]
    fee_rate: Callable[[PaperOrder, bool], float]
    quote_asset: Callable[[str], str]
    mark_price: Callable[[str], float]
    remove_from_later_local_queue: Callable[[PaperOrder, float], object]
    account_metrics: Callable[[], dict]
    worker_running: Callable[[], bool]
    symbols: Callable[[], tuple[str, ...]]
    submit_worker: Callable[[str, object], bool]
    publish_order_update: Callable[[ExchangeOrderUpdate], None]
    publish_account_update: Callable[[ExchangeAccountUpdate], None]


class PaperLedger:
    """Apply fills atomically on the Paper matching worker."""

    __slots__ = ("_config", "_monotonic_fn", "_port", "_state", "_wall_time_fn")

    def __init__(
        self,
        state: PaperVenueState,
        port: PaperLedgerPort,
        config: PaperLedgerConfig,
        *,
        wall_time_fn: Callable[[], float] = time.time,
        monotonic_fn: Callable[[], float] = time.perf_counter,
    ):
        self._state = state
        self._port = port
        self._config = config
        self._wall_time_fn = wall_time_fn
        self._monotonic_fn = monotonic_fn

    @property
    def state(self) -> PaperVenueState:
        return self._state

    def apply_fill(
        self,
        order: PaperOrder,
        quantity: float,
        price: float,
        *,
        is_maker: bool,
        fill_context: dict | None = None,
    ):
        state = self._state
        port = self._port
        quantity = min(
            float(quantity),
            order.remaining,
            port.reduce_only_fill_cap(order),
        )
        if quantity <= 1e-12:
            return False
        transaction_time = self._wall_time_fn()
        context = dict(fill_context) if isinstance(fill_context, dict) else {}
        book = state.books.get(order.request.symbol)
        best_bid_at_fill = None
        best_ask_at_fill = None
        if book is not None:
            best_bid_at_fill = float(book.get_best_bid()[0] or 0.0) or None
            best_ask_at_fill = float(book.get_best_ask()[0] or 0.0) or None
        mid_at_fill = (
            (best_bid_at_fill + best_ask_at_fill) / 2.0
            if best_bid_at_fill is not None
            and best_ask_at_fill is not None
            else None
        )
        quote_age_ms = max(
            0.0,
            (self._monotonic_fn() - order.created_monotonic) * 1000.0,
        )
        realized_pnl = self.apply_position_fill(
            order.request.symbol,
            order.request.side,
            quantity,
            float(price),
        )
        fee_rate = port.fee_rate(order, is_maker)
        commission = quantity * float(price) * fee_rate
        quote_asset = port.quote_asset(order.request.symbol)
        state.balances.setdefault(quote_asset, 0.0)
        state.balances[quote_asset] += realized_pnl - commission

        order.cum_filled_qty += quantity
        order.cumulative_cost += quantity * float(price)
        order.avg_price = order.cumulative_cost / order.cum_filled_qty
        order.update_ms = int(transaction_time * 1000)
        order.status = (
            "FILLED" if order.remaining <= 1e-9 else "PARTIALLY_FILLED"
        )

        state.paper_trade_sequence += 1
        paper_trade_id = state.paper_trade_sequence
        trade_payload = {
            "symbol": order.request.symbol,
            "id": paper_trade_id,
            "orderId": order.exchange_oid,
            "side": order.request.side,
            "price": f"{float(price):.12g}",
            "qty": f"{quantity:.12g}",
            "realizedPnl": f"{realized_pnl:.12g}",
            "commission": f"{commission:.12g}",
            "commissionAsset": quote_asset,
            "time": order.update_ms,
            "maker": bool(is_maker),
            "buyer": order.request.side == "BUY",
            "_simulated": True,
            "_fillModel": order.fill_model,
        }
        state.trades.append(trade_payload)
        self.emit_order_event(
            order,
            status=order.status,
            filled_qty=quantity,
            filled_price=float(price),
            transaction_time=transaction_time,
            commission=commission,
            commission_asset=quote_asset,
            realized_pnl=realized_pnl,
            is_maker=is_maker,
            trade_id=paper_trade_id,
            fill_trigger=str(
                context.get(
                    "fill_trigger",
                    "orderbook" if not is_maker else "",
                )
                or ""
            ),
            market_trade_id=int(
                context.get("market_trade_id", -1) or -1
            ),
            market_trade_price=context.get("market_trade_price"),
            market_trade_qty=context.get("market_trade_qty"),
            market_trade_exchange_time=context.get(
                "market_trade_exchange_time"
            ),
            market_trade_received_time=context.get(
                "market_trade_received_time"
            ),
            market_trade_clock_offset_ms=context.get(
                "market_trade_clock_offset_ms"
            ),
            market_trade_transport_latency_ms=context.get(
                "market_trade_transport_latency_ms"
            ),
            market_trade_local_age_ms=context.get(
                "market_trade_local_age_ms"
            ),
            queue_ahead_before=context.get("queue_ahead_before"),
            best_bid_at_fill=best_bid_at_fill,
            best_ask_at_fill=best_ask_at_fill,
            mid_at_fill=mid_at_fill,
            quote_age_ms=quote_age_ms,
        )
        self.emit_account_update(
            order.request.symbol,
            transaction_time=transaction_time,
            reason="ORDER",
        )
        return True

    def apply_position_fill(
        self,
        symbol: str,
        side: str,
        quantity: float,
        price: float,
    ) -> float:
        position = self._state.positions.setdefault(symbol, PaperPosition())
        current = float(position.quantity)
        average = float(position.entry_price)
        signed_quantity = quantity if side == "BUY" else -quantity
        next_quantity = current + signed_quantity
        realized = 0.0

        increasing = (
            abs(current) <= 1e-12
            or (current > 0.0 and signed_quantity > 0.0)
            or (current < 0.0 and signed_quantity < 0.0)
        )
        if increasing:
            total_quantity = abs(current) + quantity
            position.entry_price = (
                (abs(current) * average + quantity * price) / total_quantity
                if total_quantity > 0.0
                else 0.0
            )
        else:
            closing_quantity = min(abs(current), quantity)
            if current > 0.0:
                realized = (price - average) * closing_quantity
            else:
                realized = (average - price) * closing_quantity

        position.quantity = next_quantity
        if abs(next_quantity) <= 1e-9:
            position.quantity = 0.0
            position.entry_price = 0.0
        elif current > 0.0 > next_quantity or current < 0.0 < next_quantity:
            position.entry_price = price
        return realized

    def expire_order(self, order: PaperOrder, reason: str):
        if not order.active:
            return False
        removed = order.remaining
        order.status = "EXPIRED"
        order.update_ms = int(self._wall_time_fn() * 1000)
        self._port.remove_from_later_local_queue(order, removed)
        self.emit_order_event(
            order,
            status="EXPIRED",
            transaction_time=order.update_ms / 1000.0,
        )
        logger.info(f"[BINANCE_PAPER] Expired {order.client_oid}: {reason}")
        return True

    def cancel_order(self, order: PaperOrder, reason: str):
        if not order.active:
            return False
        removed = order.remaining
        order.status = "CANCELED"
        order.update_ms = int(self._wall_time_fn() * 1000)
        self._port.remove_from_later_local_queue(order, removed)
        self.emit_order_event(
            order,
            status="CANCELED",
            transaction_time=order.update_ms / 1000.0,
        )
        logger.info(f"[BINANCE_PAPER] Canceled {order.client_oid}: {reason}")
        return True

    def emit_order_event(
        self,
        order: PaperOrder,
        *,
        status: str,
        transaction_time: float,
        filled_qty: float = 0.0,
        filled_price: float = 0.0,
        commission: float | None = None,
        commission_asset: str = "",
        realized_pnl: float | None = None,
        is_maker: bool | None = None,
        trade_id: int = -1,
        fill_trigger: str = "",
        market_trade_id: int = -1,
        market_trade_price: float | None = None,
        market_trade_qty: float | None = None,
        market_trade_exchange_time: float | None = None,
        market_trade_received_time: float | None = None,
        market_trade_clock_offset_ms: float | None = None,
        market_trade_transport_latency_ms: float | None = None,
        market_trade_local_age_ms: float | None = None,
        queue_ahead_before: float | None = None,
        best_bid_at_fill: float | None = None,
        best_ask_at_fill: float | None = None,
        mid_at_fill: float | None = None,
        quote_age_ms: float | None = None,
    ):
        state = self._state
        state.event_sequence += 1
        self._port.publish_order_update(
            ExchangeOrderUpdate(
                client_oid=order.client_oid,
                exchange_oid=order.exchange_oid,
                symbol=order.request.symbol,
                status=status,
                filled_qty=float(filled_qty),
                filled_price=float(filled_price),
                cum_filled_qty=float(order.cum_filled_qty),
                update_time=float(transaction_time),
                seq=state.event_sequence,
                commission=commission,
                commission_asset=commission_asset,
                realized_pnl=realized_pnl,
                is_maker=is_maker,
                trade_id=int(trade_id),
                order_type=order.request.order_type,
                time_in_force=order.request.time_in_force,
                fill_model=order.fill_model,
                fill_trigger=fill_trigger,
                market_trade_id=market_trade_id,
                market_trade_price=market_trade_price,
                market_trade_qty=market_trade_qty,
                market_trade_exchange_time=market_trade_exchange_time,
                market_trade_received_time=market_trade_received_time,
                market_trade_clock_offset_ms=market_trade_clock_offset_ms,
                market_trade_transport_latency_ms=(
                    market_trade_transport_latency_ms
                ),
                market_trade_local_age_ms=market_trade_local_age_ms,
                queue_ahead_before=queue_ahead_before,
                best_bid_at_fill=best_bid_at_fill,
                best_ask_at_fill=best_ask_at_fill,
                mid_at_fill=mid_at_fill,
                quote_age_ms=quote_age_ms,
            )
        )

    def emit_account_update(
        self,
        symbol: str,
        *,
        transaction_time: float,
        reason: str,
    ):
        state = self._state
        metrics = self._port.account_metrics()
        balances = {
            asset: {
                "wallet_balance": float(wallet),
                "available_balance": float(
                    metrics["available_by_asset"].get(asset, wallet)
                ),
            }
            for asset, wallet in state.balances.items()
        }
        position = state.positions.get(symbol, PaperPosition())
        mark = self._port.mark_price(symbol)
        unrealized = (
            (mark - position.entry_price) * position.quantity
            if mark > 0.0 and abs(position.quantity) > 1e-12
            else 0.0
        )
        self._port.publish_account_update(
            ExchangeAccountUpdate(
                asset=self._config.balance_asset,
                wallet_balance=float(metrics["wallet_balance"]),
                available_balance=float(metrics["available_balance"]),
                balances=balances,
                positions={
                    symbol: {
                        "volume": float(position.quantity),
                        "entry_price": float(position.entry_price),
                        "unrealized_pnl": float(unrealized),
                    }
                },
                reason=reason,
                event_time=float(transaction_time),
            )
        )

    def emit_full_account_update(self, reason: str):
        if not self._port.worker_running():
            return False
        return self._port.submit_worker("emit_full_account", reason)

    def emit_full_account_update_internal(self, reason: str):
        state = self._state
        metrics = self._port.account_metrics()
        balances = {
            asset: {
                "wallet_balance": float(wallet),
                "available_balance": float(
                    metrics["available_by_asset"].get(asset, wallet)
                ),
            }
            for asset, wallet in state.balances.items()
        }
        positions = {}
        for symbol in self._port.symbols():
            position = state.positions.get(symbol, PaperPosition())
            mark = self._port.mark_price(symbol)
            positions[symbol] = {
                "volume": float(position.quantity),
                "entry_price": float(position.entry_price),
                "unrealized_pnl": float(
                    (mark - position.entry_price) * position.quantity
                    if mark > 0.0 and abs(position.quantity) > 1e-12
                    else 0.0
                ),
            }
        self._port.publish_account_update(
            ExchangeAccountUpdate(
                asset=self._config.balance_asset,
                wallet_balance=float(metrics["wallet_balance"]),
                available_balance=float(metrics["available_balance"]),
                balances=balances,
                positions=positions,
                reason=reason,
                event_time=self._wall_time_fn(),
            )
        )
        return True

    def prune_terminal_orders(self):
        state = self._state
        excess = len(state.orders) - self._config.max_order_history
        if excess <= 0:
            return
        removable = sorted(
            (
                order
                for order in state.orders.values()
                if order.status in TERMINAL_ORDER_STATUSES
            ),
            key=lambda order: (order.update_ms, order.accept_seq),
        )
        for order in removable[:excess]:
            state.orders.pop(order.client_oid, None)
            state.exchange_to_client.pop(order.exchange_oid, None)
