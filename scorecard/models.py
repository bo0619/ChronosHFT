"""Canonical data models for the ChronosHFT 4-dimension trading desk scorecard."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

import numpy as np

SCORECARD_SCHEMA = "chronoshft.desk_scorecard.v1"
DEFAULT_MARKOUT_HORIZONS_MS = (100, 500, 1000, 5000, 10000, 30000)
DEFAULT_ATTRIBUTION_HORIZON_MS = 1000


def sanitize_json_value(value: Any) -> Any:
    """Recursively replace non-finite floats with None for strict JSON output."""
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (np.floating, np.integer)):
        py = value.item()
        if isinstance(py, float):
            return py if math.isfinite(py) else None
        return py
    if isinstance(value, Mapping):
        return {str(k): sanitize_json_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [sanitize_json_value(item) for item in value]
    return value


@dataclass(frozen=True, slots=True)
class NormalizedOrder:
    client_oid: str
    symbol: str
    strategy_id: str
    side: str
    order_type: str
    time_in_force: str
    is_post_only: bool
    is_rpi: bool
    price: float
    qty: float
    filled_qty: float
    avg_price: float
    submit_time: float | None
    accept_time: float | None
    terminal_time: float | None
    cancel_request_time: float | None
    accepted: bool
    post_only_rejected: bool
    terminal_status: str
    terminal_reason: str
    submit_to_accept_ms: float | None = None
    order_ack_rtt_ms: float | None = None
    cancel_to_venue_ms: float | None = None
    cancel_ack_rtt_ms: float | None = None
    resting_time_ms: float | None = None


@dataclass(frozen=True, slots=True)
class NormalizedFill:
    fill_id: str
    client_oid: str
    symbol: str
    strategy_id: str
    side: str
    timestamp: float
    price: float
    qty: float
    notional: float
    commission: float
    realized_pnl: float
    is_maker: bool
    is_rpi: bool = False
    fill_trigger: str = ""
    mid_at_fill: float | None = None
    best_bid_at_fill: float | None = None
    best_ask_at_fill: float | None = None
    queue_ahead_before: float | None = None
    quote_age_ms: float | None = None
    fill_return_ms: float | None = None
    markouts_bps: Mapping[int, float] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class FundingEvent:
    symbol: str
    timestamp: float
    amount: float
    income_id: str = ""


@dataclass(frozen=True, slots=True)
class LatencySample:
    metric: str
    value_ms: float
    symbol: str = ""
    strategy_id: str = ""
    timestamp: float | None = None


@dataclass(frozen=True, slots=True)
class ScorecardConfig:
    markout_horizons_ms: tuple[int, ...] = DEFAULT_MARKOUT_HORIZONS_MS
    attribution_horizon_ms: int = DEFAULT_ATTRIBUTION_HORIZON_MS
    max_markout_lag_ms: int = 5000
    max_mid_at_fill_lag_ms: int = 5000
    time_bucket_minutes: int = 60

    def __post_init__(self) -> None:
        horizons = tuple(int(h) for h in self.markout_horizons_ms)
        if not horizons or any(isinstance(h, bool) or h <= 0 for h in horizons):
            raise ValueError("markout_horizons_ms must contain positive integers")
        if len(set(horizons)) != len(horizons):
            raise ValueError("markout_horizons_ms must be unique")
        object.__setattr__(self, "markout_horizons_ms", tuple(sorted(horizons)))
        for name in (
            "attribution_horizon_ms",
            "max_markout_lag_ms",
            "max_mid_at_fill_lag_ms",
            "time_bucket_minutes",
        ):
            val = getattr(self, name)
            if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
                raise ValueError(f"{name} must be a positive integer")

    def to_dict(self) -> dict[str, Any]:
        return {
            "markout_horizons_ms": list(self.markout_horizons_ms),
            "attribution_horizon_ms": self.attribution_horizon_ms,
            "max_markout_lag_ms": self.max_markout_lag_ms,
            "max_mid_at_fill_lag_ms": self.max_mid_at_fill_lag_ms,
            "time_bucket_minutes": self.time_bucket_minutes,
        }


@dataclass(slots=True)
class ScorecardDataset:
    source_kind: str
    label: str
    run_id: str = ""
    source_digest: str = ""
    source_path: str = ""
    orders: tuple[NormalizedOrder, ...] = ()
    fills: tuple[NormalizedFill, ...] = ()
    latency_samples: tuple[LatencySample, ...] = ()
    funding_events: tuple[FundingEvent, ...] = ()
    unrealized_pnl_by_symbol: dict[str, float] = field(default_factory=dict)
    total_unrealized_pnl: float | None = None
    mid_series: dict[str, tuple[np.ndarray, np.ndarray]] = field(default_factory=dict)
    start_ts: float | None = None
    end_ts: float | None = None
    hours: float | None = None


@dataclass(slots=True)
class DeskScorecard:
    schema: str
    source: dict[str, Any]
    window: dict[str, Any]
    config: dict[str, Any]
    symbols: tuple[str, ...]
    strategies: tuple[str, ...]
    digest: str
    total: dict[str, Any]
    by_symbol: dict[str, dict[str, Any]]
    by_strategy: dict[str, dict[str, Any]]
    by_time_bucket: dict[str, dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return sanitize_json_value(
            {
                "schema": self.schema,
                "digest": self.digest,
                "source": self.source,
                "window": self.window,
                "config": self.config,
                "symbols": list(self.symbols),
                "strategies": list(self.strategies),
                "total": self.total,
                "by_symbol": self.by_symbol,
                "by_strategy": self.by_strategy,
                "by_time_bucket": self.by_time_bucket,
            }
        )

    def to_json(self, *, indent: int = 2) -> str:
        return json.dumps(
            self.to_dict(),
            indent=indent,
            sort_keys=True,
            allow_nan=False,
        )

    def format_text(self) -> str:
        return format_scorecard_text(self)


def _fmt_bps(val: float | None) -> str:
    return f"{val:+.2f}bps" if val is not None else "n/a"


def _fmt_ms(val: float | None) -> str:
    return f"{val:.2f}ms" if val is not None else "n/a"


def format_scorecard_text(scorecard: DeskScorecard) -> str:
    src = scorecard.source
    win = scorecard.window
    lines = [
        f"=== Trading Desk Scorecard [{src.get('kind')}:{src.get('label')}] "
        f"({float(win.get('hours') or 0.0):.2f}h) digest={scorecard.digest[:16]} ===",
    ]
    total = scorecard.total
    fr = total["fill_rate"]
    pnl = total["pnl_attribution"]
    mo = total["markout"]
    lat = total["latency"]

    lines.append(
        f"[Fill Rate] submitted={fr['submitted_orders']} accepted={fr['accepted_orders']} "
        f"resting={fr['resting_orders']} filled={fr['filled_orders']} "
        f"(vs_resting={fr['order_fill_rate_vs_resting']:.1%}, qty={fr['qty_fill_rate']:.1%}) "
        f"po_reject={fr['post_only_rejected_orders']} canceled={fr['canceled_orders']} "
        f"maker={fr['maker_fill_ratio']:.1%} fills={fr['fill_count']}"
    )

    h_parts = []
    for h_key, h_stats in mo["horizons"].items():
        if h_stats["n"] == 0:
            continue
        t_str = f",t={h_stats['t_stat']:+.1f}" if h_stats["t_stat"] is not None else ""
        h_parts.append(
            f"{h_key}ms:{_fmt_bps(h_stats['mean_bps'])}"
            f"(nw={_fmt_bps(h_stats['notional_weighted_mean_bps'])}{t_str},n={h_stats['n']})"
        )
    lines.append("[Markout] " + ("  ".join(h_parts) if h_parts else "no samples"))

    lines.append(
        f"[P&L Attribution @{pnl['attribution_horizon_ms']}ms cov={pnl['attribution_coverage']:.1%}] "
        f"spread={pnl['spread_capture_usdt']:+.4f}({_fmt_bps(pnl['spread_capture_bps'])}) "
        f"adv_sel={pnl['adverse_selection_usdt']:+.4f}({_fmt_bps(pnl['adverse_selection_bps'])}) "
        f"fee={pnl['fee_pnl_usdt']:+.4f}({_fmt_bps(pnl['fee_bps'])}) "
        f"funding={pnl['funding_pnl_usdt']:+.4f} "
        f"inv_res={pnl['inventory_residual_usdt']:+.4f} "
        f"=> net={pnl['total_net_pnl_usdt']:+.4f}({_fmt_bps(pnl['net_pnl_bps'])})"
    )

    if lat["metrics"]:
        lines.append("[Latency]")
        for name, stats in lat["metrics"].items():
            ratio = (
                f"{stats['tail_ratio_p99_p50']:.2f}x"
                if stats["tail_ratio_p99_p50"] is not None
                else "n/a"
            )
            lines.append(
                f"  {name:<28} n={stats['n']:<6} "
                f"p50={_fmt_ms(stats['p50_ms'])} p95={_fmt_ms(stats['p95_ms'])} "
                f"p99={_fmt_ms(stats['p99_ms'])} p99.9={_fmt_ms(stats['p999_ms'])} "
                f"max={_fmt_ms(stats['max_ms'])} p99/p50={ratio}"
            )
    else:
        lines.append("[Latency] no samples")

    if scorecard.by_symbol:
        lines.append("[By Symbol]")
        for sym, sec in scorecard.by_symbol.items():
            sfr = sec["fill_rate"]
            spnl = sec["pnl_attribution"]
            lines.append(
                f"  {sym:<12} fills={sfr['fill_count']:<5} "
                f"fr_rest={sfr['order_fill_rate_vs_resting']:.1%} "
                f"spread={_fmt_bps(spnl['spread_capture_bps'])} "
                f"adv={_fmt_bps(spnl['adverse_selection_bps'])} "
                f"net={spnl['total_net_pnl_usdt']:+.4f}"
            )
    return "\n".join(lines)


__all__ = [
    "DEFAULT_ATTRIBUTION_HORIZON_MS",
    "DEFAULT_MARKOUT_HORIZONS_MS",
    "SCORECARD_SCHEMA",
    "DeskScorecard",
    "FundingEvent",
    "LatencySample",
    "NormalizedFill",
    "NormalizedOrder",
    "ScorecardConfig",
    "ScorecardDataset",
    "format_scorecard_text",
    "sanitize_json_value",
]
