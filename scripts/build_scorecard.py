"""Build a unified 4-dimension ChronosHFT trading desk scorecard.

Supports three execution sources under the identical
``chronoshft.desk_scorecard.v1`` schema:

* ``--replay-json``: output from ``scripts/replay_production_engine.py --json-out``
* ``--paper-db``: read-only SQLite v5 projection (``storage/paper/trades.sqlite3``)
* ``--oms-journal``: sealed ``OMSJournal`` v3 segments (read-only)

Optional ``--recording-dir`` (v2 HDF5) and ``--latency-samples`` (output of
``scripts/measure_latency.py``) enrich live and paper runs with multi-horizon
markouts, spread-capture/adverse-selection attribution, and probe latency tails.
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
    ScorecardConfig,
    build_scorecard,
    from_oms_journal,
    from_paper_database,
    from_replay_json,
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build a unified 4-dimension trading desk scorecard"
    )
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument(
        "--replay-json",
        help="Path to replay_production_engine.py --json-out artifact",
    )
    src.add_argument(
        "--paper-db",
        help="Path to Paper SQLite v5 projection (opened read-only)",
    )
    src.add_argument(
        "--oms-journal",
        help="Path to OMSJournal v3 base or .v3-manifest.json (opened read-only)",
    )
    parser.add_argument(
        "--run-id",
        default="",
        help="Paper run ID filter (default: latest; pass ALL for all runs)",
    )
    parser.add_argument(
        "--recording-dir",
        default="",
        help="Optional v2 HDF5 recording dir for mid/markout enrichment",
    )
    parser.add_argument(
        "--latency-samples",
        default="",
        help="Optional measure_latency.py .csv or .csv.gz samples path",
    )
    parser.add_argument(
        "--symbols",
        default="",
        help="Optional comma-separated symbol filter",
    )
    parser.add_argument("--start", default="", help="Optional UTC window start")
    parser.add_argument("--end", default="", help="Optional UTC window end")
    parser.add_argument(
        "--horizons",
        default=",".join(str(h) for h in DEFAULT_MARKOUT_HORIZONS_MS),
        help="Comma-separated markout horizons in ms",
    )
    parser.add_argument(
        "--attribution-horizon",
        type=int,
        default=DEFAULT_ATTRIBUTION_HORIZON_MS,
        help="Horizon in ms for spread-capture vs adverse-selection attribution",
    )
    parser.add_argument(
        "--max-markout-lag-ms",
        type=int,
        default=5000,
        help="Maximum acceptable lag in ms when matching future mid prices",
    )
    parser.add_argument(
        "--bucket-minutes",
        type=int,
        default=60,
        help="Time bucket width in minutes for by_time_bucket slicing",
    )
    parser.add_argument("--label", default="", help="Optional scorecard label")
    parser.add_argument(
        "--json-out",
        default="",
        help="Optional path to write canonical scorecard JSON",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress human-readable stdout report",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()] or None
    horizons = tuple(int(h.strip()) for h in args.horizons.split(",") if h.strip())
    start_ts = pd.Timestamp(args.start, tz="UTC").timestamp() if args.start else None
    end_ts = pd.Timestamp(args.end, tz="UTC").timestamp() if args.end else None

    config = ScorecardConfig(
        markout_horizons_ms=horizons,
        attribution_horizon_ms=args.attribution_horizon,
        max_markout_lag_ms=args.max_markout_lag_ms,
        time_bucket_minutes=args.bucket_minutes,
    )

    if args.replay_json:
        dataset = from_replay_json(
            args.replay_json,
            label=args.label,
            latency_csv_path=args.latency_samples,
            recording_dir=args.recording_dir,
        )
    elif args.paper_db:
        dataset = from_paper_database(
            args.paper_db,
            run_id=args.run_id,
            symbols=symbols,
            start_ts=start_ts,
            end_ts=end_ts,
            recording_dir=args.recording_dir,
            latency_csv_path=args.latency_samples,
            label=args.label,
        )
    else:
        dataset = from_oms_journal(
            args.oms_journal,
            symbols=symbols,
            start_ts=start_ts,
            end_ts=end_ts,
            recording_dir=args.recording_dir,
            latency_csv_path=args.latency_samples,
            label=args.label,
        )

    scorecard = build_scorecard(dataset, config=config)
    if not args.quiet:
        print(scorecard.format_text())
    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(scorecard.to_json() + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
