"""Deterministic production-engine replay simulator."""

from __future__ import annotations

import copy
import glob
import hashlib
import heapq
import itertools
import json
import math
import statistics
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from data.ref_data import ContractInfo
from event.type import (
    EVENT_ACCOUNT_UPDATE,
    EVENT_AGG_TRADE,
    EVENT_EXCHANGE_ACCOUNT_UPDATE,
    EVENT_EXCHANGE_ORDER_UPDATE,
    EVENT_MARK_PRICE,
    EVENT_ORDER_UPDATE,
    EVENT_ORDERBOOK,
    EVENT_POSITION_UPDATE,
    EVENT_TRADE_UPDATE,
    AggTradeData,
    Event,
    LifecycleState,
    MarkPriceData,
    OrderBook,
)
from gateway.binance.paper_matching import PaperMatchingPolicy
from oms.engine import OMS
from risk.manager import RiskManager
from strategy.registry import create_primary_strategy

from .clock import (
    DeterministicEventEngine,
    ReplayMarketCache,
    ReplayReferenceData,
    SimulatedClock,
)
from .venue import (
    PRIO_ENGINE_DEPTH,
    PRIO_ENGINE_MARK,
    PRIO_ENGINE_TICKER,
    PRIO_ENGINE_TRADE,
    PRIO_VENUE_DEPTH,
    PRIO_VENUE_MARK,
    PRIO_VENUE_TICKER,
    PRIO_VENUE_TRADE,
    LatencyModel,
    ReplayVenueGateway,
)

LEVELS = 5
DEFAULT_MARKOUT_HORIZONS_MS = (100, 500, 1000, 5000, 10000, 30000)


@dataclass(frozen=True, slots=True)
class ReplayConfig:
    symbols: tuple[str, ...]
    event_clock: str = "exchange"
    react_on: str = "depth"
    order_latency_ms: float = 5.0
    cancel_latency_ms: float = 5.0
    return_latency_ms: float = 5.0
    latency_samples_path: str = ""
    latency_probe: str = "binance_ws_api_rtt"
    extra_latency_ms: float = 0.0
    cancel_ahead_model: str = "proportional"
    cancel_ahead_fraction: float = 0.0
    cross_fills: bool = True
    enable_risk_manager: bool = True
    markout_horizons_ms: tuple[int, ...] = DEFAULT_MARKOUT_HORIZONS_MS
    seed: int = 7
    start_ts: float | None = None
    end_ts: float | None = None
    initial_balance_usdt: float | None = None
    synthetic_mark_interval_sec: float = 1.0

    def __post_init__(self) -> None:
        if self.event_clock not in {"exchange", "received"}:
            raise ValueError("event_clock must be 'exchange' or 'received'")
        if self.react_on not in {"depth", "ticker"}:
            raise ValueError("react_on must be 'depth' or 'ticker'")
        if self.cancel_ahead_model not in {"fraction", "proportional"}:
            raise ValueError("cancel_ahead_model must be 'fraction' or 'proportional'")
        if not self.symbols:
            raise ValueError("symbols must not be empty")


@dataclass(slots=True)
class RecordedSymbolData:
    symbol: str
    depth: pd.DataFrame
    trades: pd.DataFrame
    ticker: pd.DataFrame = field(default_factory=pd.DataFrame)
    mark: pd.DataFrame = field(default_factory=pd.DataFrame)


@dataclass(slots=True)
class ReplayResult:
    hours: float
    symbols: tuple[str, ...]
    fills: list[dict[str, Any]]
    orders: list[dict[str, Any]]
    summary: dict[str, Any]
    digest: str
    latency_samples: dict[str, list[float]] = field(default_factory=dict)
    latency_samples_by_symbol: dict[str, dict[str, list[float]]] = field(
        default_factory=dict
    )

    def to_scorecard(
        self,
        config: Any = None,
        *,
        label: str = "replay",
        latency_csv_path: str = "",
        recording_dir: str = "",
    ) -> Any:
        from scorecard import build_scorecard, from_replay_result

        dataset = from_replay_result(
            self,
            label=label,
            latency_csv_path=latency_csv_path,
            recording_dir=recording_dir,
        )
        return build_scorecard(dataset, config=config)


def _read_v2_hdf(
    directory: str | Path,
    symbol: str,
    kind: str,
    start_ts: float | None,
    end_ts: float | None,
) -> pd.DataFrame:
    pattern = str(Path(directory) / f"{symbol.upper()}_{kind}_*_v2.h5")
    files = sorted(glob.glob(pattern))
    if not files:
        return pd.DataFrame()
    parts = []
    for path in files:
        for chunk in pd.read_hdf(path, kind, chunksize=1_000_000):
            if "received_ts" in chunk.columns:
                keep = chunk["received_ts"] > 0
                if start_ts is not None:
                    keep &= chunk["received_ts"] >= start_ts
                if end_ts is not None:
                    keep &= chunk["received_ts"] < end_ts
                chunk = chunk[keep]
            if not chunk.empty:
                parts.append(chunk)
    if not parts:
        return pd.DataFrame()
    sort_col = "received_ts" if "received_ts" in parts[0].columns else parts[0].columns[0]
    return pd.concat(parts).sort_values(sort_col, kind="mergesort").reset_index(drop=True)


def load_recorded_symbol_data(
    directory: str | Path,
    symbol: str,
    *,
    start_ts: float | None = None,
    end_ts: float | None = None,
) -> RecordedSymbolData:
    key = symbol.upper()
    depth = _read_v2_hdf(directory, key, "depth", start_ts, end_ts)
    trades = _read_v2_hdf(directory, key, "trade", start_ts, end_ts)
    ticker = _read_v2_hdf(directory, key, "ticker", start_ts, end_ts)
    mark = _read_v2_hdf(directory, key, "mark", start_ts, end_ts)
    if not ticker.empty and "received_ts" in ticker.columns:
        first = float(ticker["received_ts"].iloc[0])
        if not depth.empty and "received_ts" in depth.columns:
            depth = depth[depth["received_ts"] >= first].reset_index(drop=True)
        if not trades.empty and "received_ts" in trades.columns:
            trades = trades[trades["received_ts"] >= first].reset_index(drop=True)
    return RecordedSymbolData(
        symbol=key,
        depth=depth,
        trades=trades,
        ticker=ticker,
        mark=mark,
    )


def infer_contract_info(
    symbol: str,
    data: RecordedSymbolData,
    *,
    tick_override: float | None = None,
    step_size: float = 0.001,
    min_qty: float = 0.001,
    min_notional: float = 5.0,
    permissions: frozenset[str] = frozenset(),
) -> ContractInfo:
    key = symbol.upper()
    if tick_override is not None and tick_override > 0.0:
        tick = float(tick_override)
    else:
        candidates = []
        if not data.depth.empty:
            for col in ("bid1_p", "ask1_p"):
                if col in data.depth.columns:
                    candidates.append(data.depth[col].to_numpy(dtype=float))
        if not data.ticker.empty:
            for col in ("bid_p", "ask_p"):
                if col in data.ticker.columns:
                    candidates.append(data.ticker[col].to_numpy(dtype=float))
        if not candidates:
            raise ValueError(f"{key}: cannot infer tick_size without book data")
        prices = np.unique(np.concatenate(candidates))
        prices = prices[np.isfinite(prices) & (prices > 0.0)]
        diffs = np.diff(prices)
        diffs = diffs[diffs > 1e-12]
        if diffs.size == 0:
            raise ValueError(f"{key}: cannot infer tick_size from constant prices")
        tick = float(np.round(diffs.min(), 10))
    price_precision = max(0, int(round(-math.log10(tick)))) if tick < 1.0 else 0
    qty_precision = max(0, int(round(-math.log10(step_size)))) if step_size < 1.0 else 0
    return ContractInfo(
        symbol=key,
        tick_size=tick,
        step_size=step_size,
        min_qty=min_qty,
        min_notional=min_notional,
        price_precision=price_precision,
        qty_precision=qty_precision,
        status="TRADING",
        permissions=permissions,
    )


def sanitize_replay_config(
    config: Mapping[str, Any],
    replay_config: ReplayConfig,
) -> dict[str, Any]:
    """Produce an isolated paper replay config with zero external side effects."""
    sim = copy.deepcopy(dict(config))
    sim["symbols"] = [str(s).upper() for s in replay_config.symbols]

    execution = sim.setdefault("execution", {})
    execution["mode"] = "paper"

    sim["record_data"] = False
    sim.setdefault("paper_trade_database", {})["enabled"] = False

    oms_cfg = sim.setdefault("oms", {})
    oms_cfg["journal_enabled"] = False
    oms_cfg["journal_require_existing"] = False
    oms_cfg["single_writer_fence"] = {"enabled": False}
    oms_cfg["venue_dead_man_switch"] = {"enabled": False}

    paper_cfg = sim.setdefault("paper_trade", {})
    paper_cfg["cancel_ahead_model"] = replay_config.cancel_ahead_model
    paper_cfg["cancel_ahead_fraction"] = float(replay_config.cancel_ahead_fraction)
    paper_cfg["order_latency_ms"] = 0.0
    paper_cfg["cancel_latency_ms"] = 0.0

    risk_cfg = sim.setdefault("risk", {})
    risk_cfg["independent_supervisor"] = {"enabled": False}
    risk_cfg["funding_guard"] = {"enabled": False}
    risk_cfg["cash_flow_truth"] = {"enabled": False}
    risk_cfg["margin_health"] = {"enabled": False}
    risk_cfg["risk_control_heartbeat"] = {"enabled": False}

    system_cfg = sim.setdefault("system", {})
    system_cfg["time_sync"] = {"require_healthy_for_trading": False}

    if replay_config.initial_balance_usdt is not None:
        account_cfg = sim.setdefault("account", {})
        account_cfg["initial_balance_usdt"] = float(replay_config.initial_balance_usdt)

    return sim


def _venue_times(frame: pd.DataFrame, event_clock: str) -> np.ndarray:
    if frame.empty:
        return np.empty(0, dtype=float)
    received = (
        frame["received_ts"].to_numpy(dtype=float)
        if "received_ts" in frame.columns
        else np.zeros(len(frame), dtype=float)
    )
    if event_clock == "received" or "exchange_ts" not in frame.columns:
        return received
    exchange = frame["exchange_ts"].to_numpy(dtype=float)
    return np.where((exchange > 0.0) & np.isfinite(exchange), exchange, received)


def _received_times(frame: pd.DataFrame) -> np.ndarray:
    if frame.empty:
        return np.empty(0, dtype=float)
    if "received_ts" in frame.columns:
        received = frame["received_ts"].to_numpy(dtype=float)
    else:
        received = np.zeros(len(frame), dtype=float)
    if "exchange_ts" in frame.columns:
        exchange = frame["exchange_ts"].to_numpy(dtype=float)
        return np.where((received > 0.0) & np.isfinite(received), received, exchange)
    return received


def _build_orderbook(
    symbol: str,
    levels: np.ndarray,
    *,
    exchange_ts: float,
    received_ts: float,
    event_ts: float,
) -> OrderBook | None:
    bids: dict[float, float] = {}
    asks: dict[float, float] = {}
    for level in range(LEVELS):
        bp, bv, ap, av = levels[4 * level : 4 * level + 4]
        if bp > 0.0 and bv > 0.0:
            bids[float(bp)] = float(bv)
        if ap > 0.0 and av > 0.0:
            asks[float(ap)] = float(av)
    if not bids or not asks:
        return None
    best_bid = max(bids)
    best_ask = min(asks)
    if best_bid >= best_ask:
        return None
    top_bids = tuple(sorted(bids.items(), key=lambda item: item[0], reverse=True))
    top_asks = tuple(sorted(asks.items(), key=lambda item: item[0]))
    return OrderBook(
        symbol=symbol,
        exchange="BINANCE",
        datetime=datetime.fromtimestamp(event_ts, tz=timezone.utc),
        bids=bids,
        asks=asks,
        top_bids=top_bids,
        top_asks=top_asks,
        best_bid_price=best_bid,
        best_bid_volume=bids[best_bid],
        best_ask_price=best_ask,
        best_ask_volume=asks[best_ask],
        depth_levels=max(len(bids), len(asks)),
        exchange_timestamp=exchange_ts,
        received_timestamp=received_ts,
        received_monotonic=received_ts,
        dispatch_timestamp=event_ts,
        dispatch_monotonic=event_ts,
        corrected_received_timestamp=received_ts,
        clock_offset_ms=0.0,
    )


def _merge_ticker_into_book(
    symbol: str,
    last_depth: OrderBook | None,
    bid: float,
    bid_v: float,
    ask: float,
    ask_v: float,
    *,
    exchange_ts: float,
    received_ts: float,
    event_ts: float,
) -> OrderBook | None:
    if not (0.0 < bid < ask and bid_v > 0.0 and ask_v > 0.0):
        return None
    if last_depth is not None:
        bids = {p: v for p, v in last_depth.bids.items() if p < bid - 1e-12}
        asks = {p: v for p, v in last_depth.asks.items() if p > ask + 1e-12}
    else:
        bids = {}
        asks = {}
    bids[float(bid)] = float(bid_v)
    asks[float(ask)] = float(ask_v)
    top_bids = tuple(sorted(bids.items(), key=lambda item: item[0], reverse=True)[:LEVELS])
    top_asks = tuple(sorted(asks.items(), key=lambda item: item[0])[:LEVELS])
    return OrderBook(
        symbol=symbol,
        exchange="BINANCE",
        datetime=datetime.fromtimestamp(event_ts, tz=timezone.utc),
        bids=bids,
        asks=asks,
        top_bids=top_bids,
        top_asks=top_asks,
        best_bid_price=float(bid),
        best_bid_volume=float(bid_v),
        best_ask_price=float(ask),
        best_ask_volume=float(ask_v),
        depth_levels=max(len(top_bids), len(top_asks)),
        exchange_timestamp=exchange_ts,
        received_timestamp=received_ts,
        received_monotonic=received_ts,
        dispatch_timestamp=event_ts,
        dispatch_monotonic=event_ts,
        corrected_received_timestamp=received_ts,
        clock_offset_ms=0.0,
    )


def _compute_digest(
    symbols: tuple[str, ...],
    orders: list[dict[str, Any]],
    fills: list[dict[str, Any]],
) -> str:
    payload = json.dumps(
        {
            "symbols": list(symbols),
            "orders": orders,
            "fills": fills,
        },
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=True,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


class ProductionReplayEngine:
    """Drive real GLFTStrategy + OMS + RiskManager on recorded data."""

    def __init__(
        self,
        base_config: Mapping[str, Any],
        replay_config: ReplayConfig,
        *,
        contracts: Mapping[str, ContractInfo] | None = None,
        latency_model: LatencyModel | None = None,
    ) -> None:
        self.base_config = dict(base_config)
        self.replay_config = replay_config
        self.contracts = {
            str(symbol).upper(): info for symbol, info in (contracts or {}).items()
        }
        self._explicit_latency_model = latency_model

    def _build_latency_model(self) -> LatencyModel:
        if self._explicit_latency_model is not None:
            return self._explicit_latency_model
        cfg = self.replay_config
        if cfg.latency_samples_path:
            return LatencyModel.from_csv(
                cfg.latency_samples_path,
                probe=cfg.latency_probe,
                extra_venue_ms=cfg.extra_latency_ms,
                seed=cfg.seed,
            )
        return LatencyModel(
            order_latency_ms=cfg.order_latency_ms,
            cancel_latency_ms=cfg.cancel_latency_ms,
            return_latency_ms=cfg.return_latency_ms,
            seed=cfg.seed,
        )

    def run(self, datasets: Mapping[str, RecordedSymbolData]) -> ReplayResult:
        cfg = self.replay_config
        symbols = tuple(str(s).upper() for s in cfg.symbols)
        sim_config = sanitize_replay_config(self.base_config, cfg)

        # Build event heap first to find the initial recorded timestamp.
        heap: list[tuple[float, int, int, Callable[[], None]]] = []
        seq = itertools.count(1)

        def schedule_event(
            at_time: float,
            priority: int,
            callback: Callable[[], None],
        ) -> None:
            heapq.heappush(heap, (float(at_time), int(priority), next(seq), callback))

        min_ts = math.inf
        max_ts = 0.0
        mid_series: dict[str, tuple[np.ndarray, np.ndarray]] = {}
        ref_contracts: dict[str, ContractInfo] = {}

        for symbol in symbols:
            data = datasets.get(symbol)
            if data is None:
                continue
            if symbol in self.contracts:
                ref_contracts[symbol] = self.contracts[symbol]
            else:
                ref_contracts[symbol] = infer_contract_info(symbol, data)

            depth_venue = _venue_times(data.depth, cfg.event_clock)
            depth_seen = _received_times(data.depth)
            trade_venue = _venue_times(data.trades, cfg.event_clock)
            trade_seen = _received_times(data.trades)
            ticker_venue = _venue_times(data.ticker, cfg.event_clock)
            ticker_seen = _received_times(data.ticker)
            mark_venue = _venue_times(data.mark, cfg.event_clock)
            mark_seen = _received_times(data.mark)

            for arr in (
                depth_venue,
                depth_seen,
                trade_venue,
                trade_seen,
                ticker_venue,
                ticker_seen,
                mark_venue,
                mark_seen,
            ):
                valid = arr[np.isfinite(arr) & (arr > 0.0)]
                if valid.size:
                    min_ts = min(min_ts, float(valid.min()))
                    max_ts = max(max_ts, float(valid.max()))

            if not data.ticker.empty and ticker_venue.size:
                order = np.argsort(ticker_venue, kind="mergesort")
                bid_arr = data.ticker["bid_p"].to_numpy(dtype=float)
                ask_arr = data.ticker["ask_p"].to_numpy(dtype=float)
                mid_series[symbol] = (
                    ticker_venue[order],
                    ((bid_arr + ask_arr) / 2.0)[order],
                )
            elif not data.depth.empty and depth_venue.size:
                order = np.argsort(depth_venue, kind="mergesort")
                bid_arr = data.depth["bid1_p"].to_numpy(dtype=float)
                ask_arr = data.depth["ask1_p"].to_numpy(dtype=float)
                mid_series[symbol] = (
                    depth_venue[order],
                    ((bid_arr + ask_arr) / 2.0)[order],
                )

        if not math.isfinite(min_ts) or min_ts <= 0.0:
            return ReplayResult(
                hours=0.0,
                symbols=symbols,
                fills=[],
                orders=[],
                summary={"symbols": {}, "total": {"fill_count": 0, "order_count": 0}},
                digest=_compute_digest(symbols, [], []),
            )

        clock = SimulatedClock(min_ts)
        event_engine = DeterministicEventEngine()
        market_cache = ReplayMarketCache(clock)
        ref_data = ReplayReferenceData(ref_contracts)

        paper_cfg = sim_config.get("paper_trade", {})
        account_cfg = sim_config.get("account", {})
        policy = PaperMatchingPolicy(
            rpi_fill_model=str(paper_cfg.get("rpi_fill_model", "public_trade_proxy")),
            cancel_ahead_fraction=float(cfg.cancel_ahead_fraction),
            market_order_max_slippage_bps=float(
                paper_cfg.get("market_order_max_slippage_bps", 100.0)
            ),
            maker_fee=float(paper_cfg.get("maker_fee", 0.0)),
            taker_fee=float(paper_cfg.get("taker_fee", 0.00025)),
            rpi_commission_rate=float(paper_cfg.get("rpi_commission_rate", 0.0)),
            rpi_commission_rates=dict(paper_cfg.get("rpi_commission_rates", {}) or {}),
            cancel_ahead_model=cfg.cancel_ahead_model,
        )
        gateway = ReplayVenueGateway(
            clock=clock,
            event_engine=event_engine,
            schedule_event=schedule_event,
            symbols=symbols,
            initial_balance_usdt=float(account_cfg.get("initial_balance_usdt", 10_000.0)),
            leverage=float(account_cfg.get("leverage", 10.0)),
            maintenance_margin_rate=float(
                paper_cfg.get("maintenance_margin_rate", 0.005)
            ),
            policy=policy,
            latency_model=self._build_latency_model(),
            cross_fills=cfg.cross_fills,
        )

        oid_counter = itertools.count(1)
        oms = OMS(
            event_engine,
            gateway,
            sim_config,
            clock=clock,
            market_cache=market_cache,
            reference_data=ref_data,
            start_order_monitor_thread=False,
            client_oid_factory=lambda: f"SIM-ORD-{next(oid_counter):06d}",
            enable_trade_tail_verification=False,
        )
        risk_manager = (
            RiskManager(
                event_engine,
                sim_config,
                oms=oms,
                gateway=gateway,
                clock=clock,
                market_cache=market_cache,
            )
            if cfg.enable_risk_manager
            else None
        )
        del risk_manager
        strategy = create_primary_strategy(
            event_engine,
            oms,
            sim_config,
            clock=clock,
            reference_data=ref_data,
        )

        # Synchronous bindings mirroring RuntimeEventBindings.
        event_engine.register_market(EVENT_ORDERBOOK, lambda ev: market_cache.update_book(ev.data))
        event_engine.register_market(
            EVENT_MARK_PRICE,
            lambda ev: market_cache.update_mark_price(ev.data),
        )
        event_engine.register_market(
            EVENT_AGG_TRADE,
            lambda ev: market_cache.update_trade(ev.data),
        )
        event_engine.register_execution(EVENT_EXCHANGE_ORDER_UPDATE, oms.on_exchange_update)
        event_engine.register_execution(
            EVENT_EXCHANGE_ACCOUNT_UPDATE,
            oms.on_exchange_account_update,
        )
        event_engine.register_cold(EVENT_ORDERBOOK, lambda ev: strategy.on_orderbook(ev.data))
        event_engine.register_cold(EVENT_AGG_TRADE, lambda ev: strategy.on_market_trade(ev.data))
        order_strategies: dict[str, str] = {}
        default_strategy_id = str(getattr(strategy, "name", "") or "default")

        def _track_order_strategy(ev: Event) -> None:
            order = ev.data
            oid = str(getattr(order, "client_oid", "") or "")
            intent = getattr(order, "intent", None)
            if oid and intent is not None:
                order_strategies[oid] = str(
                    getattr(intent, "strategy_id", "") or default_strategy_id
                )

        event_engine.register_cold(EVENT_ORDER_UPDATE, _track_order_strategy)
        event_engine.register_cold(EVENT_ORDER_UPDATE, lambda ev: strategy.on_order(ev.data))
        event_engine.register_cold(EVENT_TRADE_UPDATE, lambda ev: strategy.on_trade(ev.data))
        event_engine.register_cold(EVENT_POSITION_UPDATE, lambda ev: strategy.on_position(ev.data))
        event_engine.register_cold(
            EVENT_ACCOUNT_UPDATE,
            lambda ev: strategy.on_account_update(ev.data),
        )

        # Schedule recorded market events for every symbol.
        depth_cols = [
            col
            for level in range(1, LEVELS + 1)
            for col in (f"bid{level}_p", f"bid{level}_v", f"ask{level}_p", f"ask{level}_v")
        ]
        last_engine_depth: dict[str, OrderBook | None] = {s: None for s in symbols}
        last_synth_mark_t: dict[str, float] = {s: 0.0 for s in symbols}
        latency_samples_by_symbol: dict[str, dict[str, list[float]]] = {
            s: {} for s in symbols
        }
        latency_samples: dict[str, list[float]] = {}

        def _record_latency(symbol: str, metric: str, value_ms: float) -> None:
            if not math.isfinite(value_ms):
                return
            latency_samples.setdefault(metric, []).append(value_ms)
            latency_samples_by_symbol.setdefault(symbol, {}).setdefault(
                metric, []
            ).append(value_ms)

        def maybe_emit_synthetic_mark(symbol: str, mid: float, ts: float) -> None:
            if not (math.isfinite(mid) and mid > 0.0):
                return
            last = last_synth_mark_t[symbol]
            if last > 0.0 and ts - last < cfg.synthetic_mark_interval_sec:
                return
            last_synth_mark_t[symbol] = ts
            dt = datetime.fromtimestamp(ts, tz=timezone.utc)
            mp = MarkPriceData(
                symbol=symbol,
                mark_price=mid,
                index_price=mid,
                funding_rate=0.0,
                next_funding_time=dt,
                datetime=dt,
                exchange_timestamp=ts,
                received_timestamp=ts,
                received_monotonic=ts,
                dispatch_timestamp=ts,
                dispatch_monotonic=ts,
                clock_offset_ms=0.0,
                corrected_received_timestamp=ts,
            )
            gateway.on_venue_mark(symbol, mid)
            event_engine.put(Event(EVENT_MARK_PRICE, mp))

        for symbol in symbols:
            data = datasets.get(symbol)
            if data is None:
                continue
            has_mark = not data.mark.empty

            if not data.depth.empty:
                depth_rows = data.depth[depth_cols].to_numpy(dtype=float)
                depth_venue = _venue_times(data.depth, cfg.event_clock)
                depth_seen = _received_times(data.depth)
                for idx in range(len(depth_rows)):
                    row = depth_rows[idx]
                    v_ts = float(depth_venue[idx])
                    s_ts = max(float(depth_seen[idx]), v_ts)

                    def _venue_depth(
                        sym=symbol,
                        r=row,
                        vt=v_ts,
                        st=s_ts,
                    ) -> None:
                        book = _build_orderbook(
                            sym,
                            r,
                            exchange_ts=vt,
                            received_ts=vt,
                            event_ts=vt,
                        )
                        if book is not None:
                            gateway.on_venue_depth(book)

                    def _engine_depth(
                        sym=symbol,
                        r=row,
                        vt=v_ts,
                        st=s_ts,
                        emit_mark=not has_mark,
                    ) -> None:
                        book = _build_orderbook(
                            sym,
                            r,
                            exchange_ts=vt,
                            received_ts=st,
                            event_ts=st,
                        )
                        if book is None:
                            return
                        last_engine_depth[sym] = book
                        if emit_mark:
                            mid = (book.best_bid_price + book.best_ask_price) / 2.0
                            maybe_emit_synthetic_mark(sym, mid, st)
                        event_engine.put(Event(EVENT_ORDERBOOK, book))

                    _record_latency(symbol, "market_transport_ms", (s_ts - v_ts) * 1000.0)
                    schedule_event(v_ts, PRIO_VENUE_DEPTH, _venue_depth)
                    schedule_event(s_ts, PRIO_ENGINE_DEPTH, _engine_depth)

            if not data.ticker.empty:
                tick_rows = data.ticker[["bid_p", "bid_v", "ask_p", "ask_v"]].to_numpy(
                    dtype=float
                )
                ticker_venue = _venue_times(data.ticker, cfg.event_clock)
                ticker_seen = _received_times(data.ticker)
                for idx in range(len(tick_rows)):
                    bp, bv, ap, av = (float(x) for x in tick_rows[idx])
                    v_ts = float(ticker_venue[idx])
                    s_ts = max(float(ticker_seen[idx]), v_ts)

                    def _venue_ticker(
                        sym=symbol,
                        b=bp,
                        bv_=bv,
                        a=ap,
                        av_=av,
                    ) -> None:
                        gateway.on_venue_ticker(sym, b, bv_, a, av_)

                    schedule_event(v_ts, PRIO_VENUE_TICKER, _venue_ticker)

                    if cfg.react_on == "ticker":

                        def _engine_ticker(
                            sym=symbol,
                            b=bp,
                            bv_=bv,
                            a=ap,
                            av_=av,
                            vt=v_ts,
                            st=s_ts,
                            emit_mark=not has_mark,
                        ) -> None:
                            book = _merge_ticker_into_book(
                                sym,
                                last_engine_depth[sym],
                                b,
                                bv_,
                                a,
                                av_,
                                exchange_ts=vt,
                                received_ts=st,
                                event_ts=st,
                            )
                            if book is None:
                                return
                            if emit_mark:
                                maybe_emit_synthetic_mark(sym, (b + a) / 2.0, st)
                            event_engine.put(Event(EVENT_ORDERBOOK, book))

                        _record_latency(symbol, "market_transport_ms", (s_ts - v_ts) * 1000.0)
                        schedule_event(s_ts, PRIO_ENGINE_TICKER, _engine_ticker)

            if not data.trades.empty:
                trade_px = data.trades["price"].to_numpy(dtype=float)
                trade_qty = data.trades["qty"].to_numpy(dtype=float)
                trade_mib = data.trades["maker_is_buyer"].to_numpy(dtype=bool)
                trade_ids = (
                    data.trades["trade_id"].to_numpy(dtype=np.int64)
                    if "trade_id" in data.trades.columns
                    else np.arange(len(data.trades), dtype=np.int64)
                )
                trade_venue = _venue_times(data.trades, cfg.event_clock)
                trade_seen = _received_times(data.trades)
                for idx in range(len(trade_px)):
                    tid = int(trade_ids[idx])
                    px = float(trade_px[idx])
                    qty = float(trade_qty[idx])
                    mib = bool(trade_mib[idx])
                    v_ts = float(trade_venue[idx])
                    s_ts = max(float(trade_seen[idx]), v_ts)

                    def _venue_trade(
                        sym=symbol,
                        tid_=tid,
                        px_=px,
                        qty_=qty,
                        mib_=mib,
                        vt=v_ts,
                    ) -> None:
                        gateway.on_venue_trade(
                            AggTradeData(
                                symbol=sym,
                                trade_id=tid_,
                                price=px_,
                                quantity=qty_,
                                maker_is_buyer=mib_,
                                datetime=datetime.fromtimestamp(vt, tz=timezone.utc),
                                exchange_timestamp=vt,
                                received_timestamp=vt,
                                received_monotonic=vt,
                                dispatch_timestamp=vt,
                                dispatch_monotonic=vt,
                                corrected_received_timestamp=vt,
                                clock_offset_ms=0.0,
                            )
                        )

                    def _engine_trade(
                        sym=symbol,
                        tid_=tid,
                        px_=px,
                        qty_=qty,
                        mib_=mib,
                        vt=v_ts,
                        st=s_ts,
                    ) -> None:
                        event_engine.put(
                            Event(
                                EVENT_AGG_TRADE,
                                AggTradeData(
                                    symbol=sym,
                                    trade_id=tid_,
                                    price=px_,
                                    quantity=qty_,
                                    maker_is_buyer=mib_,
                                    datetime=datetime.fromtimestamp(st, tz=timezone.utc),
                                    exchange_timestamp=vt,
                                    received_timestamp=st,
                                    received_monotonic=st,
                                    dispatch_timestamp=st,
                                    dispatch_monotonic=st,
                                    corrected_received_timestamp=st,
                                    clock_offset_ms=0.0,
                                ),
                            )
                        )

                    _record_latency(symbol, "market_transport_ms", (s_ts - v_ts) * 1000.0)
                    schedule_event(v_ts, PRIO_VENUE_TRADE, _venue_trade)
                    schedule_event(s_ts, PRIO_ENGINE_TRADE, _engine_trade)

            if not data.mark.empty:
                mark_px = data.mark["mark_price"].to_numpy(dtype=float)
                index_px = (
                    data.mark["index_price"].to_numpy(dtype=float)
                    if "index_price" in data.mark.columns
                    else mark_px
                )
                funding_arr = (
                    data.mark["funding_rate"].to_numpy(dtype=float)
                    if "funding_rate" in data.mark.columns
                    else np.zeros(len(data.mark), dtype=float)
                )
                mark_venue = _venue_times(data.mark, cfg.event_clock)
                mark_seen = _received_times(data.mark)
                for idx in range(len(mark_px)):
                    mp_val = float(mark_px[idx])
                    ix_val = float(index_px[idx])
                    fr_val = float(funding_arr[idx])
                    v_ts = float(mark_venue[idx])
                    s_ts = max(float(mark_seen[idx]), v_ts)

                    schedule_event(
                        v_ts,
                        PRIO_VENUE_MARK,
                        lambda sym=symbol, mp_=mp_val: gateway.on_venue_mark(sym, mp_),
                    )

                    def _engine_mark(
                        sym=symbol,
                        mp_=mp_val,
                        ix_=ix_val,
                        fr_=fr_val,
                        vt=v_ts,
                        st=s_ts,
                    ) -> None:
                        dt = datetime.fromtimestamp(st, tz=timezone.utc)
                        event_engine.put(
                            Event(
                                EVENT_MARK_PRICE,
                                MarkPriceData(
                                    symbol=sym,
                                    mark_price=mp_,
                                    index_price=ix_,
                                    funding_rate=fr_,
                                    next_funding_time=dt,
                                    datetime=dt,
                                    exchange_timestamp=vt,
                                    received_timestamp=st,
                                    received_monotonic=st,
                                    dispatch_timestamp=st,
                                    dispatch_monotonic=st,
                                    corrected_received_timestamp=st,
                                    clock_offset_ms=0.0,
                                ),
                            )
                        )

                    schedule_event(s_ts, PRIO_ENGINE_MARK, _engine_mark)

        try:
            booted = oms.bootstrap()
            if not booted or oms.state != LifecycleState.LIVE:
                raise RuntimeError(
                    f"Replay OMS bootstrap failed: booted={booted} state={oms.state}"
                )
            while heap:
                event_ts, _prio, _seq, callback = heapq.heappop(heap)
                clock.set_time(event_ts)
                callback()
            event_engine.drain()

            for record in gateway.order_records.values():
                record.strategy_id = order_strategies.get(
                    record.client_oid, default_strategy_id
                )
            for fill_record in gateway.fill_records:
                fill_record.strategy_id = order_strategies.get(
                    fill_record.client_oid, default_strategy_id
                )

            orders = [
                record.to_dict()
                for record in sorted(
                    gateway.order_records.values(),
                    key=lambda item: (item.submit_time, item.client_oid),
                )
            ]
            fills = [record.to_dict() for record in gateway.fill_records]
            positions = gateway.get_all_positions()
            account = gateway.get_account_info()
        finally:
            oms.stop(clean_shutdown=True, reason="replay_complete")
            event_engine.stop()

        self._attach_markouts(fills, mid_series, cfg.markout_horizons_ms)
        hours = max(0.0, (max_ts - min_ts) / 3600.0)
        summary = self._build_summary(
            symbols=symbols,
            orders=orders,
            fills=fills,
            positions=positions,
            account=account,
            horizons_ms=cfg.markout_horizons_ms,
            hours=hours,
        )
        digest = _compute_digest(symbols, orders, fills)
        return ReplayResult(
            hours=hours,
            symbols=symbols,
            fills=fills,
            orders=orders,
            summary=summary,
            digest=digest,
            latency_samples=latency_samples,
            latency_samples_by_symbol=latency_samples_by_symbol,
        )

    @staticmethod
    def _attach_markouts(
        fills: list[dict[str, Any]],
        mid_series: Mapping[str, tuple[np.ndarray, np.ndarray]],
        horizons_ms: tuple[int, ...],
    ) -> None:
        for fill in fills:
            symbol = fill["symbol"]
            series = mid_series.get(symbol)
            sign = 1.0 if fill["side"] == "BUY" else -1.0
            fill_price = float(fill["price"])
            for horizon_ms in horizons_ms:
                key = f"m_{horizon_ms}"
                if series is None or fill_price <= 0.0:
                    fill[key] = None
                    continue
                mid_times, mids = series
                target = fill["t"] + horizon_ms / 1000.0
                idx = int(np.searchsorted(mid_times, target))
                if idx >= len(mid_times) or mids[idx] <= 0.0:
                    fill[key] = None
                else:
                    fill[key] = sign * math.log(float(mids[idx]) / fill_price) * 10_000.0

    @staticmethod
    def _summarize_markouts(
        fills: list[dict[str, Any]],
        horizons_ms: tuple[int, ...],
    ) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for horizon_ms in horizons_ms:
            key = f"m_{horizon_ms}"
            values = [
                float(fill[key])
                for fill in fills
                if fill.get(key) is not None and math.isfinite(float(fill[key]))
            ]
            if not values:
                out[str(horizon_ms)] = {"n": 0, "mean_bps": None, "t_stat": None}
                continue
            mean = statistics.mean(values)
            if len(values) > 1:
                stdev = statistics.stdev(values)
                se = stdev / math.sqrt(len(values)) if stdev > 0.0 else 0.0
                t_stat = mean / se if se > 0.0 else None
            else:
                t_stat = None
            out[str(horizon_ms)] = {
                "n": len(values),
                "mean_bps": mean,
                "t_stat": t_stat,
            }
        return out

    def _build_summary(
        self,
        *,
        symbols: tuple[str, ...],
        orders: list[dict[str, Any]],
        fills: list[dict[str, Any]],
        positions: list[dict[str, Any]],
        account: dict[str, Any],
        horizons_ms: tuple[int, ...],
        hours: float,
    ) -> dict[str, Any]:
        pos_by_symbol = {str(p["symbol"]).upper(): p for p in positions}
        per_symbol: dict[str, Any] = {}
        for symbol in symbols:
            sym_orders = [o for o in orders if o["symbol"] == symbol]
            sym_fills = [f for f in fills if f["symbol"] == symbol]
            accepted = [o for o in sym_orders if o["venue_accept_time"] is not None]
            filled_orders = [o for o in sym_orders if o["cum_filled_qty"] > 1e-12]
            trigger_mix: dict[str, int] = {}
            for fill in sym_fills:
                trig = fill["fill_trigger"] or "unknown"
                trigger_mix[trig] = trigger_mix.get(trig, 0) + 1
            pos = pos_by_symbol.get(symbol, {})
            realized = sum(float(f["realized_pnl"]) for f in sym_fills)
            commission = sum(float(f["commission"]) for f in sym_fills)
            unrealized = float(pos.get("unRealizedProfit", 0.0) or 0.0)
            per_symbol[symbol] = {
                "order_count": len(sym_orders),
                "accepted_count": len(accepted),
                "filled_order_count": len(filled_orders),
                "expired_post_only_count": sum(
                    1
                    for o in sym_orders
                    if o["terminal_reason"] == "POST_ONLY_WOULD_CROSS"
                ),
                "canceled_count": sum(
                    1 for o in sym_orders if o["terminal_status"] == "CANCELED"
                ),
                "fill_rate": (len(filled_orders) / len(accepted)) if accepted else 0.0,
                "fill_count": len(sym_fills),
                "maker_fills": sum(1 for f in sym_fills if f["is_maker"]),
                "notional": sum(float(f["notional"]) for f in sym_fills),
                "realized_pnl": realized,
                "unrealized_pnl": unrealized,
                "commission": commission,
                "net_pnl": realized + unrealized - commission,
                "final_position": float(pos.get("positionAmt", 0.0) or 0.0),
                "trigger_mix": trigger_mix,
                "markouts": self._summarize_markouts(sym_fills, horizons_ms),
            }

        total_accepted = sum(item["accepted_count"] for item in per_symbol.values())
        total_filled_orders = sum(
            item["filled_order_count"] for item in per_symbol.values()
        )
        total_realized = sum(float(f["realized_pnl"]) for f in fills)
        total_commission = sum(float(f["commission"]) for f in fills)
        total_unrealized = float(account.get("totalUnrealizedProfit", 0.0) or 0.0)
        return {
            "hours": hours,
            "symbols": per_symbol,
            "total": {
                "order_count": len(orders),
                "accepted_count": total_accepted,
                "filled_order_count": total_filled_orders,
                "fill_rate": (
                    total_filled_orders / total_accepted if total_accepted else 0.0
                ),
                "fill_count": len(fills),
                "maker_fills": sum(1 for f in fills if f["is_maker"]),
                "notional": sum(float(f["notional"]) for f in fills),
                "realized_pnl": total_realized,
                "unrealized_pnl": total_unrealized,
                "commission": total_commission,
                "net_pnl": total_realized + total_unrealized - total_commission,
                "markouts": self._summarize_markouts(fills, horizons_ms),
            },
        }


__all__ = [
    "DEFAULT_MARKOUT_HORIZONS_MS",
    "ProductionReplayEngine",
    "RecordedSymbolData",
    "ReplayConfig",
    "ReplayResult",
    "infer_contract_info",
    "load_recorded_symbol_data",
    "sanitize_replay_config",
]
