"""Replay recorded market data through the real ChronosHFT production engine.

Feeds recorded v2 HDF5 streams (``depth``, ``trade``, optional ``ticker`` and
``mark``) into ``GLFTStrategy`` + ``OMS`` + ``RiskManager`` +
``PaperMatchingEngine`` + ``PaperLedger`` on a strictly monotonic simulated
clock, with dual-clock replay (exchange time on venue, receipt time on engine)
and empirical latency sampling from ``scripts/measure_latency.py`` CSV output.

Example::

    python scripts/replay_production_engine.py \
        --dir storage/research --symbols KORUUSDT \
        --latency-samples storage/research/latency/latency.csv.gz \
        --verify-determinism
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from infrastructure.config_scaling import (  # noqa: E402
    load_config_document,
    normalize_root_config_preapproval,
)
from simulator import (  # noqa: E402
    ProductionReplayEngine,
    ReplayConfig,
    ReplayResult,
    infer_contract_info,
    load_recorded_symbol_data,
)


def _load_contract_permissions(path: str) -> dict[str, frozenset[str]]:
    csv_path = Path(path) if path else None
    if csv_path is None or not csv_path.is_file():
        return {}
    permissions: dict[str, frozenset[str]] = {}
    with csv_path.open("r", encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            symbol = str(row.get("symbol", "") or "").strip().upper()
            if not symbol:
                continue
            raw = str(row.get("permissionSets", "") or "")
            items = frozenset(
                part.strip().upper() for part in raw.split("|") if part.strip()
            )
            permissions[symbol] = items
    return permissions


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Replay recorded data through real GLFTStrategy + OMS + RiskManager"
    )
    parser.add_argument("--dir", default="storage/research", help="Recording directory")
    parser.add_argument("--symbols", required=True, help="Comma-separated symbols")
    parser.add_argument(
        "--config",
        default=str(ROOT / "config.json"),
        help="Root config manifest or JSON path",
    )
    parser.add_argument(
        "--rpi-contracts",
        default=str(ROOT / "rpi_contracts.csv"),
        help="Optional CSV providing contract permissionSets (e.g. RPI)",
    )
    parser.add_argument(
        "--ticks",
        default="",
        help="Optional tick overrides: SYMBOL=tick,...",
    )
    parser.add_argument("--start", default="", help="Optional UTC window start")
    parser.add_argument("--end", default="", help="Optional UTC window end")
    parser.add_argument(
        "--event-clock",
        default="exchange",
        choices=("exchange", "received"),
    )
    parser.add_argument("--react", default="depth", choices=("depth", "ticker"))
    parser.add_argument("--order-latency-ms", type=float, default=5.0)
    parser.add_argument("--cancel-latency-ms", type=float, default=5.0)
    parser.add_argument("--return-latency-ms", type=float, default=5.0)
    parser.add_argument("--latency-samples", default="")
    parser.add_argument("--latency-probe", default="binance_ws_api_rtt")
    parser.add_argument("--extra-latency-ms", type=float, default=0.0)
    parser.add_argument(
        "--cancel-ahead-model",
        default="proportional",
        choices=("fraction", "proportional"),
    )
    parser.add_argument("--cancel-ahead-fraction", type=float, default=0.0)
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--no-risk-manager", action="store_true")
    parser.add_argument(
        "--verify-determinism",
        action="store_true",
        help="Run twice and fail if fills, orders, or SHA-256 digest diverge",
    )
    parser.add_argument("--json-out", default="", help="Optional JSON output path")
    parser.add_argument(
        "--scorecard",
        action="store_true",
        help="Print the unified 4-dimension trading desk scorecard",
    )
    parser.add_argument(
        "--scorecard-out",
        default="",
        help="Optional path to write chronoshft.desk_scorecard.v1 JSON",
    )
    parser.add_argument(
        "--alpha-maker",
        action="store_true",
        help="Enable pure-maker single-symbol microstructure alpha mode in replay",
    )
    parser.add_argument(
        "--alpha-entry-bps",
        type=float,
        default=None,
        help="Override alpha_maker.entry_alpha_bps when --alpha-maker is set",
    )
    parser.add_argument(
        "--alpha-cancel-bps",
        type=float,
        default=None,
        help="Override alpha_maker.cancel_adverse_alpha_bps when --alpha-maker is set",
    )
    parser.add_argument(
        "--alpha-two-sided-neutral",
        action="store_true",
        help="Keep skewed two-sided quotes in neutral regime instead of staying flat",
    )
    return parser.parse_args(argv)


def _format_markouts(markouts: dict) -> str:
    parts = []
    for horizon_ms, stats in markouts.items():
        mean = stats.get("mean_bps")
        n = stats.get("n", 0)
        if mean is None or n == 0:
            parts.append(f"{horizon_ms}ms:n/a")
            continue
        t_stat = stats.get("t_stat")
        if t_stat is None:
            parts.append(f"{horizon_ms}ms:{mean:+.2f}bps(n={n})")
        else:
            parts.append(f"{horizon_ms}ms:{mean:+.2f}bps(t={t_stat:+.1f},n={n})")
    return "  ".join(parts)


def _print_result(result: ReplayResult) -> None:
    print(f"=== Production Replay ({result.hours:.2f} h) digest={result.digest} ===")
    for symbol, stats in result.summary["symbols"].items():
        triggers = " ".join(
            f"{name}:{count}" for name, count in sorted(stats["trigger_mix"].items())
        )
        print(
            f"  {symbol}: orders={stats['order_count']} accepted={stats['accepted_count']} "
            f"filled_orders={stats['filled_order_count']} fill_rate={stats['fill_rate']:.1%} "
            f"fills={stats['fill_count']} notional={stats['notional']:,.2f} "
            f"net_pnl={stats['net_pnl']:+.4f} pos={stats['final_position']:+.6g} "
            f"triggers=[{triggers}]"
        )
        print(f"    markouts: {_format_markouts(stats['markouts'])}")
    total = result.summary["total"]
    print(
        f"  TOTAL: orders={total['order_count']} accepted={total['accepted_count']} "
        f"fill_rate={total['fill_rate']:.1%} fills={total['fill_count']} "
        f"realized={total['realized_pnl']:+.4f} unrealized={total['unrealized_pnl']:+.4f} "
        f"fee={total['commission']:.4f} net_pnl={total['net_pnl']:+.4f}"
    )
    print(f"    markouts: {_format_markouts(total['markouts'])}")


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    symbols = tuple(
        item.strip().upper() for item in args.symbols.split(",") if item.strip()
    )
    if not symbols:
        raise SystemExit("--symbols must contain at least one symbol")

    raw_config = load_config_document(args.config)
    config = normalize_root_config_preapproval(raw_config)
    if args.alpha_maker:
        glft_cfg = config.setdefault("strategy", {}).setdefault("glft", {})
        alpha_cfg = glft_cfg.setdefault("alpha", {})
        maker_cfg = dict(alpha_cfg.get("alpha_maker") or {})
        maker_cfg["enabled"] = True
        if args.alpha_entry_bps is not None:
            maker_cfg["entry_alpha_bps"] = float(args.alpha_entry_bps)
        if args.alpha_cancel_bps is not None:
            maker_cfg["cancel_adverse_alpha_bps"] = float(args.alpha_cancel_bps)
        if args.alpha_two_sided_neutral:
            maker_cfg["flat_when_neutral"] = False
        alpha_cfg["alpha_maker"] = maker_cfg
    start_ts = pd.Timestamp(args.start, tz="UTC").timestamp() if args.start else None
    end_ts = pd.Timestamp(args.end, tz="UTC").timestamp() if args.end else None
    tick_overrides = {
        sym.strip().upper(): float(tick)
        for sym, tick in (
            item.split("=", 1) for item in args.ticks.split(",") if item.strip()
        )
    }
    permissions_by_symbol = _load_contract_permissions(args.rpi_contracts)

    datasets = {}
    contracts = {}
    for symbol in symbols:
        data = load_recorded_symbol_data(
            args.dir,
            symbol,
            start_ts=start_ts,
            end_ts=end_ts,
        )
        if data.depth.empty or data.trades.empty:
            continue
        datasets[symbol] = data
        contracts[symbol] = infer_contract_info(
            symbol,
            data,
            tick_override=tick_overrides.get(symbol),
            permissions=permissions_by_symbol.get(symbol, frozenset()),
        )
    if not datasets:
        print(f"No recorded depth+trade data found in {args.dir}", file=sys.stderr)
        return 1

    replay_config = ReplayConfig(
        symbols=tuple(datasets.keys()),
        event_clock=args.event_clock,
        react_on=args.react,
        order_latency_ms=args.order_latency_ms,
        cancel_latency_ms=args.cancel_latency_ms,
        return_latency_ms=args.return_latency_ms,
        latency_samples_path=args.latency_samples,
        latency_probe=args.latency_probe,
        extra_latency_ms=args.extra_latency_ms,
        cancel_ahead_model=args.cancel_ahead_model,
        cancel_ahead_fraction=args.cancel_ahead_fraction,
        enable_risk_manager=not args.no_risk_manager,
        seed=args.seed,
        start_ts=start_ts,
        end_ts=end_ts,
    )
    engine = ProductionReplayEngine(
        config,
        replay_config,
        contracts=contracts,
    )
    result = engine.run(datasets)

    if args.verify_determinism:
        second = engine.run(datasets)
        if (
            second.digest != result.digest
            or second.fills != result.fills
            or second.orders != result.orders
        ):
            print(
                f"Determinism check FAILED: {result.digest} != {second.digest}",
                file=sys.stderr,
            )
            return 2

    _print_result(result)
    if args.scorecard or args.scorecard_out:
        scorecard = result.to_scorecard(
            label="replay",
            latency_csv_path=args.latency_samples,
        )
        if args.scorecard:
            print()
            print(scorecard.format_text())
        if args.scorecard_out:
            sc_path = Path(args.scorecard_out)
            sc_path.parent.mkdir(parents=True, exist_ok=True)
            sc_path.write_text(scorecard.to_json() + "\n", encoding="utf-8")
    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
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
                },
                indent=2,
            ),
            encoding="utf-8",
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
