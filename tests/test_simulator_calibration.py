"""Verification tests for the simulation vs Live/Paper scorecard calibrator."""

from __future__ import annotations

import copy
import json
import subprocess
import sys
from pathlib import Path

import pytest

from oms.journal import OMSJournal
from scorecard import (
    CALIBRATION_SCHEMA,
    SCORECARD_SCHEMA,
    CalibrationThresholds,
    ScorecardConfig,
    calibrate_scorecards,
    load_scorecard_json,
)
from simulator import ProductionReplayEngine, ReplayConfig
from tests.test_production_replay_simulator import (
    BASE_TS,
    _base_config,
    _contract,
    _synthetic_recording,
)

ROOT = Path(__file__).resolve().parents[1]


def _make_slice(
    *,
    symbol: str = "BTCUSDT",
    submitted_orders: int = 100,
    accepted_orders: int = 95,
    resting_orders: int = 90,
    filled_orders: int = 36,
    fill_count: int = 40,
    fills_per_hour: float = 40.0,
    post_only_reject_rate: float = 0.02,
    markout_100: tuple[float, float] = (1.5, 1.0),
    markout_500: tuple[float, float] = (1.2, 1.2),
    markout_1000: tuple[float, float] = (1.0, 1.5),
    order_lat_p50: float = 5.0,
    order_lat_p99: float = 12.0,
    extra_latency_metrics: dict[str, dict] | None = None,
    spread_bps: float = 2.5,
    adverse_bps: float = -1.5,
    fee_bps: float = 0.0,
    funding_bps: float = 0.0,
    funding_usdt: float = 0.0,
    residual_bps: float = 0.0,
    turns_negative_at_ms: int | None = None,
) -> dict:
    fr_rest = filled_orders / resting_orders if resting_orders else 0.0
    fr_acc = filled_orders / accepted_orders if accepted_orders else 0.0
    gross_mo_bps = spread_bps + adverse_bps
    net_bps = gross_mo_bps + fee_bps + funding_bps + residual_bps
    notional = float(fill_count) * 100.0
    lat_metrics = {
        "order_submit_to_venue_ms": {
            "n": submitted_orders,
            "mean_ms": order_lat_p50,
            "std_ms": 1.0,
            "min_ms": order_lat_p50,
            "p50_ms": order_lat_p50,
            "p75_ms": order_lat_p50,
            "p90_ms": order_lat_p99,
            "p95_ms": order_lat_p99,
            "p99_ms": order_lat_p99,
            "p999_ms": order_lat_p99,
            "max_ms": order_lat_p99,
            "tail_ratio_p99_p50": order_lat_p99 / order_lat_p50 if order_lat_p50 else None,
        }
    }
    if extra_latency_metrics:
        lat_metrics.update(extra_latency_metrics)

    def _mo(mean_bps: float, std_bps: float) -> dict:
        return {
            "n": fill_count,
            "coverage": 1.0,
            "mean_bps": mean_bps,
            "notional_weighted_mean_bps": mean_bps,
            "net_mean_bps": mean_bps + fee_bps,
            "net_notional_weighted_mean_bps": mean_bps + fee_bps,
            "median_bps": mean_bps,
            "p10_bps": mean_bps - std_bps,
            "p25_bps": mean_bps - 0.5 * std_bps,
            "p75_bps": mean_bps + 0.5 * std_bps,
            "p90_bps": mean_bps + std_bps,
            "std_bps": std_bps,
            "t_stat": mean_bps / (std_bps / (fill_count ** 0.5)) if fill_count > 1 and std_bps else None,
            "positive_ratio": 0.6,
            "mean_mid_move_bps": adverse_bps,
            "notional_weighted_mid_move_bps": adverse_bps,
        }

    return {
        "markout": {
            "horizons": {
                "100": _mo(*markout_100),
                "500": _mo(*markout_500),
                "1000": _mo(*markout_1000),
            },
            "by_side": {
                "BUY": {
                    "100": {"n": fill_count // 2, "mean_bps": markout_100[0]},
                    "500": {"n": fill_count // 2, "mean_bps": markout_500[0]},
                    "1000": {"n": fill_count // 2, "mean_bps": markout_1000[0]},
                },
                "SELL": {
                    "100": {"n": fill_count // 2, "mean_bps": markout_100[0]},
                    "500": {"n": fill_count // 2, "mean_bps": markout_500[0]},
                    "1000": {"n": fill_count // 2, "mean_bps": markout_1000[0]},
                },
            },
            "by_liquidity": {"maker": {}, "taker": {}},
            "curve_summary": {
                "horizons_ms": [100, 500, 1000],
                "curve_decay_bps": markout_1000[0] - markout_100[0],
                "turns_negative_at_ms": turns_negative_at_ms,
            },
        },
        "latency": {"metrics": lat_metrics, "total_samples": submitted_orders},
        "fill_rate": {
            "submitted_orders": submitted_orders,
            "accepted_orders": accepted_orders,
            "post_only_rejected_orders": int(round(submitted_orders * post_only_reject_rate)),
            "resting_orders": resting_orders,
            "filled_orders": filled_orders,
            "order_fill_rate_vs_submitted": filled_orders / submitted_orders if submitted_orders else 0.0,
            "order_fill_rate_vs_accepted": fr_acc,
            "order_fill_rate_vs_resting": fr_rest,
            "qty_fill_rate": fr_rest,
            "post_only_reject_rate": post_only_reject_rate,
            "cancel_to_fill_ratio": 1.5,
            "maker_fill_ratio": 1.0,
            "fill_count": fill_count,
            "fills_per_hour": fills_per_hour,
            "resting_time_ms": {"p50_ms": 500.0},
            "by_side": {
                "BUY": {"order_fill_rate_vs_resting": fr_rest, "qty_fill_rate": fr_rest, "fill_count": fill_count // 2},
                "SELL": {"order_fill_rate_vs_resting": fr_rest, "qty_fill_rate": fr_rest, "fill_count": fill_count - fill_count // 2},
            },
        },
        "pnl_attribution": {
            "attribution_horizon_ms": 1000,
            "requested_horizon_ms": 1000,
            "covered_fills": fill_count,
            "total_fills": fill_count,
            "attribution_coverage": 1.0,
            "total_notional": notional,
            "covered_notional": notional,
            "spread_capture_usdt": spread_bps / 10_000.0 * notional,
            "spread_capture_bps": spread_bps,
            "adverse_selection_usdt": adverse_bps / 10_000.0 * notional,
            "adverse_selection_bps": adverse_bps,
            "gross_markout_pnl_usdt": gross_mo_bps / 10_000.0 * notional,
            "gross_markout_bps": gross_mo_bps,
            "fee_pnl_usdt": fee_bps / 10_000.0 * notional,
            "fee_bps": fee_bps,
            "funding_pnl_usdt": funding_usdt,
            "funding_bps": funding_bps,
            "inventory_residual_usdt": residual_bps / 10_000.0 * notional,
            "inventory_residual_bps": residual_bps,
            "total_net_pnl_usdt": net_bps / 10_000.0 * notional,
            "net_pnl_bps": net_bps,
        },
    }


def _make_scorecard(
    kind: str,
    label: str,
    *,
    by_symbol: dict[str, dict] | None = None,
    total: dict | None = None,
    start_ts: float = BASE_TS,
    end_ts: float = BASE_TS + 3600.0,
    strategy: str = "GLFT",
) -> dict:
    syms = by_symbol or {"BTCUSDT": _make_slice()}
    tot = total or copy.deepcopy(next(iter(syms.values())))
    return {
        "schema": SCORECARD_SCHEMA,
        "digest": f"digest-{kind}-{label}",
        "source": {"kind": kind, "label": label, "run_id": "", "source_digest": "", "source_path": ""},
        "window": {"start_ts": start_ts, "end_ts": end_ts, "hours": (end_ts - start_ts) / 3600.0},
        "config": {"markout_horizons_ms": [100, 500, 1000], "attribution_horizon_ms": 1000},
        "symbols": sorted(syms.keys()),
        "strategies": [strategy],
        "total": tot,
        "by_symbol": syms,
        "by_strategy": {strategy: tot},
        "by_time_bucket": {"2026-10-14T12:00:00Z": tot},
    }


def test_identical_scorecards_are_trusted_with_zero_gaps():
    base = _make_scorecard("replay", "sim")
    actual = _make_scorecard("oms_journal", "live")
    report = calibrate_scorecards(base, actual)
    assert report.schema == CALIBRATION_SCHEMA
    assert report.trust_summary["overall_status"] == "TRUSTED"
    assert report.trust_summary["trusted_symbols"] == ["BTCUSDT"]
    assert report.trust_summary["trusted_symbol_ratio"] == pytest.approx(1.0)
    assert report.window_alignment["aligned"] is True
    assert report.total["fill_rate"]["order_fill_rate_vs_resting"]["delta"] == pytest.approx(0.0)
    assert report.total["markout"]["rmse_bps"] == pytest.approx(0.0)
    assert report.total["markout"]["mean_bias_bps"] == pytest.approx(0.0)
    assert report.total["pnl_attribution"]["bps"]["net_pnl_bps"]["delta"] == pytest.approx(0.0)
    assert report.diagnostics == ()

    # Strict JSON (no NaN/Infinity) and deterministic digest.
    raw = report.to_json()
    parsed = json.loads(raw, parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c)))
    assert parsed["digest"] == report.digest
    assert report.digest == calibrate_scorecards(base, actual).digest
    assert "Simulator Calibration [TRUSTED]" in report.format_text()


def test_optimistic_queue_and_adverse_selection_diagnosed_as_divergent():
    sim = _make_scorecard(
        "replay",
        "sim",
        by_symbol={
            "BTCUSDT": _make_slice(
                filled_orders=63,
                fill_count=65,
                markout_100=(2.0, 1.0),
                markout_500=(1.8, 1.0),
                markout_1000=(1.5, 1.0),
            )
        },
    )
    act = _make_scorecard(
        "oms_journal",
        "live",
        by_symbol={
            "BTCUSDT": _make_slice(
                filled_orders=27,
                fill_count=30,
                markout_100=(0.5, 1.0),
                markout_500=(-1.2, 1.0),
                markout_1000=(-2.5, 1.0),
                turns_negative_at_ms=500,
            )
        },
    )
    report = calibrate_scorecards(sim, act)
    assert report.trust_summary["overall_status"] == "DIVERGENT"
    assert report.trust_summary["divergent_symbols"] == ["BTCUSDT"]
    codes = {d["code"] for d in report.by_symbol["BTCUSDT"]["diagnostics"]}
    assert "SIM_OPTIMISTIC_QUEUE_MODEL" in codes
    assert "SIM_UNDERESTIMATED_ADVERSE_SELECTION" in codes

    mo = report.by_symbol["BTCUSDT"]["markout"]
    assert mo["worst_horizon_ms"] == 1000
    assert mo["mean_bias_bps"] == pytest.approx((1.5 + 3.0 + 4.0) / 3.0)
    assert mo["rmse_bps"] == pytest.approx(((1.5**2 + 3.0**2 + 4.0**2) / 3.0) ** 0.5)
    assert mo["horizons"]["1000"]["statistically_significant"] is True
    assert mo["horizons"]["1000"]["welch_t_stat"] > 10.0


def test_underestimated_order_latency_and_tail_jitter_diagnostics():
    sim = _make_scorecard(
        "replay",
        "sim",
        by_symbol={
            "BTCUSDT": _make_slice(
                order_lat_p50=4.0,
                order_lat_p99=10.0,
                post_only_reject_rate=0.01,
            )
        },
    )
    act = _make_scorecard(
        "paper_sqlite",
        "paper",
        by_symbol={
            "BTCUSDT": _make_slice(
                order_lat_p50=15.0,
                order_lat_p99=80.0,
                post_only_reject_rate=0.12,
                extra_latency_metrics={
                    "strategy_compute_ms": {
                        "n": 100,
                        "p50_ms": 1.0,
                        "p99_ms": 9.5,
                        "max_ms": 14.0,
                    }
                },
            )
        },
    )
    report = calibrate_scorecards(sim, act)
    codes = {d["code"] for d in report.by_symbol["BTCUSDT"]["diagnostics"]}
    assert "SIM_UNDERESTIMATED_ORDER_LATENCY" in codes
    assert "SIM_MISSING_TAIL_LATENCY" in codes
    assert "UNMODELED_LOCAL_HOTPATH_LATENCY" in codes
    tail = next(
        d for d in report.by_symbol["BTCUSDT"]["diagnostics"]
        if d["code"] == "SIM_MISSING_TAIL_LATENCY"
    )
    assert tail["severity"] == "error"


def test_fee_funding_and_spread_capture_mismatch_diagnostics():
    sim = _make_scorecard(
        "replay",
        "sim",
        by_symbol={
            "BTCUSDT": _make_slice(
                spread_bps=4.0,
                fee_bps=0.0,
                funding_bps=0.0,
                funding_usdt=0.0,
            )
        },
    )
    act = _make_scorecard(
        "oms_journal",
        "live",
        by_symbol={
            "BTCUSDT": _make_slice(
                spread_bps=1.2,
                fee_bps=-1.5,
                funding_bps=-0.8,
                funding_usdt=-0.32,
            )
        },
    )
    report = calibrate_scorecards(sim, act)
    codes = {d["code"] for d in report.by_symbol["BTCUSDT"]["diagnostics"]}
    assert "SIM_FEE_MODEL_MISMATCH" in codes
    assert "SIM_MISSING_FUNDING_COST" in codes
    assert "SIM_SPREAD_CAPTURE_GAP" in codes


def test_per_symbol_mixed_trust_insufficient_data_and_window_mismatch():
    sim = _make_scorecard(
        "replay",
        "sim",
        start_ts=BASE_TS,
        end_ts=BASE_TS + 3600.0,
        by_symbol={
            "BTCUSDT": _make_slice(),
            "ETHUSDT": _make_slice(filled_orders=60, fill_count=60),
            "SOLUSDT": _make_slice(submitted_orders=5, accepted_orders=5, resting_orders=5, filled_orders=2, fill_count=2),
            "SIMONLY": _make_slice(),
        },
    )
    act = _make_scorecard(
        "oms_journal",
        "live",
        start_ts=BASE_TS + 1800.0,
        end_ts=BASE_TS + 5400.0,
        by_symbol={
            "BTCUSDT": _make_slice(),
            "ETHUSDT": _make_slice(filled_orders=20, fill_count=20),
            "SOLUSDT": _make_slice(submitted_orders=5, accepted_orders=5, resting_orders=5, filled_orders=2, fill_count=2),
            "LIVEONLY": _make_slice(),
        },
    )
    report = calibrate_scorecards(sim, act)
    assert report.window_alignment["aligned"] is False
    assert report.window_alignment["overlap_ratio"] == pytest.approx(0.5)
    assert report.symbol_alignment == {
        "common_symbols": ["BTCUSDT", "ETHUSDT", "SOLUSDT"],
        "sim_only_symbols": ["SIMONLY"],
        "actual_only_symbols": ["LIVEONLY"],
    }
    assert report.by_symbol["BTCUSDT"]["status"] == "TRUSTED"
    assert report.by_symbol["ETHUSDT"]["status"] == "DIVERGENT"
    assert report.by_symbol["SOLUSDT"]["status"] == "INSUFFICIENT_DATA"
    assert report.trust_summary["overall_status"] == "DIVERGENT"
    assert report.trust_summary["trusted_symbol_ratio"] == pytest.approx(1 / 3)
    assert any(d["code"] == "WINDOW_MISMATCH" for d in report.diagnostics)


def test_end_to_end_replay_vs_replay_calibration():
    data = _synthetic_recording()
    fast_engine = ProductionReplayEngine(
        _base_config(),
        ReplayConfig(
            symbols=("TESTUSDT",),
            react_on="depth",
            order_latency_ms=2.0,
            cancel_latency_ms=2.0,
            return_latency_ms=1.0,
            enable_risk_manager=True,
            markout_horizons_ms=(100, 500, 1000),
        ),
        contracts={"TESTUSDT": _contract()},
    )
    slow_engine = ProductionReplayEngine(
        _base_config(),
        ReplayConfig(
            symbols=("TESTUSDT",),
            react_on="depth",
            order_latency_ms=15.0,
            cancel_latency_ms=15.0,
            return_latency_ms=10.0,
            enable_risk_manager=True,
            markout_horizons_ms=(100, 500, 1000),
        ),
        contracts={"TESTUSDT": _contract()},
    )
    sc_cfg = ScorecardConfig(markout_horizons_ms=(100, 500, 1000), attribution_horizon_ms=1000)
    sc_fast = fast_engine.run({"TESTUSDT": data}).to_scorecard(sc_cfg, label="fast")
    sc_slow = slow_engine.run({"TESTUSDT": data}).to_scorecard(sc_cfg, label="slow")

    report = calibrate_scorecards(
        sc_fast,
        sc_slow,
        CalibrationThresholds(min_actual_fills=1, min_sim_fills=1, min_actual_orders=1),
    )
    assert report.schema == CALIBRATION_SCHEMA
    assert report.by_symbol["TESTUSDT"]["latency"]["metrics"]["order_submit_to_venue_ms"]["delta_p50_ms"] < 0.0
    assert any(d["code"] == "SIM_UNDERESTIMATED_ORDER_LATENCY" for d in report.diagnostics)


def test_cli_calibrate_simulator_and_fail_on_divergent(tmp_path):
    sim_sc = tmp_path / "sim_sc.json"
    act_same = tmp_path / "act_same.json"
    act_div = tmp_path / "act_div.json"
    out_ok = tmp_path / "cal_ok.json"
    out_div = tmp_path / "cal_div.json"

    sim_doc = _make_scorecard("replay", "sim")
    act_same_doc = _make_scorecard("oms_journal", "live")
    act_div_doc = _make_scorecard(
        "oms_journal",
        "live_div",
        by_symbol={"BTCUSDT": _make_slice(filled_orders=10, fill_count=12)},
    )
    sim_sc.write_text(json.dumps(sim_doc), encoding="utf-8")
    act_same.write_text(json.dumps(act_same_doc), encoding="utf-8")
    act_div.write_text(json.dumps(act_div_doc), encoding="utf-8")
    assert load_scorecard_json(sim_sc)["schema"] == SCORECARD_SCHEMA

    proc_ok = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "calibrate_simulator.py"),
            "--sim-scorecard",
            str(sim_sc),
            "--actual-scorecard",
            str(act_same),
            "--json-out",
            str(out_ok),
            "--fail-on-divergent",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_ok.returncode == 0, proc_ok.stderr
    assert "[TRUSTED]" in proc_ok.stdout
    ok_doc = json.loads(out_ok.read_text(encoding="utf-8"))
    assert ok_doc["schema"] == CALIBRATION_SCHEMA

    proc_div = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "calibrate_simulator.py"),
            "--sim-scorecard",
            str(sim_sc),
            "--actual-scorecard",
            str(act_div),
            "--json-out",
            str(out_div),
            "--fail-on-divergent",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_div.returncode == 2
    assert "[DIVERGENT]" in proc_div.stdout
    assert "SIM_OPTIMISTIC_QUEUE_MODEL" in proc_div.stdout
    div_doc = json.loads(out_div.read_text(encoding="utf-8"))
    assert div_doc["trust_summary"]["overall_status"] == "DIVERGENT"

    # Also verify raw --sim-replay-json + --actual-oms-journal path.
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
    journal.append(
        "execution_record",
        {
            "execution_id": "ex-1",
            "client_oid": "live-1",
            "strategy_id": "GLFT",
            "symbol": "TESTUSDT",
            "side": "BUY",
            "fill_qty": 1.0,
            "fill_price": 100.0,
            "exchange_time": BASE_TS + 2.0,
            "commission": 0.0,
            "realized_pnl": 0.0,
            "is_maker": True,
        },
    )
    replay_json = tmp_path / "replay.json"
    replay_json.write_text(
        json.dumps(
            {
                "digest": "r1",
                "hours": 1.0,
                "symbols": ["TESTUSDT"],
                "summary": {"symbols": {"TESTUSDT": {"unrealized_pnl": 0.0}}, "total": {"unrealized_pnl": 0.0}},
                "orders": [],
                "fills": [],
            }
        ),
        encoding="utf-8",
    )
    proc_raw = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "calibrate_simulator.py"),
            "--sim-replay-json",
            str(replay_json),
            "--actual-oms-journal",
            str(journal_base),
            "--quiet",
            "--json-out",
            str(tmp_path / "cal_raw.json"),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_raw.returncode == 0, proc_raw.stderr
    raw_doc = json.loads((tmp_path / "cal_raw.json").read_text(encoding="utf-8"))
    assert raw_doc["schema"] == CALIBRATION_SCHEMA
    assert raw_doc["trust_summary"]["overall_status"] == "INSUFFICIENT_DATA"
