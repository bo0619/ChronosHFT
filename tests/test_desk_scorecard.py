"""Verification tests for the unified 4-dimension trading desk scorecard."""

from __future__ import annotations

import json
import math
import sqlite3
import subprocess
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from oms.journal import OMSJournal
from scorecard import (
    SCORECARD_SCHEMA,
    FundingEvent,
    LatencySample,
    NormalizedFill,
    NormalizedOrder,
    ScorecardConfig,
    ScorecardDataset,
    build_scorecard,
    compute_fill_rate_dimension,
    compute_latency_dimension,
    compute_markout_dimension,
    compute_pnl_attribution_dimension,
    from_oms_journal,
    from_paper_database,
    from_replay_json,
    load_latency_csv,
)
from simulator import ProductionReplayEngine, ReplayConfig

from tests.test_production_replay_simulator import (
    BASE_TS,
    _base_config,
    _contract,
    _synthetic_recording,
)

ROOT = Path(__file__).resolve().parents[1]


def _make_order(
    client_oid: str,
    *,
    symbol: str = "BTCUSDT",
    strategy_id: str = "GLFT_A",
    side: str = "BUY",
    price: float = 100.0,
    qty: float = 1.0,
    filled_qty: float = 0.0,
    avg_price: float = 0.0,
    submit_time: float = BASE_TS,
    accept_time: float | None = BASE_TS + 0.005,
    terminal_time: float | None = BASE_TS + 1.005,
    accepted: bool = True,
    post_only_rejected: bool = False,
    terminal_status: str = "CANCELED",
    terminal_reason: str = "",
    resting_time_ms: float | None = 1000.0,
) -> NormalizedOrder:
    return NormalizedOrder(
        client_oid=client_oid,
        symbol=symbol,
        strategy_id=strategy_id,
        side=side,
        order_type="LIMIT",
        time_in_force="GTX",
        is_post_only=True,
        is_rpi=False,
        price=price,
        qty=qty,
        filled_qty=filled_qty,
        avg_price=avg_price,
        submit_time=submit_time,
        accept_time=accept_time,
        terminal_time=terminal_time,
        cancel_request_time=None,
        accepted=accepted,
        post_only_rejected=post_only_rejected,
        terminal_status=terminal_status,
        terminal_reason=terminal_reason,
        submit_to_accept_ms=((accept_time - submit_time) * 1000.0 if accept_time else None),
        resting_time_ms=resting_time_ms,
    )


def _make_fill(
    fill_id: str,
    *,
    client_oid: str = "o1",
    symbol: str = "BTCUSDT",
    strategy_id: str = "GLFT_A",
    side: str = "BUY",
    timestamp: float = BASE_TS + 10.0,
    price: float = 100.0,
    qty: float = 1.0,
    commission: float = 0.0,
    realized_pnl: float = 0.0,
    is_maker: bool = True,
    fill_trigger: str = "trade",
    mid_at_fill: float | None = None,
    markouts_bps: dict[int, float] | None = None,
) -> NormalizedFill:
    return NormalizedFill(
        fill_id=fill_id,
        client_oid=client_oid,
        symbol=symbol,
        strategy_id=strategy_id,
        side=side,
        timestamp=timestamp,
        price=price,
        qty=qty,
        notional=price * qty,
        commission=commission,
        realized_pnl=realized_pnl,
        is_maker=is_maker,
        fill_trigger=fill_trigger,
        mid_at_fill=mid_at_fill,
        markouts_bps=markouts_bps or {},
    )


def test_pnl_attribution_exact_waterfall_identity():
    # BUY maker at 99.90 when mid=100.00 -> 1s mid=100.10 (spread=+0.10, adv=+0.10)
    # SELL taker at 100.15 when mid=100.20 -> 1s mid=100.30 (spread=-0.05, adv=-0.10)
    fills = [
        _make_fill(
            "f1",
            client_oid="o1",
            side="BUY",
            timestamp=BASE_TS + 10.0,
            price=99.90,
            qty=2.0,
            commission=-0.02,  # rebate earned
            realized_pnl=0.0,
            is_maker=True,
            mid_at_fill=100.00,
        ),
        _make_fill(
            "f2",
            client_oid="o2",
            side="SELL",
            timestamp=BASE_TS + 20.0,
            price=100.15,
            qty=1.0,
            commission=0.05,  # fee paid
            realized_pnl=0.25,
            is_maker=False,
            mid_at_fill=100.20,
        ),
    ]
    mid_series = {
        "BTCUSDT": (
            np.array([BASE_TS + 10.0, BASE_TS + 11.0, BASE_TS + 20.0, BASE_TS + 21.0]),
            np.array([100.00, 100.10, 100.20, 100.30]),
        )
    }
    funding = [FundingEvent(symbol="BTCUSDT", timestamp=BASE_TS + 30.0, amount=0.03)]
    unrealized = 0.12

    res = compute_pnl_attribution_dimension(
        fills,
        mid_series,
        funding,
        unrealized,
        attribution_horizon_ms=1000,
        max_lag_ms=2000,
        max_mid_at_fill_lag_ms=2000,
        candidate_horizons_ms=(1000,),
    )

    assert res["attribution_horizon_ms"] == 1000
    assert res["covered_fills"] == 2
    assert res["spread_capture_usdt"] == pytest.approx(0.15)  # +0.20 - 0.05
    assert res["adverse_selection_usdt"] == pytest.approx(0.10)  # +0.20 - 0.10
    assert res["adverse_selection_cost_usdt"] == pytest.approx(-0.10)
    assert res["fee_pnl_usdt"] == pytest.approx(-0.03)  # +0.02 - 0.05
    assert res["funding_pnl_usdt"] == pytest.approx(0.03)
    assert res["total_net_pnl_usdt"] == pytest.approx(0.25 + 0.12 - 0.03 + 0.03)
    assert res["waterfall_check_usdt"] == pytest.approx(res["total_net_pnl_usdt"])
    assert (
        res["spread_capture_usdt"]
        + res["adverse_selection_usdt"]
        + res["fee_pnl_usdt"]
        + res["funding_pnl_usdt"]
        + res["inventory_residual_usdt"]
    ) == pytest.approx(res["total_net_pnl_usdt"])
    assert res["spread_capture_bps"] == pytest.approx(
        0.15 / res["covered_notional"] * 10_000.0
    )
    assert res["by_liquidity"]["maker"]["fill_count"] == 1
    assert res["by_liquidity"]["taker"]["fill_count"] == 1
    assert res["by_liquidity"]["maker"]["spread_capture_usdt"] == pytest.approx(0.20)
    assert res["by_liquidity"]["taker"]["spread_capture_usdt"] == pytest.approx(-0.05)
    assert res["by_side"]["BUY"]["adverse_selection_usdt"] == pytest.approx(0.20)
    assert res["by_side"]["SELL"]["adverse_selection_usdt"] == pytest.approx(-0.10)


def test_markout_curve_distinguishes_benign_vs_toxic_flow():
    # Benign: small & large fills staying positive across horizons.
    benign = [
        _make_fill("b1", qty=1.0, markouts_bps={100: 2.0, 500: 2.5, 1000: 3.0}),
        _make_fill("b2", qty=3.0, markouts_bps={100: 6.0, 500: 5.5, 1000: 5.0}),
    ]
    b_res = compute_markout_dimension(benign, {}, (100, 500, 1000), 5000, 5000)
    assert b_res["curve_summary"]["turns_negative_at_ms"] is None
    assert b_res["curve_summary"]["curve_decay_bps"] == pytest.approx(0.0)
    assert b_res["horizons"]["100"]["mean_bps"] == pytest.approx(4.0)
    assert b_res["horizons"]["100"]["notional_weighted_mean_bps"] == pytest.approx(5.0)
    assert b_res["horizons"]["100"]["t_stat"] is not None

    # Toxic: crosses zero at 500ms and keeps decaying.
    toxic = [
        _make_fill("t1", qty=1.0, markouts_bps={100: 1.0, 500: -2.0, 1000: -6.0}),
        _make_fill("t2", qty=1.0, markouts_bps={100: 1.2, 500: -1.8, 1000: -5.8}),
    ]
    t_res = compute_markout_dimension(toxic, {}, (100, 500, 1000), 5000, 5000)
    assert t_res["curve_summary"]["turns_negative_at_ms"] == 500
    assert t_res["curve_summary"]["curve_decay_bps"] == pytest.approx(-7.0)
    assert t_res["horizons"]["1000"]["positive_ratio"] == pytest.approx(0.0)


def test_latency_percentiles_and_measure_latency_csv(tmp_path):
    values = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 100.0]
    samples = [LatencySample("order_ack_rtt_ms", v, "BTCUSDT") for v in values]
    res = compute_latency_dimension(samples)
    assert res["total_samples"] == 10
    stats = res["metrics"]["order_ack_rtt_ms"]
    p50, p90, p95, p99, p999 = np.percentile(values, [50, 90, 95, 99, 99.9])
    assert stats["p50_ms"] == pytest.approx(p50)
    assert stats["p90_ms"] == pytest.approx(p90)
    assert stats["p95_ms"] == pytest.approx(p95)
    assert stats["p99_ms"] == pytest.approx(p99)
    assert stats["p999_ms"] == pytest.approx(p999)
    assert stats["max_ms"] == pytest.approx(100.0)
    assert stats["tail_ratio_p99_p50"] == pytest.approx(p99 / p50)

    csv_gz = tmp_path / "latency.csv.gz"
    pd.DataFrame(
        [
            {"ts": BASE_TS + 1.0, "probe": "binance_ws_api_rtt", "ms": 4.2},
            {"ts": BASE_TS + 2.0, "probe": "binance_ws_api_rtt", "ms": 18.5},
            {"ts": BASE_TS + 3.0, "probe": "binance_book_oneway", "ms": 3.1},
        ]
    ).to_csv(csv_gz, index=False, compression="gzip")
    loaded = load_latency_csv(csv_gz)
    assert len(loaded) == 3
    metrics = compute_latency_dimension(loaded)["metrics"]
    assert set(metrics.keys()) == {
        "probe:binance_ws_api_rtt",
        "probe:binance_book_oneway",
    }
    assert metrics["probe:binance_ws_api_rtt"]["n"] == 2


def test_fill_rate_taxonomy_and_resting_time():
    orders = [
        _make_order(
            "full",
            side="BUY",
            qty=2.0,
            filled_qty=2.0,
            avg_price=100.0,
            terminal_status="FILLED",
            resting_time_ms=250.0,
        ),
        _make_order(
            "partial",
            side="SELL",
            qty=2.0,
            filled_qty=1.0,
            avg_price=100.2,
            terminal_status="CANCELED",
            resting_time_ms=500.0,
        ),
        _make_order(
            "canceled",
            side="BUY",
            qty=2.0,
            filled_qty=0.0,
            terminal_status="CANCELED",
            resting_time_ms=1000.0,
        ),
        _make_order(
            "po_rej",
            side="SELL",
            qty=2.0,
            filled_qty=0.0,
            accepted=True,
            post_only_rejected=True,
            terminal_status="EXPIRED",
            terminal_reason="POST_ONLY_WOULD_CROSS",
            resting_time_ms=None,
        ),
        _make_order(
            "rej",
            side="BUY",
            qty=2.0,
            filled_qty=0.0,
            accepted=False,
            terminal_status="REJECTED",
            resting_time_ms=None,
        ),
    ]
    fills = [
        _make_fill("f1", client_oid="full", side="BUY", qty=2.0, price=100.0, fill_trigger="trade"),
        _make_fill("f2", client_oid="partial", side="SELL", qty=1.0, price=100.2, fill_trigger="cross"),
    ]
    res = compute_fill_rate_dimension(orders, fills, hours=0.5)
    assert res["submitted_orders"] == 5
    assert res["accepted_orders"] == 4
    assert res["post_only_rejected_orders"] == 1
    assert res["resting_orders"] == 3
    assert res["filled_orders"] == 2
    assert res["full_filled_orders"] == 1
    assert res["partial_filled_orders"] == 1
    assert res["canceled_orders"] == 2
    assert res["rejected_orders"] == 1
    assert res["order_fill_rate_vs_submitted"] == pytest.approx(2 / 5)
    assert res["order_fill_rate_vs_accepted"] == pytest.approx(2 / 4)
    assert res["order_fill_rate_vs_resting"] == pytest.approx(2 / 3)
    assert res["cancel_to_fill_ratio"] == pytest.approx(1.0)
    assert res["qty_fill_rate"] == pytest.approx(3.0 / 10.0)
    assert res["notional_fill_rate"] == pytest.approx(300.2 / 1000.0)
    assert res["maker_fill_ratio"] == pytest.approx(1.0)
    assert res["trigger_mix"] == {"cross": 1, "trade": 1}
    assert res["resting_time_ms"]["p50_ms"] == pytest.approx(500.0)
    assert res["by_side"]["BUY"]["filled_orders"] == 1
    assert res["by_side"]["SELL"]["filled_orders"] == 1


def test_multidimensional_slicing_symbol_strategy_and_time_bucket():
    dataset = ScorecardDataset(
        source_kind="custom",
        label="multi",
        orders=(
            _make_order(
                "o1",
                symbol="BTCUSDT",
                strategy_id="STRAT_1",
                qty=1.0,
                filled_qty=1.0,
                avg_price=100.0,
                submit_time=BASE_TS,
                accept_time=BASE_TS + 0.01,
                terminal_time=BASE_TS + 1.0,
                terminal_status="FILLED",
            ),
            _make_order(
                "o2",
                symbol="ETHUSDT",
                strategy_id="STRAT_2",
                qty=1.0,
                filled_qty=1.0,
                avg_price=50.0,
                submit_time=BASE_TS + 3700.0,
                accept_time=BASE_TS + 3700.01,
                terminal_time=BASE_TS + 3701.0,
                terminal_status="FILLED",
            ),
        ),
        fills=(
            _make_fill(
                "f1",
                client_oid="o1",
                symbol="BTCUSDT",
                strategy_id="STRAT_1",
                timestamp=BASE_TS + 1.0,
                price=100.0,
                qty=1.0,
                mid_at_fill=100.05,
                markouts_bps={1000: 2.0},
            ),
            _make_fill(
                "f2",
                client_oid="o2",
                symbol="ETHUSDT",
                strategy_id="STRAT_2",
                timestamp=BASE_TS + 3701.0,
                price=50.0,
                qty=1.0,
                mid_at_fill=50.02,
                markouts_bps={1000: -1.0},
            ),
        ),
        latency_samples=(
            LatencySample("order_ack_rtt_ms", 8.0, "BTCUSDT", "STRAT_1", BASE_TS),
            LatencySample("order_ack_rtt_ms", 12.0, "ETHUSDT", "STRAT_2", BASE_TS + 3700.0),
        ),
        unrealized_pnl_by_symbol={"BTCUSDT": 0.1, "ETHUSDT": -0.05},
    )
    sc = build_scorecard(dataset, ScorecardConfig(markout_horizons_ms=(1000,), time_bucket_minutes=60))
    assert sc.schema == SCORECARD_SCHEMA
    assert sc.symbols == ("BTCUSDT", "ETHUSDT")
    assert sc.strategies == ("STRAT_1", "STRAT_2")
    assert len(sc.by_time_bucket) == 2
    assert sc.total["fill_rate"]["fill_count"] == 2
    assert sc.by_symbol["BTCUSDT"]["fill_rate"]["fill_count"] == 1
    assert sc.by_symbol["ETHUSDT"]["pnl_attribution"]["unrealized_pnl_usdt"] == pytest.approx(-0.05)
    assert sc.by_strategy["STRAT_1"]["latency"]["metrics"]["order_ack_rtt_ms"]["p50_ms"] == pytest.approx(8.0)
    assert sc.by_strategy["STRAT_2"]["latency"]["metrics"]["order_ack_rtt_ms"]["p50_ms"] == pytest.approx(12.0)

    # Strict JSON (no NaN/Infinity) and deterministic digest.
    raw = sc.to_json()
    parsed = json.loads(raw, parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c)))
    assert parsed["digest"] == sc.digest
    assert sc.digest == build_scorecard(
        dataset, ScorecardConfig(markout_horizons_ms=(1000,), time_bucket_minutes=60)
    ).digest
    assert "Trading Desk Scorecard" in sc.format_text()


def test_replay_result_and_replay_json_produce_identical_scorecard(tmp_path):
    data = _synthetic_recording()
    engine = ProductionReplayEngine(
        _base_config(),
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
    result = engine.run({"TESTUSDT": data})
    assert result.summary["total"]["fill_count"] > 0

    cfg = ScorecardConfig(markout_horizons_ms=(100, 500, 1000), attribution_horizon_ms=1000)
    sc_mem = result.to_scorecard(cfg, label="mem")

    replay_json = tmp_path / "replay.json"
    replay_json.write_text(
        json.dumps(
            {
                "digest": result.digest,
                "hours": result.hours,
                "symbols": list(result.symbols),
                "summary": result.summary,
                "orders": result.orders,
                "fills": result.fills,
                "latency_samples": result.latency_samples,
                "latency_samples_by_symbol": result.latency_samples_by_symbol,
            }
        ),
        encoding="utf-8",
    )
    sc_json = build_scorecard(from_replay_json(replay_json, label="json"), cfg)

    assert sc_mem.digest == sc_json.digest
    assert sc_mem.total["markout"]["horizons"]["1000"]["n"] > 0
    assert sc_mem.total["latency"]["metrics"]["order_submit_to_venue_ms"]["n"] > 0
    assert sc_mem.total["latency"]["metrics"]["market_transport_ms"]["n"] > 0
    assert sc_mem.total["fill_rate"]["submitted_orders"] > 0
    assert sc_mem.total["pnl_attribution"]["covered_fills"] > 0
    assert math.isclose(
        sc_mem.total["pnl_attribution"]["waterfall_check_usdt"],
        sc_mem.total["pnl_attribution"]["total_net_pnl_usdt"],
        abs_tol=1e-9,
    )


def test_paper_sqlite_database_loader(tmp_path):
    db_path = tmp_path / "trades.sqlite3"
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE paper_runs (
                run_id TEXT PRIMARY KEY,
                started_at_utc TEXT NOT NULL,
                stopped_at_utc TEXT
            );
            CREATE TABLE paper_fills (
                journal_id TEXT NOT NULL,
                journal_seq INTEGER NOT NULL,
                journal_ts_utc TEXT NOT NULL,
                run_id TEXT NOT NULL,
                execution_id TEXT NOT NULL,
                strategy_id TEXT NOT NULL,
                client_oid TEXT NOT NULL,
                trade_id INTEGER NOT NULL,
                symbol TEXT NOT NULL,
                side TEXT NOT NULL,
                fill_qty REAL NOT NULL,
                fill_price REAL NOT NULL,
                fill_notional REAL NOT NULL,
                exchange_time REAL,
                commission REAL,
                booked_fee REAL NOT NULL,
                realized_pnl REAL,
                is_maker INTEGER,
                is_rpi INTEGER NOT NULL,
                fill_trigger TEXT NOT NULL DEFAULT '',
                market_trade_transport_latency_ms REAL,
                queue_ahead_before REAL,
                best_bid_at_fill REAL,
                best_ask_at_fill REAL,
                mid_at_fill REAL,
                quote_age_ms REAL
            );
            CREATE TABLE paper_order_events (
                event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                recorded_at_utc TEXT NOT NULL,
                run_id TEXT NOT NULL,
                client_oid TEXT NOT NULL,
                symbol TEXT NOT NULL,
                strategy_id TEXT NOT NULL,
                side TEXT NOT NULL,
                status TEXT NOT NULL,
                price REAL NOT NULL,
                quantity REAL NOT NULL,
                filled_quantity REAL NOT NULL,
                average_price REAL NOT NULL,
                time_in_force TEXT NOT NULL,
                is_post_only INTEGER NOT NULL,
                is_rpi INTEGER NOT NULL,
                order_type TEXT NOT NULL DEFAULT '',
                created_monotonic REAL,
                updated_monotonic REAL,
                event_time REAL,
                error_message TEXT NOT NULL
            );
            CREATE TABLE paper_fill_markouts (
                markout_id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL,
                client_oid TEXT NOT NULL,
                trade_id TEXT NOT NULL,
                symbol TEXT NOT NULL,
                horizon_ms INTEGER NOT NULL,
                signed_markout_bps REAL NOT NULL
            );
            CREATE TABLE paper_strategy_samples (
                sample_id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL,
                sample_time REAL,
                symbol TEXT NOT NULL,
                strategy_id TEXT NOT NULL,
                mid_price REAL,
                transport_latency_ms REAL,
                gateway_processing_latency_ms REAL,
                strategy_queue_latency_ms REAL,
                callback_age_ms REAL,
                strategy_compute_latency_ms REAL
            );
            CREATE TABLE paper_market_samples (
                sample_id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL,
                sample_time REAL,
                symbol TEXT NOT NULL,
                transport_latency_ms REAL,
                gateway_processing_latency_ms REAL
            );
            CREATE TABLE paper_account_samples (
                sample_id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL,
                unrealized_pnl REAL NOT NULL
            );
            """
        )
        conn.execute(
            "INSERT INTO paper_runs VALUES (?, ?, ?)",
            ("run-1", "2026-10-14T12:00:00Z", "2026-10-14T13:00:00Z"),
        )
        conn.executemany(
            """
            INSERT INTO paper_order_events (
                recorded_at_utc, run_id, client_oid, symbol, strategy_id, side, status,
                price, quantity, filled_quantity, average_price, time_in_force,
                is_post_only, is_rpi, order_type, created_monotonic, updated_monotonic,
                event_time, error_message
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    "2026-10-14T12:00:01Z", "run-1", "p-1", "BTCUSDT", "GLFT", "BUY", "OPEN",
                    100.0, 1.0, 0.0, 0.0, "GTX", 1, 0, "LIMIT", 10.0, 10.008, BASE_TS + 1.0, "",
                ),
                (
                    "2026-10-14T12:00:02Z", "run-1", "p-1", "BTCUSDT", "GLFT", "BUY", "FILLED",
                    100.0, 1.0, 1.0, 100.0, "GTX", 1, 0, "LIMIT", 10.0, 11.008, BASE_TS + 2.0, "",
                ),
            ],
        )
        conn.execute(
            """
            INSERT INTO paper_fills VALUES (
                'j1', 1, '2026-10-14T12:00:02Z', 'run-1', 'exec-1', 'GLFT', 'p-1', 7,
                'BTCUSDT', 'BUY', 1.0, 100.0, 100.0, ?, 0.01, 0.01, 0.05, 1, 0, 'trade',
                4.5, 2.0, 100.0, 100.1, 100.05, 12.0
            )
            """,
            (BASE_TS + 2.0,),
        )
        conn.execute(
            "INSERT INTO paper_fill_markouts (run_id, client_oid, trade_id, symbol, horizon_ms, signed_markout_bps) "
            "VALUES ('run-1', 'p-1', '7', 'BTCUSDT', 1000, 3.5)"
        )
        conn.execute(
            "INSERT INTO paper_strategy_samples (run_id, sample_time, symbol, strategy_id, mid_price, "
            "transport_latency_ms, gateway_processing_latency_ms, strategy_queue_latency_ms, "
            "callback_age_ms, strategy_compute_latency_ms) "
            "VALUES ('run-1', ?, 'BTCUSDT', 'GLFT', 100.05, 3.0, 1.0, 0.5, 4.5, 0.8)",
            (BASE_TS + 2.0,),
        )
        conn.execute(
            "INSERT INTO paper_market_samples (run_id, sample_time, symbol, transport_latency_ms, gateway_processing_latency_ms) "
            "VALUES ('run-1', ?, 'BTCUSDT', 2.2, 0.6)",
            (BASE_TS + 2.0,),
        )
        conn.execute(
            "INSERT INTO paper_account_samples (run_id, unrealized_pnl) VALUES ('run-1', 0.15)"
        )
        conn.commit()
    finally:
        conn.close()

    ds = from_paper_database(db_path)
    sc = build_scorecard(ds, ScorecardConfig(markout_horizons_ms=(1000,)))
    assert sc.total["fill_rate"]["filled_orders"] == 1
    assert sc.total["markout"]["horizons"]["1000"]["mean_bps"] == pytest.approx(3.5)
    assert sc.total["pnl_attribution"]["unrealized_pnl_usdt"] == pytest.approx(0.15)
    assert sc.total["pnl_attribution"]["covered_fills"] == 1
    lat = sc.total["latency"]["metrics"]
    assert lat["order_submit_to_venue_ms"]["p50_ms"] == pytest.approx(8.0)
    assert lat["strategy_compute_ms"]["p50_ms"] == pytest.approx(0.8)
    assert lat["strategy_queue_ms"]["p50_ms"] == pytest.approx(0.5)
    assert lat["quote_age_at_fill_ms"]["p50_ms"] == pytest.approx(12.0)


def test_oms_v3_journal_loader_with_hdf5_and_funding(tmp_path):
    journal_base = tmp_path / "oms_journal"
    journal = OMSJournal(
        {
            "oms": {
                "journal_enabled": True,
                "journal_path": str(journal_base),
                "journal_fsync": False,
                "journal_integrity_check": True,
            }
        }
    )
    order_snap_open = {
        "client_oid": "live-1",
        "exchange_oid": "EX-1",
        "status": "OPEN",
        "filled_volume": 0.0,
        "avg_price": 0.0,
        "created_at": BASE_TS + 1.0,
        "updated_at": BASE_TS + 1.01,
        "created_monotonic": 50.0,
        "updated_monotonic": 50.01,
        "error_msg": "",
        "intent": {
            "strategy_id": "GLFT_LIVE",
            "symbol": "ETHUSDT",
            "side": "BUY",
            "price": 2000.0,
            "volume": 0.1,
            "order_type": "LIMIT",
            "time_in_force": "GTX",
            "is_post_only": True,
            "reduce_only": False,
        },
    }
    order_snap_filled = {
        **order_snap_open,
        "status": "FILLED",
        "filled_volume": 0.1,
        "avg_price": 2000.0,
        "updated_at": BASE_TS + 2.0,
        "updated_monotonic": 51.01,
    }
    journal.append("command_prepared", {"command_type": "SUBMIT", "client_oid": "live-1", "order": order_snap_open})
    journal.append("order_snapshot", order_snap_open)
    journal.append("command_result", {"command_type": "SUBMIT", "client_oid": "live-1", "outcome": "ACKNOWLEDGED", "error_message": ""})
    journal.append("order_snapshot", order_snap_filled)
    journal.append(
        "execution_record",
        {
            "execution_id": "ex-1",
            "client_oid": "live-1",
            "strategy_id": "GLFT_LIVE",
            "symbol": "ETHUSDT",
            "side": "BUY",
            "fill_qty": 0.1,
            "fill_price": 2000.0,
            "exchange_time": BASE_TS + 2.0,
            "commission": 0.02,
            "realized_pnl": 0.0,
            "is_maker": True,
            "is_rpi": False,
            "fill_trigger": "trade",
            "quote_age_ms": 15.0,
        },
    )
    # Duplicate execution_id must be ignored.
    journal.append(
        "execution_record",
        {
            "execution_id": "ex-1",
            "client_oid": "live-1",
            "strategy_id": "GLFT_LIVE",
            "symbol": "ETHUSDT",
            "side": "BUY",
            "fill_qty": 0.1,
            "fill_price": 2000.0,
            "exchange_time": BASE_TS + 2.0,
            "commission": 0.02,
            "realized_pnl": 0.0,
            "is_maker": True,
        },
    )
    # FUNDING_FEE counts; TRANSFER must be excluded from funding PnL.
    journal.append(
        "external_cash_flow_record",
        {
            "income_id": "inc-1",
            "income_type": "FUNDING_FEE",
            "asset": "USDT",
            "amount": -0.05,
            "income_time_ms": int((BASE_TS + 3.0) * 1000),
            "symbol": "ETHUSDT",
        },
    )
    journal.append(
        "external_cash_flow_record",
        {
            "income_id": "inc-2",
            "income_type": "TRANSFER",
            "asset": "USDT",
            "amount": 500.0,
            "income_time_ms": int((BASE_TS + 4.0) * 1000),
            "symbol": "",
        },
    )

    rec_dir = tmp_path / "rec"
    rec_dir.mkdir()
    pd.DataFrame(
        [
            {"exchange_ts": BASE_TS + 2.0, "received_ts": BASE_TS + 2.003, "bid_p": 2000.0, "bid_v": 1.0, "ask_p": 2000.4, "ask_v": 1.0},
            {"exchange_ts": BASE_TS + 3.0, "received_ts": BASE_TS + 3.003, "bid_p": 2000.8, "bid_v": 1.0, "ask_p": 2001.2, "ask_v": 1.0},
        ]
    ).to_hdf(rec_dir / "ETHUSDT_ticker_20261014_v2.h5", key="ticker", mode="w", format="table")

    latency_csv = tmp_path / "latency.csv"
    pd.DataFrame([{"ts": BASE_TS + 2.0, "probe": "binance_ws_api_rtt", "ms": 9.5}]).to_csv(
        latency_csv, index=False
    )

    manifest_path = Path(f"{journal_base}.v3-manifest.json")
    manifest_before = manifest_path.read_bytes()
    ds = from_oms_journal(
        manifest_path,
        recording_dir=str(rec_dir),
        latency_csv_path=str(latency_csv),
    )
    assert manifest_path.read_bytes() == manifest_before

    sc = build_scorecard(ds, ScorecardConfig(markout_horizons_ms=(1000,), attribution_horizon_ms=1000))
    assert sc.total["fill_rate"]["fill_count"] == 1
    assert sc.total["pnl_attribution"]["funding_pnl_usdt"] == pytest.approx(-0.05)
    assert sc.total["pnl_attribution"]["spread_capture_usdt"] == pytest.approx(0.02)
    assert sc.total["pnl_attribution"]["adverse_selection_usdt"] == pytest.approx(0.08)
    assert sc.total["latency"]["metrics"]["order_submit_to_venue_ms"]["p50_ms"] == pytest.approx(10.0)
    assert sc.total["latency"]["metrics"]["probe:binance_ws_api_rtt"]["p50_ms"] == pytest.approx(9.5)
    assert sc.total["markout"]["horizons"]["1000"]["n"] == 1


def test_cli_build_scorecard_and_replay_scorecard_flags(tmp_path):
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
        rec_dir / "KORUUSDT_depth_20261014_v2.h5", key="depth", mode="w", format="table"
    )
    pd.DataFrame(ticker_rows).to_hdf(
        rec_dir / "KORUUSDT_ticker_20261014_v2.h5", key="ticker", mode="w", format="table"
    )
    pd.DataFrame(trade_rows).to_hdf(
        rec_dir / "KORUUSDT_trade_20261014_v2.h5", key="trade", mode="w", format="table"
    )

    replay_json = tmp_path / "replay.json"
    sc_from_replay = tmp_path / "sc_replay.json"
    sc_from_cli = tmp_path / "sc_cli.json"

    proc1 = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "replay_production_engine.py"),
            "--dir",
            str(rec_dir),
            "--symbols",
            "KORUUSDT",
            "--scorecard",
            "--scorecard-out",
            str(sc_from_replay),
            "--json-out",
            str(replay_json),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc1.returncode == 0, proc1.stderr
    assert "Trading Desk Scorecard" in proc1.stdout

    proc2 = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "build_scorecard.py"),
            "--replay-json",
            str(replay_json),
            "--json-out",
            str(sc_from_cli),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc2.returncode == 0, proc2.stderr

    doc1 = json.loads(sc_from_replay.read_text(encoding="utf-8"))
    doc2 = json.loads(sc_from_cli.read_text(encoding="utf-8"))
    assert doc1["schema"] == SCORECARD_SCHEMA
    assert doc2["schema"] == SCORECARD_SCHEMA
    assert doc1["digest"] == doc2["digest"]
