"""Deterministic replay venue built on PaperMatchingEngine and PaperLedger."""

from __future__ import annotations

import copy
import math
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from event.type import (
    EVENT_EXCHANGE_ACCOUNT_UPDATE,
    EVENT_EXCHANGE_ORDER_UPDATE,
    TIF_FOK,
    TIF_GTX,
    TIF_IOC,
    TIF_RPI,
    AggTradeData,
    CancelRequest,
    CommandOutcome,
    Event,
    ExchangeAccountUpdate,
    ExchangeOrderUpdate,
    GatewayCommandResult,
    GatewayState,
    OrderBook,
    OrderRequest,
)
from gateway.binance.paper_ledger import (
    PaperLedger,
    PaperLedgerConfig,
    PaperLedgerPort,
)
from gateway.binance.paper_matching import (
    PaperMatchingEngine,
    PaperMatchingPolicy,
    PaperMatchingPort,
    PaperVenueState,
)
from gateway.binance.paper_state import PaperOrder, PaperPosition

from .clock import DeterministicEventEngine, SimulatedClock

# Event priorities at identical simulated timestamps:
# venue market moves -> venue order/cancel arrivals -> engine callbacks.
PRIO_VENUE_TRADE = 0
PRIO_VENUE_TICKER = 1
PRIO_VENUE_DEPTH = 2
PRIO_VENUE_MARK = 3
PRIO_VENUE_COMMIT_ORDER = 4
PRIO_VENUE_CANCEL_ORDER = 5
PRIO_ENGINE_EXCHANGE_ORDER_UPDATE = 6
PRIO_ENGINE_EXCHANGE_ACCOUNT_UPDATE = 7
PRIO_ENGINE_MARK = 8
PRIO_ENGINE_TRADE = 9
PRIO_ENGINE_DEPTH = 10
PRIO_ENGINE_TICKER = 11

EPS = 1e-12


class _ReplayResponse:
    """Minimal requests.Response-compatible payload for OMS cancel calls."""

    def __init__(self, status_code: int = 200, payload: Any = None) -> None:
        self.status_code = int(status_code)
        self._payload = {} if payload is None else payload

    def json(self) -> Any:
        return copy.deepcopy(self._payload)


@dataclass(slots=True)
class LatencyModel:
    """One-way network + venue latency sampler for orders, cancels, and acks."""

    order_latency_ms: float = 5.0
    cancel_latency_ms: float = 5.0
    return_latency_ms: float = 5.0
    one_way_samples_ms: np.ndarray | None = None
    seed: int = 7
    _rng: np.random.Generator = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self.order_latency_ms = max(0.0, float(self.order_latency_ms))
        self.cancel_latency_ms = max(0.0, float(self.cancel_latency_ms))
        self.return_latency_ms = max(0.0, float(self.return_latency_ms))
        if self.one_way_samples_ms is not None:
            arr = np.asarray(self.one_way_samples_ms, dtype=float)
            arr = arr[np.isfinite(arr) & (arr >= 0.0)]
            if arr.size == 0:
                raise ValueError("one_way_samples_ms must contain non-negative finite values")
            self.one_way_samples_ms = arr
        self._rng = np.random.default_rng(self.seed)

    @classmethod
    def from_csv(
        cls,
        csv_path: str | Path,
        *,
        probe: str = "binance_ws_api_rtt",
        extra_venue_ms: float = 0.0,
        seed: int = 7,
    ) -> LatencyModel:
        frame = pd.read_csv(csv_path)
        if "probe" not in frame.columns or "ms" not in frame.columns:
            raise ValueError(f"Latency CSV missing probe/ms columns: {csv_path}")
        rtt = frame.loc[frame["probe"] == probe, "ms"].to_numpy(dtype=float)
        rtt = rtt[np.isfinite(rtt) & (rtt >= 0.0)]
        if rtt.size == 0:
            raise ValueError(f"No {probe!r} samples found in {csv_path}")
        one_way = rtt / 2.0 + max(0.0, float(extra_venue_ms))
        return cls(
            order_latency_ms=float(np.median(one_way)),
            cancel_latency_ms=float(np.median(one_way)),
            return_latency_ms=float(np.median(one_way)),
            one_way_samples_ms=one_way,
            seed=seed,
        )

    def _sample_ms(self, fixed_ms: float) -> float:
        if self.one_way_samples_ms is not None:
            return float(self._rng.choice(self.one_way_samples_ms))
        return fixed_ms

    def sample_order_s(self) -> float:
        return self._sample_ms(self.order_latency_ms) / 1000.0

    def sample_cancel_s(self) -> float:
        return self._sample_ms(self.cancel_latency_ms) / 1000.0

    def sample_return_s(self) -> float:
        return self._sample_ms(self.return_latency_ms) / 1000.0


@dataclass(slots=True)
class SimulatedOrderRecord:
    client_oid: str
    exchange_oid: str
    symbol: str
    side: str
    order_type: str
    time_in_force: str
    post_only: bool
    reduce_only: bool
    price: float
    qty: float
    submit_time: float
    venue_accept_time: float | None = None
    venue_terminal_time: float | None = None
    cancel_request_time: float | None = None
    initial_queue_ahead: float | None = None
    cum_filled_qty: float = 0.0
    avg_price: float = 0.0
    terminal_status: str = ""
    terminal_reason: str = ""
    strategy_id: str = ""
    engine_accept_time: float | None = None
    engine_terminal_time: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "client_oid": self.client_oid,
            "exchange_oid": self.exchange_oid,
            "symbol": self.symbol,
            "side": self.side,
            "order_type": self.order_type,
            "time_in_force": self.time_in_force,
            "post_only": self.post_only,
            "reduce_only": self.reduce_only,
            "price": self.price,
            "qty": self.qty,
            "submit_time": self.submit_time,
            "venue_accept_time": self.venue_accept_time,
            "venue_terminal_time": self.venue_terminal_time,
            "cancel_request_time": self.cancel_request_time,
            "initial_queue_ahead": self.initial_queue_ahead,
            "cum_filled_qty": self.cum_filled_qty,
            "avg_price": self.avg_price,
            "terminal_status": self.terminal_status,
            "terminal_reason": self.terminal_reason,
            "strategy_id": self.strategy_id,
            "engine_accept_time": self.engine_accept_time,
            "engine_terminal_time": self.engine_terminal_time,
        }


@dataclass(slots=True)
class SimulatedFillRecord:
    t: float
    trade_id: int
    client_oid: str
    exchange_oid: str
    symbol: str
    side: str
    price: float
    qty: float
    notional: float
    commission: float
    realized_pnl: float
    is_maker: bool
    fill_trigger: str
    queue_ahead_before: float | None
    quote_age_ms: float | None
    best_bid_at_fill: float | None
    best_ask_at_fill: float | None
    mid_at_fill: float | None
    placed_t: float
    submit_t: float
    strategy_id: str = ""
    engine_receive_t: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "t": self.t,
            "trade_id": self.trade_id,
            "client_oid": self.client_oid,
            "exchange_oid": self.exchange_oid,
            "symbol": self.symbol,
            "side": self.side,
            "price": self.price,
            "qty": self.qty,
            "notional": self.notional,
            "commission": self.commission,
            "realized_pnl": self.realized_pnl,
            "is_maker": self.is_maker,
            "fill_trigger": self.fill_trigger,
            "queue_ahead_before": self.queue_ahead_before,
            "quote_age_ms": self.quote_age_ms,
            "best_bid_at_fill": self.best_bid_at_fill,
            "best_ask_at_fill": self.best_ask_at_fill,
            "mid_at_fill": self.mid_at_fill,
            "placed_t": self.placed_t,
            "submit_t": self.submit_t,
            "strategy_id": self.strategy_id,
            "engine_receive_t": self.engine_receive_t,
        }


class ReplayVenueGateway:
    """Single-threaded deterministic venue matching engine for production replay."""

    gateway_name = "BINANCE_REPLAY"
    supports_emergency_query_priority = False

    def __init__(
        self,
        *,
        clock: SimulatedClock,
        event_engine: DeterministicEventEngine,
        schedule_event: Callable[[float, int, Callable[[], None]], None],
        symbols: tuple[str, ...],
        initial_balance_usdt: float = 10_000.0,
        balance_asset: str = "USDT",
        leverage: float = 10.0,
        maintenance_margin_rate: float = 0.005,
        policy: PaperMatchingPolicy | None = None,
        latency_model: LatencyModel | None = None,
        cross_fills: bool = True,
        max_order_history: int = 100_000,
    ) -> None:
        self._clock = clock
        self._event_engine = event_engine
        self._schedule_event = schedule_event
        self.symbols = tuple(str(s).upper() for s in symbols)
        self.balance_asset = str(balance_asset or "USDT").upper()
        self.leverage = max(1.0, float(leverage or 10.0))
        self.maintenance_margin_rate = max(
            0.0,
            float(maintenance_margin_rate or 0.005),
        )
        self.target_leverage = int(round(self.leverage))
        self.target_margin_type = "CROSSED"
        self.target_position_mode = "ONE_WAY"
        self.account_configuration_mode = "verify_only"
        self.environment = "paper"
        self.state = GatewayState.READY
        self.cross_fills = bool(cross_fills)
        self.latency_model = latency_model or LatencyModel()
        self._policy = policy or PaperMatchingPolicy(
            rpi_fill_model="public_trade_proxy",
            cancel_ahead_fraction=0.0,
            market_order_max_slippage_bps=100.0,
            maker_fee=0.0,
            taker_fee=0.00025,
            rpi_commission_rate=0.0,
            rpi_commission_rates={},
            cancel_ahead_model="proportional",
        )
        self._venue_state = PaperVenueState(
            balances={self.balance_asset: float(initial_balance_usdt)},
        )
        self._ledger = PaperLedger(
            self._venue_state,
            PaperLedgerPort(
                reduce_only_fill_cap=self._matching_reduce_only_cap,
                fee_rate=self._matching_fee_rate,
                quote_asset=self._quote_asset,
                mark_price=self._mark_price,
                remove_from_later_local_queue=self._remove_from_later_local_queue,
                account_metrics=self._account_metrics,
                worker_running=lambda: True,
                symbols=lambda: self.symbols,
                submit_worker=lambda _kind, _payload: True,
                publish_order_update=self._schedule_order_update,
                publish_account_update=self._schedule_account_update,
            ),
            PaperLedgerConfig(
                balance_asset=self.balance_asset,
                max_order_history=int(max_order_history),
            ),
            wall_time_fn=self._clock.wall_time,
            monotonic_fn=self._clock.monotonic,
        )
        self._matching = PaperMatchingEngine(
            self._venue_state,
            PaperMatchingPort(
                apply_fill=self._ledger.apply_fill,
                expire_order=self._ledger.expire_order,
            ),
            self._policy,
            monotonic_fn=self._clock.monotonic,
        )
        # Freshest touch from bookTicker or depth: (bid, bid_v, ask, ask_v).
        self._touch: dict[str, tuple[float, float, float, float]] = {}
        self._has_ticker: set[str] = set()
        self._last_outbound_arrive_t = 0.0
        self._last_inbound_deliver_t = 0.0
        self._canceled_before_commit: set[str] = set()
        self.order_records: dict[str, SimulatedOrderRecord] = {}
        self.fill_records: list[SimulatedFillRecord] = []

    def _matching_reduce_only_cap(self, order: PaperOrder) -> float:
        return self._matching.reduce_only_fill_cap(order)

    def _matching_fee_rate(self, order: PaperOrder, is_maker: bool) -> float:
        return self._matching.fee_rate(order, is_maker)

    def _remove_from_later_local_queue(
        self,
        order: PaperOrder,
        removed_quantity: float,
    ) -> object:
        return self._matching.remove_from_later_local_queue(order, removed_quantity)

    def _quote_asset(self, symbol: str) -> str:
        text = str(symbol or "").upper()
        for suffix in ("USDT", "USDC", "BUSD", "FDUSD"):
            if text.endswith(suffix):
                return suffix
        return self.balance_asset

    def _mark_price(self, symbol: str) -> float:
        mark = float(self._venue_state.marks.get(symbol, 0.0) or 0.0)
        if mark > 0.0:
            return mark
        touch = self._touch.get(symbol)
        if touch and touch[0] > 0.0 and touch[2] > 0.0:
            return (touch[0] + touch[2]) / 2.0
        book = self._venue_state.books.get(symbol)
        if book is not None:
            bid, _ = book.get_best_bid()
            ask, _ = book.get_best_ask()
            if bid > 0.0 and ask > 0.0:
                return (bid + ask) / 2.0
        return 0.0

    def _next_outbound_time(self, latency_s: float) -> float:
        now = self._clock.wall_time()
        arrive = max(now + max(0.0, latency_s), self._last_outbound_arrive_t)
        self._last_outbound_arrive_t = arrive
        return arrive

    def _next_inbound_time(self, latency_s: float) -> float:
        now = self._clock.wall_time()
        deliver = max(now + max(0.0, latency_s), self._last_inbound_deliver_t)
        self._last_inbound_deliver_t = deliver
        return deliver

    def _schedule_order_update(self, update: ExchangeOrderUpdate) -> None:
        now = self._clock.wall_time()
        record = self.order_records.get(update.client_oid)
        if record is not None:
            record.cum_filled_qty = float(update.cum_filled_qty)
            order = self._venue_state.orders.get(update.client_oid)
            if order is not None:
                record.avg_price = float(order.avg_price)
                if order.status in {"FILLED", "CANCELED", "EXPIRED", "REJECTED"}:
                    record.terminal_status = order.status
                    record.terminal_reason = order.terminal_reason
                    record.venue_terminal_time = now
            fill_appended = False
            if update.filled_qty > EPS:
                self.fill_records.append(
                    SimulatedFillRecord(
                        t=now,
                        trade_id=int(update.trade_id),
                        client_oid=update.client_oid,
                        exchange_oid=update.exchange_oid,
                        symbol=update.symbol,
                        side=record.side,
                        price=float(update.filled_price),
                        qty=float(update.filled_qty),
                        notional=float(update.filled_price) * float(update.filled_qty),
                        commission=float(update.commission or 0.0),
                        realized_pnl=float(update.realized_pnl or 0.0),
                        is_maker=bool(update.is_maker),
                        fill_trigger=str(update.fill_trigger or ""),
                        queue_ahead_before=update.queue_ahead_before,
                        quote_age_ms=update.quote_age_ms,
                        best_bid_at_fill=update.best_bid_at_fill,
                        best_ask_at_fill=update.best_ask_at_fill,
                        mid_at_fill=update.mid_at_fill,
                        placed_t=float(order.created_monotonic) if order is not None else now,
                        submit_t=record.submit_time,
                    )
                )
                fill_appended = True
        else:
            fill_appended = False

        deliver_t = self._next_inbound_time(self.latency_model.sample_return_s())
        if record is not None:
            if update.status == "NEW" and record.engine_accept_time is None:
                record.engine_accept_time = deliver_t
            order = self._venue_state.orders.get(update.client_oid)
            if order is not None and order.status in {
                "FILLED",
                "CANCELED",
                "EXPIRED",
                "REJECTED",
            }:
                record.engine_terminal_time = deliver_t
        if fill_appended:
            self.fill_records[-1].engine_receive_t = deliver_t

        def deliver() -> None:
            update.received_timestamp = deliver_t
            update.received_monotonic = deliver_t
            update.dispatch_timestamp = deliver_t
            update.dispatch_monotonic = deliver_t
            update.corrected_received_timestamp = deliver_t
            update.clock_offset_ms = 0.0
            self._event_engine.put(Event(EVENT_EXCHANGE_ORDER_UPDATE, update))

        self._schedule_event(deliver_t, PRIO_ENGINE_EXCHANGE_ORDER_UPDATE, deliver)

    def _schedule_account_update(self, update: ExchangeAccountUpdate) -> None:
        deliver_t = self._next_inbound_time(self.latency_model.sample_return_s())

        def deliver() -> None:
            update.received_timestamp = deliver_t
            update.received_monotonic = deliver_t
            update.dispatch_timestamp = deliver_t
            update.dispatch_monotonic = deliver_t
            update.corrected_received_timestamp = deliver_t
            update.clock_offset_ms = 0.0
            self._event_engine.put(Event(EVENT_EXCHANGE_ACCOUNT_UPDATE, update))

        self._schedule_event(deliver_t, PRIO_ENGINE_EXCHANGE_ACCOUNT_UPDATE, deliver)

    # ------------------------------------------------------------------
    # Venue market-data drivers (called on exchange/venue clock)
    # ------------------------------------------------------------------

    def on_venue_depth(self, book: OrderBook) -> None:
        self._matching.on_book(book)
        symbol = book.symbol.upper()
        if symbol not in self._has_ticker:
            bid, bid_v = book.get_best_bid()
            ask, ask_v = book.get_best_ask()
            if 0.0 < bid < ask:
                self._touch[symbol] = (float(bid), float(bid_v), float(ask), float(ask_v))
                if self.cross_fills:
                    self._check_cross_fills(symbol)

    def on_venue_ticker(
        self,
        symbol: str,
        bid: float,
        bid_size: float,
        ask: float,
        ask_size: float,
    ) -> None:
        key = symbol.upper()
        self._has_ticker.add(key)
        if 0.0 < bid < ask:
            self._touch[key] = (float(bid), float(bid_size), float(ask), float(ask_size))
            if self.cross_fills:
                self._check_cross_fills(key)

    def on_venue_trade(self, trade: AggTradeData) -> None:
        self._matching.on_market_trade(trade)

    def on_venue_mark(self, symbol: str, mark_price: float) -> None:
        if math.isfinite(mark_price) and mark_price > 0.0:
            self._venue_state.marks[symbol.upper()] = float(mark_price)

    def _check_cross_fills(self, symbol: str) -> None:
        touch = self._touch.get(symbol)
        if touch is None:
            return
        bid, _, ask, _ = touch
        candidates = sorted(
            (
                order
                for order in self._venue_state.orders.values()
                if order.active
                and order.committed
                and order.request.symbol == symbol
                and order.request.order_type == "LIMIT"
                and order.request.time_in_force not in {TIF_IOC, TIF_FOK}
            ),
            key=self._matching.passive_match_priority,
        )
        for order in candidates:
            price = float(order.request.price)
            crossed = (
                price >= ask - EPS
                if order.request.side == "BUY"
                else price <= bid + EPS
            )
            if not crossed:
                continue
            self._ledger.apply_fill(
                order,
                order.remaining,
                price,
                is_maker=True,
                fill_context={
                    "fill_trigger": "cross",
                    "queue_ahead_before": max(0.0, order.queue_ahead),
                },
            )

    # ------------------------------------------------------------------
    # OMS gateway interface (called on engine clock)
    # ------------------------------------------------------------------

    def send_order(self, req: OrderRequest, client_oid: str) -> GatewayCommandResult:
        request = copy.deepcopy(req)
        request.symbol = str(request.symbol or "").upper()
        request.side = str(request.side or "").upper()
        oid = str(client_oid)
        if oid in self._venue_state.orders:
            existing = self._venue_state.orders[oid]
            return GatewayCommandResult(
                CommandOutcome.ACKNOWLEDGED,
                exchange_oid=existing.exchange_oid,
            )
        now = self._clock.wall_time()
        self._venue_state.accept_sequence += 1
        self._venue_state.exchange_sequence += 1
        exchange_oid = f"SIM-{self._venue_state.exchange_sequence}"
        now_ms = int(round(now * 1000.0))
        order = PaperOrder(
            client_oid=oid,
            exchange_oid=exchange_oid,
            request=request,
            accept_seq=self._venue_state.accept_sequence,
            created_ms=now_ms,
            created_monotonic=now,
            update_ms=now_ms,
            status="STAGED",
            committed=False,
        )
        self._venue_state.orders[oid] = order
        self._venue_state.exchange_to_client[exchange_oid] = oid
        self.order_records[oid] = SimulatedOrderRecord(
            client_oid=oid,
            exchange_oid=exchange_oid,
            symbol=request.symbol,
            side=request.side,
            order_type=request.order_type,
            time_in_force=request.time_in_force,
            post_only=bool(
                request.post_only or request.time_in_force in {TIF_GTX, TIF_RPI}
            ),
            reduce_only=bool(request.reduce_only),
            price=float(request.price),
            qty=float(request.volume),
            submit_time=now,
        )
        return GatewayCommandResult(
            CommandOutcome.ACKNOWLEDGED,
            exchange_oid=exchange_oid,
        )

    def commit_order_submission(self, client_oid: str) -> bool:
        oid = str(client_oid or "")
        if oid not in self._venue_state.orders:
            return False
        arrive_t = self._next_outbound_time(self.latency_model.sample_order_s())
        self._schedule_event(
            arrive_t,
            PRIO_VENUE_COMMIT_ORDER,
            lambda oid=oid: self.on_venue_commit_order(oid),
        )
        return True

    def on_venue_commit_order(self, client_oid: str) -> None:
        order = self._venue_state.orders.get(client_oid)
        if order is None or order.committed:
            return
        now = self._clock.wall_time()
        now_ms = int(round(now * 1000.0))
        record = self.order_records.get(client_oid)

        if client_oid in self._canceled_before_commit:
            self._canceled_before_commit.discard(client_oid)
            order.status = "CANCELED"
            order.terminal_reason = "canceled_before_commit"
            order.update_ms = now_ms
            self._ledger.emit_order_event(order, status="CANCELED", transaction_time=now)
            return

        request = order.request
        order.created_ms = now_ms
        order.created_monotonic = now
        order.update_ms = now_ms
        if record is not None:
            record.venue_accept_time = now

        touch = self._touch.get(request.symbol)
        if touch is not None:
            best_bid, best_bid_size, best_ask, best_ask_size = touch
        else:
            book = self._venue_state.books.get(request.symbol)
            if book is not None:
                best_bid, best_bid_size = book.get_best_bid()
                best_ask, best_ask_size = book.get_best_ask()
            else:
                best_bid = best_bid_size = best_ask = best_ask_size = 0.0

        is_post_only = bool(
            request.post_only or request.time_in_force in {TIF_GTX, TIF_RPI}
        )
        crosses = self._matching.would_cross(request, best_bid, best_ask)
        if is_post_only and crosses:
            order.status = "NEW"
            order.committed = True
            order.terminal_reason = "POST_ONLY_WOULD_CROSS"
            self._ledger.expire_order(order, "POST_ONLY_WOULD_CROSS")
            return

        order.status = "NEW"
        order.committed = True
        if (
            request.order_type == "MARKET"
            or request.time_in_force in {TIF_IOC, TIF_FOK}
            or (crosses and not is_post_only)
        ):
            self._matching.match_immediate(order)
            if order.active:
                self._ledger.emit_order_event(order, status=order.status, transaction_time=now)
            return

        self._matching.insert_into_local_queue(order)
        # Align queue_ahead with the freshest bookTicker touch size if available.
        if touch is not None:
            target_best = best_bid if request.side == "BUY" else best_ask
            target_size = best_bid_size if request.side == "BUY" else best_ask_size
            if target_best > 0.0 and abs(float(request.price) - target_best) <= EPS:
                local_ahead = sum(
                    candidate.remaining
                    for candidate in self._venue_state.orders.values()
                    if candidate.client_oid != order.client_oid
                    and candidate.active
                    and candidate.committed
                    and candidate.queue_inserted
                    and self._matching.same_local_level(candidate, order)
                    and self._matching.local_queue_priority(candidate)
                    < self._matching.local_queue_priority(order)
                )
                order.queue_ahead = max(0.0, float(target_size)) + local_ahead
        if record is not None:
            record.initial_queue_ahead = float(order.queue_ahead)
        self._ledger.emit_order_event(order, status="NEW", transaction_time=now)

    def cancel_order(self, req: CancelRequest) -> _ReplayResponse:
        symbol = str(req.symbol or "").upper()
        order = self._find_order(req.order_id)
        if order is None or (symbol and order.request.symbol != symbol):
            return _ReplayResponse(
                404,
                {"code": "-2011", "msg": "Unknown order"},
            )
        record = self.order_records.get(order.client_oid)
        if record is not None and record.cancel_request_time is None:
            record.cancel_request_time = self._clock.wall_time()
        arrive_t = self._next_outbound_time(self.latency_model.sample_cancel_s())
        oid = order.client_oid
        self._schedule_event(
            arrive_t,
            PRIO_VENUE_CANCEL_ORDER,
            lambda oid=oid: self.on_venue_cancel_order(oid),
        )
        # Omit "status" so OMS keeps the order CANCELLING and fillable until
        # the cancel message actually reaches the venue.
        return _ReplayResponse(
            200,
            {"clientOrderId": oid, "orderId": order.exchange_oid},
        )

    def on_venue_cancel_order(self, client_oid: str) -> None:
        order = self._venue_state.orders.get(client_oid)
        if order is None:
            return
        if order.status == "STAGED":
            self._canceled_before_commit.add(client_oid)
            return
        if order.active:
            order.terminal_reason = "client_cancel"
            self._ledger.cancel_order(order, "client_cancel")

    def cancel_all_orders(self, symbol: str) -> _ReplayResponse:
        target = str(symbol or "").upper()
        canceled = []
        now = self._clock.wall_time()
        now_ms = int(round(now * 1000.0))
        for order in list(self._venue_state.orders.values()):
            if target and order.request.symbol != target:
                continue
            if order.status == "STAGED":
                self._canceled_before_commit.add(order.client_oid)
                order.status = "CANCELED"
                order.terminal_reason = "cancel_all"
                order.update_ms = now_ms
                self._ledger.emit_order_event(order, status="CANCELED", transaction_time=now)
                canceled.append(order.client_oid)
            elif order.active:
                order.terminal_reason = "cancel_all"
                self._ledger.cancel_order(order, "cancel_all")
                canceled.append(order.client_oid)
        return _ReplayResponse(200, {"symbol": target, "canceled": canceled})

    def _find_order(self, identifier: str) -> PaperOrder | None:
        key = str(identifier or "")
        order = self._venue_state.orders.get(key)
        if order is not None:
            return order
        client_oid = self._venue_state.exchange_to_client.get(key)
        if client_oid is not None:
            return self._venue_state.orders.get(client_oid)
        return None

    def get_account_info(self) -> dict[str, Any]:
        metrics = self._account_metrics()
        assets = []
        for asset in sorted(self._venue_state.balances):
            wallet = float(self._venue_state.balances.get(asset, 0.0) or 0.0)
            asset_available = float(metrics["available_by_asset"].get(asset, wallet))
            assets.append(
                {
                    "asset": asset,
                    "walletBalance": f"{wallet:.12g}",
                    "availableBalance": f"{max(0.0, asset_available):.12g}",
                    "crossWalletBalance": f"{wallet:.12g}",
                    "unrealizedProfit": f"{metrics['unrealized_by_asset'].get(asset, 0.0):.12g}",
                    "marginBalance": f"{metrics['margin_by_asset'].get(asset, wallet):.12g}",
                    "_simulated": True,
                }
            )
        return {
            "totalWalletBalance": f"{metrics['wallet_balance']:.12g}",
            "totalUnrealizedProfit": f"{metrics['unrealized_pnl']:.12g}",
            "totalMarginBalance": f"{metrics['margin_balance']:.12g}",
            "totalInitialMargin": f"{metrics['initial_margin']:.12g}",
            "totalMaintMargin": f"{metrics['maintenance_margin']:.12g}",
            "availableBalance": f"{metrics['available_balance']:.12g}",
            "assets": assets,
            "canTrade": self.state == GatewayState.READY,
            "updateTime": self._clock.now_ms(),
            "_simulated": True,
            "_environment": self.environment,
        }

    def get_all_positions(self) -> list[dict[str, Any]]:
        now_ms = self._clock.now_ms()
        result = []
        for symbol in self.symbols:
            position = self._venue_state.positions.get(symbol, PaperPosition())
            mark = self._mark_price(symbol)
            unrealized = (
                (mark - position.entry_price) * position.quantity
                if mark > 0.0 and abs(position.quantity) > 1e-12
                else 0.0
            )
            result.append(
                {
                    "symbol": symbol,
                    "positionAmt": f"{position.quantity:.12g}",
                    "entryPrice": f"{position.entry_price:.12g}",
                    "markPrice": f"{mark:.12g}",
                    "unRealizedProfit": f"{unrealized:.12g}",
                    "liquidationPrice": "0",
                    "leverage": str(int(round(self.leverage))),
                    "marginType": self.target_margin_type.lower(),
                    "positionSide": "BOTH",
                    "updateTime": now_ms,
                    "_simulated": True,
                }
            )
        return result

    def get_open_orders(self) -> list[dict[str, Any]]:
        return [
            self._order_payload(order)
            for order in sorted(
                self._venue_state.orders.values(),
                key=lambda item: item.accept_seq,
            )
            if order.active
        ]

    def get_order(self, symbol: str, order_id: str) -> dict[str, Any]:
        order = self._find_order(order_id)
        if order is None or (symbol and order.request.symbol != str(symbol).upper()):
            return {
                "_query_status": "NOT_FOUND",
                "code": "-2013",
                "msg": "Replay order does not exist",
            }
        return self._order_payload(order)

    def get_all_orders(self, symbol: str, **_kwargs) -> list[dict[str, Any]]:
        target = str(symbol or "").upper()
        return [
            self._order_payload(order)
            for order in sorted(
                self._venue_state.orders.values(),
                key=lambda item: item.accept_seq,
            )
            if not target or order.request.symbol == target
        ]

    def get_user_trades(self, symbol: str, **_kwargs) -> list[dict[str, Any]]:
        target = str(symbol or "").upper()
        return [
            dict(item)
            for item in self._venue_state.trades
            if not target or item["symbol"] == target
        ]

    @staticmethod
    def get_income_history(**_kwargs) -> list[dict[str, Any]]:
        return []

    def get_commission_rate(self, symbol: str) -> dict[str, Any]:
        key = str(symbol or "").upper()
        return {
            "symbol": key,
            "makerCommissionRate": f"{self._policy.maker_fee:.12g}",
            "takerCommissionRate": f"{self._policy.taker_fee:.12g}",
            "rpiCommissionRate": f"{self._matching.rpi_fee_rate(key):.12g}",
            "_simulated": True,
        }

    def _order_payload(self, order: PaperOrder) -> dict[str, Any]:
        return {
            "symbol": order.request.symbol,
            "orderId": order.exchange_oid,
            "clientOrderId": order.client_oid,
            "price": f"{float(order.request.price):.12g}",
            "avgPrice": f"{order.avg_price:.12g}",
            "origQty": f"{float(order.request.volume):.12g}",
            "executedQty": f"{order.cum_filled_qty:.12g}",
            "cumQuote": f"{order.cumulative_cost:.12g}",
            "status": order.status,
            "timeInForce": order.request.time_in_force,
            "type": order.request.order_type,
            "reduceOnly": bool(order.request.reduce_only),
            "side": order.request.side,
            "positionSide": "BOTH",
            "time": order.created_ms,
            "updateTime": order.update_ms,
            "_simulated": True,
        }

    def _account_metrics(self) -> dict[str, Any]:
        unrealized_by_asset: dict[str, float] = {}
        initial_by_asset: dict[str, float] = {}
        maintenance_by_asset: dict[str, float] = {}
        for symbol in set(self.symbols) | set(self._venue_state.positions):
            asset = self._quote_asset(symbol)
            position = self._venue_state.positions.get(symbol, PaperPosition())
            mark = self._mark_price(symbol) or position.entry_price
            unrealized_by_asset[asset] = unrealized_by_asset.get(asset, 0.0) + (
                (mark - position.entry_price) * position.quantity
                if mark > 0.0 and abs(position.quantity) > 1e-12
                else 0.0
            )
            pos_notional = abs(position.quantity) * max(0.0, mark)
            initial_by_asset[asset] = initial_by_asset.get(asset, 0.0) + (
                pos_notional / self.leverage
            )
            maintenance_by_asset[asset] = maintenance_by_asset.get(asset, 0.0) + (
                pos_notional * self.maintenance_margin_rate
            )
        for order in self._venue_state.orders.values():
            if not order.active or order.request.reduce_only:
                continue
            asset = self._quote_asset(order.request.symbol)
            ref = self._mark_price(order.request.symbol) or float(order.request.price)
            initial_by_asset[asset] = initial_by_asset.get(asset, 0.0) + (
                order.remaining * max(0.0, ref) / self.leverage
            )
        wallet_balance = sum(float(v) for v in self._venue_state.balances.values())
        unrealized_pnl = sum(unrealized_by_asset.values())
        initial_margin = sum(initial_by_asset.values())
        maintenance_margin = sum(maintenance_by_asset.values())
        margin_balance = wallet_balance + unrealized_pnl
        available_balance = max(0.0, margin_balance - initial_margin)
        available_by_asset = {}
        margin_by_asset = {}
        for asset in (
            set(self._venue_state.balances)
            | set(unrealized_by_asset)
            | set(initial_by_asset)
        ):
            asset_margin = float(
                self._venue_state.balances.get(asset, 0.0)
            ) + float(unrealized_by_asset.get(asset, 0.0))
            margin_by_asset[asset] = asset_margin
            available_by_asset[asset] = max(
                0.0,
                asset_margin - float(initial_by_asset.get(asset, 0.0)),
            )
        return {
            "wallet_balance": wallet_balance,
            "unrealized_pnl": unrealized_pnl,
            "margin_balance": margin_balance,
            "initial_margin": initial_margin,
            "maintenance_margin": maintenance_margin,
            "available_balance": available_balance,
            "unrealized_by_asset": unrealized_by_asset,
            "available_by_asset": available_by_asset,
            "margin_by_asset": margin_by_asset,
        }


__all__ = [
    "LatencyModel",
    "PRIO_ENGINE_DEPTH",
    "PRIO_ENGINE_EXCHANGE_ACCOUNT_UPDATE",
    "PRIO_ENGINE_EXCHANGE_ORDER_UPDATE",
    "PRIO_ENGINE_MARK",
    "PRIO_ENGINE_TICKER",
    "PRIO_ENGINE_TRADE",
    "PRIO_VENUE_CANCEL_ORDER",
    "PRIO_VENUE_COMMIT_ORDER",
    "PRIO_VENUE_DEPTH",
    "PRIO_VENUE_MARK",
    "PRIO_VENUE_TICKER",
    "PRIO_VENUE_TRADE",
    "ReplayVenueGateway",
    "SimulatedFillRecord",
    "SimulatedOrderRecord",
]
