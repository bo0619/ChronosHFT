"""Verification tests for hot-path clock isolation and production replay."""

from __future__ import annotations

import json
import math
import subprocess
import sys
import time
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
import pytest

from alpha.factors import GLFTCalibrator
from data.ref_data import ContractInfo
from event.type import (
    TIF_GTX,
    AggTradeData,
    CancelRequest,
    OrderBook,
    OrderIntent,
    OrderRequest,
    Side,
)
from oms.order import Order
from simulator import (
    DeterministicEventEngine,
    LatencyModel,
    ProductionReplayEngine,
    RecordedSymbolData,
    ReplayConfig,
    ReplayVenueGateway,
    SimulatedClock,
)

ROOT = Path(__file__).resolve().parents[1]
BASE_TS = 1_760_000_000.0


def _base_config() -> dict:
    return {
        "execution": {"mode": "paper"},
        "symbols": ["TESTUSDT"],
        "account": {
            "initial_balance_usdt": 10_000.0,
            "leverage": 10,
            "position_mode": "ONE_WAY",
        },
        "paper_trade": {
            "maker_fee": 0.0,
            "taker_fee": 0.00025,
            "rpi_commission_rate": 0.0,
            "rpi_commission_rates": {},
            "rpi_fill_model": "public_trade_proxy",
            "cancel_ahead_model": "proportional",
            "cancel_ahead_fraction": 0.0,
            "maintenance_margin_rate": 0.005,
        },
        "oms": {
            "journal_enabled": False,
            "ack_timeout_sec": 5.0,
            "monitor_check_interval_sec": 1.0,
            "reconcile_min_interval_sec": 5.0,
        },
        "risk": {
            "active": True,
            "limits": {
                "max_order_qty": 100.0,
                "max_order_notional": 10_000.0,
                "max_pos_notional": 5_000.0,
                "max_account_gross_notional": 10_000.0,
                "max_daily_loss": 1_000.0,
                "max_drawdown_pct": 0.5,
            },
            "price_sanity": {
                "max_deviation_pct": 0.05,
                "max_spread_pct": 0.05,
            },
            "tech_health": {
                "max_order_count_per_sec": 50,
                "max_processing_lag_ms": 5000.0,
                "max_market_latency_ms": 5000.0,
            },
            "market_data_freshness": {
                "enabled": True,
                "require_mark_price": True,
                "require_book": True,
                "max_mark_age_ms": 5000.0,
                "max_book_age_ms": 5000.0,
            },
        },
        "strategy": {
            "primary_model": "glft",
            "registered_models": ["glft"],
            "model_readiness": {
                "enabled": True,
                "min_volatility_samples": 2,
                "min_model_samples": 0,
                "models": {
                    "glft": {
                        "min_volatility_samples": 2,
                        "min_model_samples": 0,
                    }
                },
            },
            "glft": {
                "gamma": 0.1,
                "target_order_notional": 50.0,
                "max_pos_usdt": 500.0,
                "cycle_interval": 0.2,
                "paper_cycle_interval": 0.2,
                "execution": {
                    "min_spread_bps": 2.0,
                    "paper_min_spread_bps": 2.0,
                    "paper_touch_snap_ticks": 5.0,
                },
                "calibrator": {
                    "window": 100,
                    "min_samples": 2,
                    "initial_sigma_bps": 5.0,
                    "initial_A": 5.0,
                    "initial_k": 0.8,
                    "sigma_max_bps": 50.0,
                    "sigma_ema_alpha": 0.2,
                    "max_tick_gap_sec": 5.0,
                    "sigma_sample_interval_s": 0.5,
                },
                "adaptive": {"enabled": False},
                "paper_intensity": {"enabled": False},
                "queue_retention": {
                    "conservative_tolerance_ticks": 1,
                    "conservative_tolerance_bps": 0.5,
                    "min_rest_sec": 0.2,
                    "size_tolerance_ratio": 0.1,
                    "max_new_orders_per_symbol_per_10min": 1500,
                },
            },
        },
    }


def _contract(symbol: str = "TESTUSDT") -> ContractInfo:
    return ContractInfo(
        symbol=symbol,
        tick_size=0.01,
        step_size=0.01,
        min_qty=0.01,
        min_notional=5.0,
        price_precision=2,
        qty_precision=2,
        status="TRADING",
    )


def _synthetic_recording(symbol: str = "TESTUSDT") -> RecordedSymbolData:
    depth_rows = []
    trade_rows = []
    ticker_rows = []
    trade_id = 1
    for i in range(40):
        t = BASE_TS + i * 0.25
        # Small oscillation so calibrator builds volatility samples and quotes get hit.
        shift = 0.02 * math.sin(i / 2.0)
        bid = round(100.00 + shift, 2)
        ask = round(bid + 0.04, 2)
        depth_rows.append(
            {
                "exchange_ts": t,
                "received_ts": t + 0.004,
                "bid1_p": bid,
                "bid1_v": 2.0,
                "ask1_p": ask,
                "ask1_v": 2.0,
                "bid2_p": round(bid - 0.01, 2),
                "bid2_v": 5.0,
                "ask2_p": round(ask + 0.01, 2),
                "ask2_v": 5.0,
                "bid3_p": 0.0,
                "bid3_v": 0.0,
                "ask3_p": 0.0,
                "ask3_v": 0.0,
                "bid4_p": 0.0,
                "bid4_v": 0.0,
                "ask4_p": 0.0,
                "ask4_v": 0.0,
                "bid5_p": 0.0,
                "bid5_v": 0.0,
                "ask5_p": 0.0,
                "ask5_v": 0.0,
            }
        )
        ticker_rows.append(
            {
                "exchange_ts": t,
                "received_ts": t + 0.003,
                "update_id": i + 1,
                "bid_p": bid,
                "bid_v": 2.0,
                "ask_p": ask,
                "ask_v": 2.0,
            }
        )
        if i >= 6:
            # Aggressive sells and buys hitting and sweeping touch quotes.
            maker_is_buyer = (i % 2) == 0
            px = round(bid - 0.02, 2) if maker_is_buyer else round(ask + 0.02, 2)
            trade_rows.append(
                {
                    "exchange_ts": t + 0.05,
                    "received_ts": t + 0.12,
                    "trade_id": trade_id,
                    "price": px,
                    "qty": 3.0,
                    "maker_is_buyer": maker_is_buyer,
                }
            )
            trade_id += 1
    return RecordedSymbolData(
        symbol=symbol,
        depth=pd.DataFrame(depth_rows),
        trades=pd.DataFrame(trade_rows),
        ticker=pd.DataFrame(ticker_rows),
    )


def _book(symbol: str, bid: float, bid_v: float, ask: float, ask_v: float, t: float) -> OrderBook:
    return OrderBook(
        symbol=symbol,
        exchange="BINANCE",
        datetime=datetime.fromtimestamp(t, tz=timezone.utc),
        bids={bid: bid_v},
        asks={ask: ask_v},
        top_bids=((bid, bid_v),),
        top_asks=((ask, ask_v),),
        best_bid_price=bid,
        best_bid_volume=bid_v,
        best_ask_price=ask,
        best_ask_volume=ask_v,
        depth_levels=1,
        exchange_timestamp=t,
        received_timestamp=t,
        received_monotonic=t,
    )


def test_glft_calibrator_uses_explicit_now_monotonic():
    calibrator = GLFTCalibrator(
        window=20,
        config={
            "min_samples": 2,
            "max_tick_gap_sec": 2.0,
            "sigma_sample_interval_s": 0.5,
        },
    )
    with patch("alpha.factors.time.perf_counter", side_effect=AssertionError("clock leak")):
        calibrator.on_orderbook(_book("TESTUSDT", 99.9, 1.0, 100.1, 1.0, 10.0), now_monotonic=10.0)
        calibrator.on_orderbook(_book("TESTUSDT", 100.9, 1.0, 101.1, 1.0, 10.5), now_monotonic=10.5)
    assert calibrator.volatility_sample_count == 1
    assert calibrator.last_tick_monotonic == pytest.approx(10.5)


def test_order_uses_injected_clock():
    clock = SimulatedClock(1234.5)
    intent = OrderIntent("GLFT_MultiScale", "TESTUSDT", Side.BUY, 100.0, 1.0, time_in_force=TIF_GTX)
    with (
        patch("oms.order.time.time", side_effect=AssertionError("wall clock leak")),
        patch("oms.order.time.perf_counter", side_effect=AssertionError("mono clock leak")),
    ):
        order = Order("oid-1", intent, clock=clock)
        assert order.created_at == pytest.approx(1234.5)
        assert order.created_monotonic == pytest.approx(1234.5)
        clock.advance(2.25)
        order.mark_submitting()
        assert order.updated_at == pytest.approx(1236.75)
        assert order.updated_monotonic == pytest.approx(1236.75)
        recovered = Order.from_record(
            {
                "client_oid": "oid-2",
                "intent": {
                    "strategy_id": "GLFT_MultiScale",
                    "symbol": "TESTUSDT",
                    "side": "BUY",
                    "price": 100.0,
                    "volume": 1.0,
                },
            },
            clock=clock,
        )
        assert recovered.created_at == pytest.approx(1236.75)


def test_production_replay_makes_zero_system_clock_calls():
    data = _synthetic_recording()
    config = _base_config()
    engine = ProductionReplayEngine(
        config,
        ReplayConfig(
            symbols=("TESTUSDT",),
            react_on="depth",
            order_latency_ms=5.0,
            cancel_latency_ms=5.0,
            return_latency_ms=3.0,
            enable_risk_manager=True,
            markout_horizons_ms=(100, 500, 1000),
        ),
        contracts={"TESTUSDT": _contract()},
    )

    modules = (
        "alpha.factors.time",
        "oms.order.time",
        "oms.order_manager.time",
        "oms.outbound_budget.time",
        "oms.outbound_gate.time",
        "oms.cancellation_manager.time",
        "gateway.binance.paper_matching.time",
        "gateway.binance.paper_ledger.time",
        "risk.manager.time",
        "risk.market_risk.time",
        "risk.account_risk.time",
        "risk.funding_controller.time",
    )
    import importlib
    import threading

    replay_thread = threading.current_thread()
    real_time_fns = {
        fn: getattr(time, fn)
        for fn in ("time", "monotonic", "perf_counter", "perf_counter_ns", "sleep")
    }

    def forbid_on_replay_thread(fn_name: str):
        real_fn = real_time_fns[fn_name]

        def _guard(*args, **kwargs):
            if threading.current_thread() is replay_thread:
                raise AssertionError(
                    f"hot path called time.{fn_name} during replay"
                )
            return real_fn(*args, **kwargs)

        return _guard

    for no_time_mod in (
        "strategy.glft",
        "oms.order_submission",
        "oms.submit_settlement",
        "oms.account_truth",
        "oms.exchange_event_processor",
        "oms.validator",
        "oms.capability_manager",
        "oms.full_reset",
        "oms.lifecycle_controller",
        "oms.reconciler",
    ):
        assert not hasattr(importlib.import_module(no_time_mod), "time")

    real_perf_counter = real_time_fns["perf_counter"]
    with ExitStack() as stack:
        stack.enter_context(
            patch(
                "oms.background_tasks.time",
                SimpleNamespace(
                    time=forbid_on_replay_thread("time"),
                    monotonic=forbid_on_replay_thread("monotonic"),
                    perf_counter=real_perf_counter,
                    perf_counter_ns=forbid_on_replay_thread("perf_counter_ns"),
                    sleep=forbid_on_replay_thread("sleep"),
                ),
            )
        )
        for mod in modules:
            for fn in ("time", "monotonic", "perf_counter", "perf_counter_ns", "sleep"):
                stack.enter_context(
                    patch(f"{mod}.{fn}", side_effect=forbid_on_replay_thread(fn))
                )
        stack.enter_context(
            patch(
                "oms.background_tasks.OMSBackgroundTaskExecutor.submit",
                side_effect=AssertionError("background task submitted during replay"),
            )
        )
        result = engine.run({"TESTUSDT": data})

    assert result.summary["total"]["order_count"] > 0
    assert result.summary["total"]["fill_count"] > 0
    assert result.summary["total"]["maker_fills"] == result.summary["total"]["fill_count"]


def test_production_replay_is_bit_for_bit_deterministic(tmp_path):
    data = _synthetic_recording()
    latency_csv = tmp_path / "latency.csv"
    pd.DataFrame(
        [
            {"ts": BASE_TS, "probe": "binance_ws_api_rtt", "ms": 4.0},
            {"ts": BASE_TS + 1, "probe": "binance_ws_api_rtt", "ms": 12.0},
            {"ts": BASE_TS + 2, "probe": "binance_ws_api_rtt", "ms": 20.0},
        ]
    ).to_csv(latency_csv, index=False)

    config = _base_config()
    engine = ProductionReplayEngine(
        config,
        ReplayConfig(
            symbols=("TESTUSDT",),
            react_on="ticker",
            latency_samples_path=str(latency_csv),
            latency_probe="binance_ws_api_rtt",
            extra_latency_ms=1.0,
            seed=42,
            markout_horizons_ms=(100, 500, 1000),
        ),
        contracts={"TESTUSDT": _contract()},
    )
    first = engine.run({"TESTUSDT": data})
    time.sleep(0.02)
    second = engine.run({"TESTUSDT": data})

    assert first.summary["total"]["fill_count"] > 0
    assert first.digest == second.digest
    assert first.fills == second.fills
    assert first.orders == second.orders
    assert first.summary == second.summary


def _run_cancel_race(cancel_latency_ms: float) -> list:
    import heapq
    import itertools

    clock = SimulatedClock(BASE_TS)
    bus = DeterministicEventEngine()
    heap = []
    seq = itertools.count(1)

    def schedule(at_time, priority, callback):
        heapq.heappush(heap, (float(at_time), int(priority), next(seq), callback))

    gw = ReplayVenueGateway(
        clock=clock,
        event_engine=bus,
        schedule_event=schedule,
        symbols=("TESTUSDT",),
        latency_model=LatencyModel(
            order_latency_ms=1.0,
            cancel_latency_ms=cancel_latency_ms,
            return_latency_ms=1.0,
        ),
        cross_fills=False,
    )
    gw.on_venue_depth(_book("TESTUSDT", 100.0, 0.01, 100.1, 1.0, BASE_TS))
    gw.on_venue_ticker("TESTUSDT", 100.0, 0.0, 100.1, 1.0)
    gw.send_order(
        OrderRequest("TESTUSDT", 100.0, 1.0, "BUY", time_in_force=TIF_GTX, post_only=True),
        "oid-race",
    )
    gw.commit_order_submission("oid-race")
    # Schedule cancel at t + 0.010, adverse trade at t + 0.030.
    schedule(BASE_TS + 0.010, 5, lambda: gw.cancel_order(CancelRequest("TESTUSDT", "oid-race")))
    schedule(
        BASE_TS + 0.030,
        0,
        lambda: gw.on_venue_trade(
            AggTradeData(
                symbol="TESTUSDT",
                trade_id=1,
                price=100.0,
                quantity=1.0,
                maker_is_buyer=True,
                datetime=datetime.fromtimestamp(BASE_TS + 0.030, tz=timezone.utc),
                exchange_timestamp=BASE_TS + 0.030,
                received_timestamp=BASE_TS + 0.030,
                received_monotonic=BASE_TS + 0.030,
            )
        ),
    )
    while heap:
        ts, _prio, _s, cb = heapq.heappop(heap)
        clock.set_time(ts)
        cb()
    return gw.fill_records


def test_cancel_latency_causes_cancel_race_fill():
    fast_cancel_fills = _run_cancel_race(cancel_latency_ms=5.0)
    slow_cancel_fills = _run_cancel_race(cancel_latency_ms=50.0)
    assert fast_cancel_fills == []
    assert len(slow_cancel_fills) == 1
    assert slow_cancel_fills[0].fill_trigger == "at_price"
    assert slow_cancel_fills[0].qty == pytest.approx(1.0)


def test_order_latency_expires_post_only_order_if_touch_crosses_in_flight():
    import heapq
    import itertools

    clock = SimulatedClock(BASE_TS)
    bus = DeterministicEventEngine()
    heap = []
    seq = itertools.count(1)

    def schedule(at_time, priority, callback):
        heapq.heappush(heap, (float(at_time), int(priority), next(seq), callback))

    gw = ReplayVenueGateway(
        clock=clock,
        event_engine=bus,
        schedule_event=schedule,
        symbols=("TESTUSDT",),
        latency_model=LatencyModel(
            order_latency_ms=50.0,
            cancel_latency_ms=5.0,
            return_latency_ms=1.0,
        ),
    )
    gw.on_venue_ticker("TESTUSDT", 100.0, 5.0, 100.1, 5.0)
    gw.send_order(
        OrderRequest("TESTUSDT", 100.0, 1.0, "BUY", time_in_force=TIF_GTX, post_only=True),
        "oid-po",
    )
    gw.commit_order_submission("oid-po")
    # Ask drops to our bid price before our order reaches the venue at +50ms.
    schedule(BASE_TS + 0.020, 1, lambda: gw.on_venue_ticker("TESTUSDT", 99.9, 5.0, 100.0, 5.0))
    while heap:
        ts, _prio, _s, cb = heapq.heappop(heap)
        clock.set_time(ts)
        cb()
    assert gw.fill_records == []
    assert gw.order_records["oid-po"].terminal_status == "EXPIRED"
    assert gw.order_records["oid-po"].terminal_reason == "POST_ONLY_WOULD_CROSS"


def test_strict_queue_position_blocks_fill_until_ahead_clears():
    clock = SimulatedClock(BASE_TS)
    bus = DeterministicEventEngine()
    gw = ReplayVenueGateway(
        clock=clock,
        event_engine=bus,
        schedule_event=lambda *_args: None,
        symbols=("TESTUSDT",),
        cross_fills=False,
    )
    gw.on_venue_depth(_book("TESTUSDT", 100.0, 10.0, 100.1, 10.0, BASE_TS))
    gw.send_order(
        OrderRequest("TESTUSDT", 100.0, 5.0, "BUY", time_in_force=TIF_GTX, post_only=True),
        "oid-q",
    )
    gw.on_venue_commit_order("oid-q")
    assert gw.order_records["oid-q"].initial_queue_ahead == pytest.approx(10.0)

    # First sell trade of 6 clears part of queue ahead -> 0 fills for us.
    gw.on_venue_trade(
        AggTradeData(
            symbol="TESTUSDT",
            trade_id=1,
            price=100.0,
            quantity=6.0,
            maker_is_buyer=True,
            datetime=datetime.fromtimestamp(BASE_TS + 0.1, tz=timezone.utc),
            exchange_timestamp=BASE_TS + 0.1,
            received_timestamp=BASE_TS + 0.1,
            received_monotonic=BASE_TS + 0.1,
        )
    )
    assert gw.fill_records == []

    # Second sell trade of 5 clears remaining 4 ahead and fills 1 of our order.
    gw.on_venue_trade(
        AggTradeData(
            symbol="TESTUSDT",
            trade_id=2,
            price=100.0,
            quantity=5.0,
            maker_is_buyer=True,
            datetime=datetime.fromtimestamp(BASE_TS + 0.2, tz=timezone.utc),
            exchange_timestamp=BASE_TS + 0.2,
            received_timestamp=BASE_TS + 0.2,
            received_monotonic=BASE_TS + 0.2,
        )
    )
    assert len(gw.fill_records) == 1
    assert gw.fill_records[0].qty == pytest.approx(1.0)
    assert gw.fill_records[0].queue_ahead_before == pytest.approx(4.0)


def test_cli_verify_determinism_on_hdf5_recording(tmp_path):
    rec_dir = tmp_path / "rec"
    rec_dir.mkdir()
    depth_rows = []
    trade_rows = []
    ticker_rows = []
    trade_id = 1
    for i in range(150):
        t = BASE_TS + i * 1.0
        step_shift = 0.05 * ((i % 3) - 1)
        bid = round(100.00 + step_shift, 2)
        ask = round(bid + 0.10, 2)
        depth_rows.append(
            {
                "exchange_ts": t,
                "received_ts": t + 0.004,
                "bid1_p": bid,
                "bid1_v": 5.0,
                "ask1_p": ask,
                "ask1_v": 5.0,
                "bid2_p": round(bid - 0.05, 2),
                "bid2_v": 10.0,
                "ask2_p": round(ask + 0.05, 2),
                "ask2_v": 10.0,
                "bid3_p": 0.0,
                "bid3_v": 0.0,
                "ask3_p": 0.0,
                "ask3_v": 0.0,
                "bid4_p": 0.0,
                "bid4_v": 0.0,
                "ask4_p": 0.0,
                "ask4_v": 0.0,
                "bid5_p": 0.0,
                "bid5_v": 0.0,
                "ask5_p": 0.0,
                "ask5_v": 0.0,
            }
        )
        ticker_rows.append(
            {
                "exchange_ts": t,
                "received_ts": t + 0.003,
                "update_id": i + 1,
                "bid_p": bid,
                "bid_v": 5.0,
                "ask_p": ask,
                "ask_v": 5.0,
            }
        )
        if i >= 95:
            maker_is_buyer = (i % 2) == 0
            px = round(bid - 0.05, 2) if maker_is_buyer else round(ask + 0.05, 2)
            trade_rows.append(
                {
                    "exchange_ts": t + 0.1,
                    "received_ts": t + 0.15,
                    "trade_id": trade_id,
                    "price": px,
                    "qty": 20.0,
                    "maker_is_buyer": maker_is_buyer,
                }
            )
            trade_id += 1
    pd.DataFrame(depth_rows).to_hdf(
        rec_dir / "KORUUSDT_depth_20261014_v2.h5",
        key="depth",
        mode="w",
        format="table",
    )
    pd.DataFrame(trade_rows).to_hdf(
        rec_dir / "KORUUSDT_trade_20261014_v2.h5",
        key="trade",
        mode="w",
        format="table",
    )
    pd.DataFrame(ticker_rows).to_hdf(
        rec_dir / "KORUUSDT_ticker_20261014_v2.h5",
        key="ticker",
        mode="w",
        format="table",
    )

    out_path = tmp_path / "out.json"
    latency_csv = tmp_path / "latency.csv"
    pd.DataFrame(
        [{"ts": BASE_TS, "probe": "binance_ws_api_rtt", "ms": 8.0}]
    ).to_csv(latency_csv, index=False)

    proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "replay_production_engine.py"),
            "--dir",
            str(rec_dir),
            "--symbols",
            "KORUUSDT",
            "--config",
            str(ROOT / "config.json"),
            "--ticks",
            "KORUUSDT=0.05",
            "--react",
            "ticker",
            "--latency-samples",
            str(latency_csv),
            "--verify-determinism",
            "--json-out",
            str(out_path),
        ],
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        check=False,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    payload = json.loads(out_path.read_text(encoding="utf-8"))
    assert payload["digest"]
    assert payload["summary"]["total"]["fill_count"] > 0
