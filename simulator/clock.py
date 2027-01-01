"""Deterministic simulated clock, event bus, market cache, and ref data."""

from __future__ import annotations

import math
from collections import defaultdict, deque
from collections.abc import Callable, Mapping
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal
from typing import Any

from data.ref_data import ContractInfo
from event.type import AggTradeData, Event, MarkPriceData, OrderBook


class SimulatedClock:
    """Strictly monotonic recorded-time clock satisfying ClockPort."""

    def __init__(self, initial_time: float) -> None:
        initial = float(initial_time)
        if not math.isfinite(initial) or initial <= 0.0:
            raise ValueError("initial_time must be finite and positive")
        self._now = initial

    def set_time(self, timestamp: float) -> float:
        value = float(timestamp)
        if not math.isfinite(value) or value <= 0.0:
            raise ValueError(f"invalid simulated timestamp: {timestamp!r}")
        if value < self._now - 1e-12:
            raise ValueError(
                f"simulated clock cannot move backwards: {value} < {self._now}"
            )
        if value > self._now:
            self._now = value
        return self._now

    def advance(self, seconds: float) -> float:
        delta = float(seconds)
        if not math.isfinite(delta) or delta < 0.0:
            raise ValueError(f"invalid simulated delta: {seconds!r}")
        self._now += delta
        return self._now

    def monotonic(self) -> float:
        return self._now

    def monotonic_ns(self) -> int:
        return int(round(self._now * 1_000_000_000.0))

    def wall_time(self) -> float:
        return self._now

    def now_ms(self) -> int:
        return self.now_ns() // 1_000_000

    def now_ns(self) -> int:
        return int(round(self._now * 1_000_000_000.0))

    def now_seconds(self) -> float:
        return self._now

    @staticmethod
    def health_snapshot() -> dict[str, Any]:
        return {
            "ready": True,
            "state": "synchronized",
            "reason": "",
            "offset_ms": 0.0,
            "rtt_ms": 0.0,
            "uncertainty_ms": 0.0,
        }

    def sleep(self, seconds: float) -> None:
        del seconds


class DeterministicEventEngine:
    """Single-threaded FIFO event bus dispatching market -> execution -> cold."""

    HOT_LANES = ("market", "execution")
    ALL_LANES = HOT_LANES + ("cold",)

    def __init__(self) -> None:
        self._handlers: dict[str, dict[str, list[Callable[[Event], Any]]]] = {
            lane: defaultdict(list) for lane in self.ALL_LANES
        }
        self._queue: deque[Event] = deque()
        self._draining = False
        self._active = True

    def register(self, event_type: str, handler: Callable[[Event], Any]) -> None:
        self.register_cold(event_type, handler)

    def register_hot(self, event_type: str, handler: Callable[[Event], Any]) -> None:
        self.register_market(event_type, handler)

    def register_market(
        self,
        event_type: str,
        handler: Callable[[Event], Any],
    ) -> None:
        self._register("market", event_type, handler)

    def register_execution(
        self,
        event_type: str,
        handler: Callable[[Event], Any],
    ) -> None:
        self._register("execution", event_type, handler)

    def register_cold(
        self,
        event_type: str,
        handler: Callable[[Event], Any],
    ) -> None:
        self._register("cold", event_type, handler)

    def _register(
        self,
        lane: str,
        event_type: str,
        handler: Callable[[Event], Any],
    ) -> None:
        handlers = self._handlers[lane][event_type]
        if handler not in handlers:
            handlers.append(handler)

    def put(self, event: Event) -> bool:
        self._queue.append(event)
        if not self._draining:
            self.drain()
        return True

    def put_cold(self, event: Event, *, coalesce_key=None) -> bool:
        del coalesce_key
        return self.put(event)

    def drain(self) -> int:
        if self._draining:
            return 0
        self._draining = True
        processed = 0
        try:
            while self._queue:
                event = self._queue.popleft()
                processed += 1
                for lane in self.ALL_LANES:
                    for handler in tuple(self._handlers[lane].get(event.type, ())):
                        handler(event)
        finally:
            self._draining = False
        return processed

    def process_existing_events(self) -> int:
        return self.drain()

    def wait_until_idle(self, timeout_sec: float = 0.0) -> bool:
        del timeout_sec
        self.drain()
        return True

    def start(self) -> bool:
        self._active = True
        return True

    def stop(self, timeout_sec: float | None = None) -> bool:
        del timeout_sec
        self.drain()
        self._active = False
        return True


class ReplayMarketCache:
    """Isolated MarketCachePort implementation backed by SimulatedClock."""

    def __init__(self, clock: SimulatedClock) -> None:
        self._clock = clock
        self.books: dict[str, OrderBook] = {}
        self.mark_prices: dict[str, MarkPriceData] = {}
        self.last_trades: dict[str, AggTradeData] = {}
        self.book_update_times: dict[str, float] = {}
        self.mark_update_times: dict[str, float] = {}
        self.trade_update_times: dict[str, float] = {}
        self.book_update_wall_times: dict[str, float] = {}
        self.mark_update_wall_times: dict[str, float] = {}
        self.trade_update_wall_times: dict[str, float] = {}

    def update_book(self, ob: OrderBook) -> None:
        symbol = str(ob.symbol or "").upper()
        self.books[symbol] = ob
        self.book_update_times[symbol] = self._received_monotonic(ob)
        self.book_update_wall_times[symbol] = self._received_wall(ob)

    def update_mark_price(self, mp: MarkPriceData) -> bool:
        symbol = str(getattr(mp, "symbol", "") or "").upper().strip()
        mark_price = self._finite_or_zero(getattr(mp, "mark_price", 0.0))
        index_price = self._finite_or_zero(
            getattr(mp, "index_price", mark_price)
        )
        if not symbol or mark_price <= 0.0 or index_price <= 0.0:
            return False
        self.mark_prices[symbol] = mp
        self.mark_update_times[symbol] = self._received_monotonic(mp)
        self.mark_update_wall_times[symbol] = self._received_wall(mp)
        return True

    def update_trade(self, tr: AggTradeData) -> bool:
        symbol = str(getattr(tr, "symbol", "") or "").upper().strip()
        price = self._finite_or_zero(getattr(tr, "price", 0.0))
        quantity = self._finite_or_zero(getattr(tr, "quantity", 0.0))
        if not symbol or int(getattr(tr, "trade_id", -1)) < 0:
            return False
        if price <= 0.0 or quantity <= 0.0:
            return False
        self.last_trades[symbol] = tr
        self.trade_update_times[symbol] = self._received_monotonic(tr)
        self.trade_update_wall_times[symbol] = self._received_wall(tr)
        return True

    def get_mark_price(self, symbol: str) -> float:
        key = str(symbol or "").upper()
        data = self.mark_prices.get(key)
        if data is not None:
            mark_price = self._finite_or_zero(data.mark_price)
            if mark_price > 0.0:
                return mark_price
        book = self.books.get(key)
        if book is not None:
            bid, _ = book.get_best_bid()
            ask, _ = book.get_best_ask()
            if bid > 0.0 and ask > 0.0:
                return (bid + ask) / 2.0
        return 0.0

    def get_best_quote(self, symbol: str) -> tuple[float, float]:
        book = self.books.get(str(symbol or "").upper())
        if book is None:
            return 0.0, 0.0
        return float(book.get_best_bid()[0]), float(book.get_best_ask()[0])

    def get_last_trade_price(self, symbol: str) -> float:
        trade = self.last_trades.get(str(symbol or "").upper())
        return self._finite_or_zero(trade.price) if trade is not None else 0.0

    def get_risk_snapshot(
        self,
        symbol: str,
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        key = str(symbol or "").upper()
        current = self._clock.monotonic() if now is None else float(now)
        if not math.isfinite(current):
            current = self._clock.monotonic()
        mark = self.mark_prices.get(key)
        book = self.books.get(key)
        trade = self.last_trades.get(key)
        mark_time = self.mark_update_times.get(key, 0.0)
        book_time = self.book_update_times.get(key, 0.0)
        trade_time = self.trade_update_times.get(key, 0.0)
        bid = self._finite_or_zero(book.get_best_bid()[0]) if book else 0.0
        ask = self._finite_or_zero(book.get_best_ask()[0]) if book else 0.0
        return {
            "symbol": key,
            "mark_price": self._finite_or_zero(getattr(mark, "mark_price", 0.0)),
            "funding_rate": (
                getattr(mark, "funding_rate", None) if mark is not None else None
            ),
            "next_funding_epoch": self._finite_or_zero(
                getattr(mark, "next_funding_timestamp", 0.0)
            ),
            "mark_exchange_timestamp": self._finite_or_zero(
                getattr(mark, "exchange_timestamp", 0.0)
            ),
            "mark_received_monotonic": self._finite_or_zero(
                getattr(mark, "received_monotonic", 0.0)
            ),
            "mark_corrected_received_timestamp": self._finite_or_zero(
                getattr(mark, "corrected_received_timestamp", 0.0)
            ),
            "bid_price": bid,
            "ask_price": ask,
            "last_trade_price": self._finite_or_zero(getattr(trade, "price", 0.0)),
            "mark_age_ms": max(0.0, (current - mark_time) * 1000.0) if mark_time else None,
            "book_age_ms": max(0.0, (current - book_time) * 1000.0) if book_time else None,
            "trade_age_ms": max(0.0, (current - trade_time) * 1000.0) if trade_time else None,
            "mark_update_time": mark_time,
            "book_update_time": book_time,
            "trade_update_time": trade_time,
            "mark_update_wall_time": self.mark_update_wall_times.get(key, 0.0),
            "book_update_wall_time": self.book_update_wall_times.get(key, 0.0),
            "trade_update_wall_time": self.trade_update_wall_times.get(key, 0.0),
            "update_clock": "monotonic",
        }

    def _received_monotonic(self, data: Any) -> float:
        value = self._finite_or_zero(
            getattr(data, "received_monotonic", 0.0)
            or getattr(data, "dispatch_monotonic", 0.0)
        )
        return value if value > 0.0 else self._clock.monotonic()

    def _received_wall(self, data: Any) -> float:
        value = self._finite_or_zero(
            getattr(data, "received_timestamp", 0.0)
            or getattr(data, "dispatch_timestamp", 0.0)
        )
        return value if value > 0.0 else self._clock.wall_time()

    @staticmethod
    def _finite_or_zero(value: Any) -> float:
        try:
            parsed = float(value or 0.0)
        except (TypeError, ValueError):
            return 0.0
        return parsed if math.isfinite(parsed) else 0.0


class ReplayReferenceData:
    """Offline ReferenceDataPort using Decimal tick/lot rounding."""

    def __init__(self, contracts: Mapping[str, ContractInfo] | None = None) -> None:
        self.contracts: dict[str, ContractInfo] = {
            str(symbol).upper(): info
            for symbol, info in (contracts or {}).items()
        }

    def init(self, testnet: bool = False) -> None:
        del testnet

    def register(self, info: ContractInfo) -> None:
        self.contracts[info.symbol.upper()] = info

    def get_info(self, symbol: str) -> ContractInfo | None:
        return self.contracts.get(str(symbol or "").upper())

    def supports_rpi(self, symbol: str) -> bool:
        info = self.get_info(symbol)
        return bool(info and info.supports_rpi)

    def round_price(
        self,
        symbol: str,
        price: float,
        direction: str = "nearest",
    ) -> float:
        info = self.get_info(symbol)
        if info is None or info.tick_size <= 0.0:
            return float(price)
        rounding_modes = {
            "nearest": ROUND_HALF_UP,
            "down": ROUND_FLOOR,
            "up": ROUND_CEILING,
        }
        try:
            rounding = rounding_modes[str(direction or "nearest").lower()]
        except KeyError as exc:
            raise ValueError(
                f"Unsupported price rounding direction: {direction}"
            ) from exc
        price_dec = Decimal(str(price))
        tick_dec = Decimal(str(info.tick_size))
        ticks = (price_dec / tick_dec).to_integral_value(rounding=rounding)
        return float(ticks * tick_dec)

    def round_qty(self, symbol: str, quantity: float) -> float:
        info = self.get_info(symbol)
        if info is None or info.step_size <= 0.0:
            return float(quantity)
        qty_dec = Decimal(str(quantity))
        step_dec = Decimal(str(info.step_size))
        steps = (qty_dec / step_dec).to_integral_value(rounding=ROUND_FLOOR)
        return float(steps * step_dec)


__all__ = [
    "DeterministicEventEngine",
    "ReplayMarketCache",
    "ReplayReferenceData",
    "SimulatedClock",
]
