"""Calibrate a simulated ChronosHFT desk scorecard against Live or Paper actuals.

Accepts pre-built ``chronoshft.desk_scorecard.v1`` JSON files OR raw sources
(replay JSON, Paper SQLite v5 DB, sealed Live OMSJournal v3), evaluates all
four scorecard dimensions side-by-side, classifies per-symbol trust, and prints
actionable root-cause diagnostics.

Example::

    python scripts/calibrate_simulator.py \\
        --sim-scorecard sim_scorecard.json \\
        --actual-scorecard live_scorecard.json \\
        --json-out calibration_report.json \\
        --fail-on-divergent
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scorecard import (  # noqa: E402
    DEFAULT_ATTRIBUTION_HORIZON_MS,
    DEFAULT_MARKOUT_HORIZONS_MS,
    CalibrationThresholds,
    ScorecardConfig,
    build_scorecard,
    calibrate_scorecards,
    from_oms_journal,
    from_paper_database,
    from_replay_json,
    load_scorecard_json,
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Compare a simulated desk scorecard against Live/Paper actuals"
    )
    sim_group = parser.add_mutually_exclusive_group(required=True)
    sim_group.add_argument("--sim-scorecard", help="Simulated desk scorecard JSON")
    sim_group.add_argument(
        "--sim-replay-json",
        help="replay_production_engine.py --json-out artifact",
    )

    act_group = parser.add_mutually_exclusive_group(required=True)
    act_group.add_argument("--actual-scorecard", help="Actual desk scorecard JSON")
    act_group.add_argument(
        "--actual-paper-db",
        help="Paper SQLite v5 projection (opened read-only)",
    )
    act_group.add_argument(
        "--actual-oms-journal",
        help="Sealed OMSJournal v3 base or .v3-manifest.json (opened read-only)",
    )
    act_group.add_argument(
        "--actual-replay-json",
        help="Reference replay JSON for A/B simulator calibration",
    )

    parser.add_argument("--sim-recording-dir", default="")
    parser.add_argument("--sim-latency-samples", default="")
    parser.add_argument("--actual-run-id", default="")
    parser.add_argument("--actual-recording-dir", default="")
    parser.add_argument("--actual-latency-samples", default="")
    parser.add_argument("--symbols", default="", help="Optional comma-separated symbols")
    parser.add_argument("--start", default="", help="Optional UTC window start")
    parser.add_argument("--end", default="", help="Optional UTC window end")
    parser.add_argument(
        "--horizons",
        default=",".join(str(h) for h in DEFAULT_MARKOUT_HORIZONS_MS),
        help="Comma-separated markout horizons in ms (when loading raw sources)",
    )
    parser.add_argument(
        "--attribution-horizon",
        type=int,
        default=DEFAULT_ATTRIBUTION_HORIZON_MS,
        help="Attribution horizon in ms (when loading raw sources)",
    )
    parser.add_argument(
        "--bucket-minutes",
        type=int,
        default=60,
        help="Time bucket width in minutes (when loading raw sources)",
    )

    parser.add_argument("--min-fills", type=int, default=10)
    parser.add_argument("--min-orders", type=int, default=20)
    parser.add_argument("--max-fill-rate-gap", type=float, default=0.10)
    parser.add_argument("--max-markout-bias-bps", type=float, default=1.0)
    parser.add_argument("--max-latency-p99-gap-ms", type=float, default=25.0)
    parser.add_argument("--max-fee-gap-bps", type=float, default=0.25)

    parser.add_argument("--json-out", default="", help="Optional calibration JSON output")
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress human-readable stdout report",
    )
    parser.add_argument(
        "--fail-on-divergent",
        action="store_true",
        help="Exit with code 2 when overall_status is DIVERGENT",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()] or None
    horizons = tuple(int(h.strip()) for h in args.horizons.split(",") if h.strip())
    start_ts = pd.Timestamp(args.start, tz="UTC").timestamp() if args.start else None
    end_ts = pd.Timestamp(args.end, tz="UTC").timestamp() if args.end else None

    sc_cfg = ScorecardConfig(
        markout_horizons_ms=horizons,
        attribution_horizon_ms=args.attribution_horizon,
        time_bucket_minutes=args.bucket_minutes,
    )

    if args.sim_scorecard:
        simulated = load_scorecard_json(args.sim_scorecard)
    else:
        sim_ds = from_replay_json(
            args.sim_replay_json,
            latency_csv_path=args.sim_latency_samples,
            recording_dir=args.sim_recording_dir,
        )
        simulated = build_scorecard(sim_ds, sc_cfg)

    if args.actual_scorecard:
        actual = load_scorecard_json(args.actual_scorecard)
    elif args.actual_paper_db:
        act_ds = from_paper_database(
            args.actual_paper_db,
            run_id=args.actual_run_id,
            symbols=symbols,
            start_ts=start_ts,
            end_ts=end_ts,
            recording_dir=args.actual_recording_dir,
            latency_csv_path=args.actual_latency_samples,
        )
        actual = build_scorecard(act_ds, sc_cfg)
    elif args.actual_oms_journal:
        act_ds = from_oms_journal(
            args.actual_oms_journal,
            symbols=symbols,
            start_ts=start_ts,
            end_ts=end_ts,
            recording_dir=args.actual_recording_dir,
            latency_csv_path=args.actual_latency_samples,
        )
        actual = build_scorecard(act_ds, sc_cfg)
    else:
        act_ds = from_replay_json(
            args.actual_replay_json,
            latency_csv_path=args.actual_latency_samples,
            recording_dir=args.actual_recording_dir,
        )
        actual = build_scorecard(act_ds, sc_cfg)

    thresholds = CalibrationThresholds(
        min_actual_fills=args.min_fills,
        min_sim_fills=args.min_fills,
        min_actual_orders=args.min_orders,
        max_fill_rate_abs_gap=args.max_fill_rate_gap,
        max_markout_bias_bps=args.max_markout_bias_bps,
        max_latency_p99_gap_ms=args.max_latency_p99_gap_ms,
        max_fee_gap_bps=args.max_fee_gap_bps,
    )
    report = calibrate_scorecards(simulated, actual, thresholds)

    if not args.quiet:
        print(report.format_text())
    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(report.to_json() + "\n", encoding="utf-8")
    if args.fail_on_divergent and report.trust_summary["overall_status"] == "DIVERGENT":
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
