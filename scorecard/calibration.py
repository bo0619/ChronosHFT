"""Simulation vs Live/Paper scorecard calibrator and root-cause diagnostics."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .models import SCORECARD_SCHEMA, DeskScorecard, sanitize_json_value

CALIBRATION_SCHEMA = "chronoshft.simulator_calibration.v1"

_EPS = 1e-12
_ORDER_CANCEL_LATENCY_METRICS = (
    "order_submit_to_venue_ms",
    "order_ack_rtt_ms",
    "cancel_to_venue_ms",
    "cancel_ack_rtt_ms",
    "fill_return_ms",
    "market_transport_ms",
)
_LOCAL_HOTPATH_METRICS = (
    "strategy_compute_ms",
    "strategy_queue_ms",
    "gateway_processing_ms",
    "callback_age_ms",
)
_SEVERITY_RANK = {"error": 0, "warn": 1, "info": 2}


def _opt_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _float_or(value: Any, default: float = 0.0) -> float:
    parsed = _opt_float(value)
    return parsed if parsed is not None else default


def _int_or(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _diff_entry(sim_val: Any, actual_val: Any) -> dict[str, Any]:
    s = _opt_float(sim_val)
    a = _opt_float(actual_val)
    if s is None or a is None:
        return {
            "sim": s,
            "actual": a,
            "delta": None,
            "ratio": None,
            "rel_error": None,
        }
    delta = s - a
    if abs(a) > _EPS:
        ratio: float | None = s / a
        rel_error: float | None = delta / a
    else:
        ratio = None
        rel_error = None
    return {
        "sim": s,
        "actual": a,
        "delta": delta,
        "ratio": ratio,
        "rel_error": rel_error,
    }


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"Non-finite JSON constant not allowed: {value}")


def load_scorecard_json(path: str | Path) -> dict[str, Any]:
    """Load and validate a ``chronoshft.desk_scorecard.v1`` JSON document."""
    file_path = Path(path)
    if not file_path.is_file():
        raise FileNotFoundError(f"Scorecard JSON not found: {file_path}")
    doc = json.loads(
        file_path.read_text(encoding="utf-8"),
        parse_constant=_reject_json_constant,
    )
    if not isinstance(doc, dict):
        raise ValueError(f"Scorecard JSON must be an object: {file_path}")
    if doc.get("schema") != SCORECARD_SCHEMA:
        raise ValueError(
            f"Unsupported scorecard schema {doc.get('schema')!r}; "
            f"expected {SCORECARD_SCHEMA!r}"
        )
    return doc


def _as_scorecard_dict(value: DeskScorecard | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(value, DeskScorecard):
        return value.to_dict()
    if isinstance(value, Mapping):
        if value.get("schema") != SCORECARD_SCHEMA:
            raise ValueError(
                f"Unsupported scorecard schema {value.get('schema')!r}; "
                f"expected {SCORECARD_SCHEMA!r}"
            )
        return dict(value)
    raise TypeError("Expected DeskScorecard or validated scorecard dict")


@dataclass(frozen=True, slots=True)
class CalibrationThresholds:
    min_actual_fills: int = 10
    min_sim_fills: int = 10
    min_actual_orders: int = 20
    min_window_overlap_ratio: float = 0.80
    max_fill_rate_abs_gap: float = 0.10
    max_fill_rate_rel_gap: float = 0.30
    max_post_only_reject_gap: float = 0.05
    max_markout_bias_bps: float = 1.0
    min_markout_significance_t: float = 1.96
    max_latency_p50_gap_ms: float = 5.0
    max_latency_p99_gap_ms: float = 25.0
    max_unmodeled_local_p99_ms: float = 5.0
    max_fee_gap_bps: float = 0.25
    max_funding_gap_bps: float = 0.25
    max_spread_capture_gap_bps: float = 1.0
    max_net_edge_gap_bps: float = 1.5

    def __post_init__(self) -> None:
        for name in ("min_actual_fills", "min_sim_fills", "min_actual_orders"):
            val = getattr(self, name)
            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                raise ValueError(f"{name} must be a non-negative integer")
        for name in (
            "min_window_overlap_ratio",
            "max_fill_rate_abs_gap",
            "max_fill_rate_rel_gap",
            "max_post_only_reject_gap",
            "max_markout_bias_bps",
            "min_markout_significance_t",
            "max_latency_p50_gap_ms",
            "max_latency_p99_gap_ms",
            "max_unmodeled_local_p99_ms",
            "max_fee_gap_bps",
            "max_funding_gap_bps",
            "max_spread_capture_gap_bps",
            "max_net_edge_gap_bps",
        ):
            val = float(getattr(self, name))
            if not math.isfinite(val) or val < 0.0:
                raise ValueError(f"{name} must be finite and non-negative")
            object.__setattr__(self, name, val)
        if self.min_window_overlap_ratio > 1.0:
            raise ValueError("min_window_overlap_ratio must be <= 1.0")

    def to_dict(self) -> dict[str, Any]:
        return {
            "min_actual_fills": self.min_actual_fills,
            "min_sim_fills": self.min_sim_fills,
            "min_actual_orders": self.min_actual_orders,
            "min_window_overlap_ratio": self.min_window_overlap_ratio,
            "max_fill_rate_abs_gap": self.max_fill_rate_abs_gap,
            "max_fill_rate_rel_gap": self.max_fill_rate_rel_gap,
            "max_post_only_reject_gap": self.max_post_only_reject_gap,
            "max_markout_bias_bps": self.max_markout_bias_bps,
            "min_markout_significance_t": self.min_markout_significance_t,
            "max_latency_p50_gap_ms": self.max_latency_p50_gap_ms,
            "max_latency_p99_gap_ms": self.max_latency_p99_gap_ms,
            "max_unmodeled_local_p99_ms": self.max_unmodeled_local_p99_ms,
            "max_fee_gap_bps": self.max_fee_gap_bps,
            "max_funding_gap_bps": self.max_funding_gap_bps,
            "max_spread_capture_gap_bps": self.max_spread_capture_gap_bps,
            "max_net_edge_gap_bps": self.max_net_edge_gap_bps,
        }


@dataclass(frozen=True, slots=True)
class DiagnosticFinding:
    code: str
    severity: str
    dimension: str
    scope: str
    summary: str
    evidence: dict[str, Any]
    suggested_action: str

    def to_dict(self) -> dict[str, Any]:
        return sanitize_json_value(
            {
                "code": self.code,
                "severity": self.severity,
                "dimension": self.dimension,
                "scope": self.scope,
                "summary": self.summary,
                "evidence": self.evidence,
                "suggested_action": self.suggested_action,
            }
        )


@dataclass(slots=True)
class CalibrationReport:
    schema: str
    digest: str
    simulated_source: dict[str, Any]
    actual_source: dict[str, Any]
    window_alignment: dict[str, Any]
    symbol_alignment: dict[str, Any]
    thresholds: dict[str, Any]
    trust_summary: dict[str, Any]
    total: dict[str, Any]
    by_symbol: dict[str, dict[str, Any]]
    by_strategy: dict[str, dict[str, Any]]
    by_time_bucket: dict[str, dict[str, Any]]
    diagnostics: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return sanitize_json_value(
            {
                "schema": self.schema,
                "digest": self.digest,
                "simulated_source": self.simulated_source,
                "actual_source": self.actual_source,
                "window_alignment": self.window_alignment,
                "symbol_alignment": self.symbol_alignment,
                "thresholds": self.thresholds,
                "trust_summary": self.trust_summary,
                "total": self.total,
                "by_symbol": self.by_symbol,
                "by_strategy": self.by_strategy,
                "by_time_bucket": self.by_time_bucket,
                "diagnostics": list(self.diagnostics),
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
        return format_calibration_text(self)


def _compare_window(
    sim_win: Mapping[str, Any],
    actual_win: Mapping[str, Any],
    thresholds: CalibrationThresholds,
) -> tuple[dict[str, Any], list[DiagnosticFinding]]:
    sim_start = _opt_float(sim_win.get("start_ts"))
    sim_end = _opt_float(sim_win.get("end_ts"))
    act_start = _opt_float(actual_win.get("start_ts"))
    act_end = _opt_float(actual_win.get("end_ts"))
    sim_hours = _float_or(sim_win.get("hours"), 0.0)
    act_hours = _float_or(actual_win.get("hours"), 0.0)

    overlap_hours: float | None = None
    overlap_ratio: float | None = None
    aligned: bool | None = None
    findings: list[DiagnosticFinding] = []

    if (
        sim_start is not None
        and sim_end is not None
        and act_start is not None
        and act_end is not None
    ):
        overlap_s = max(0.0, min(sim_end, act_end) - max(sim_start, act_start))
        overlap_hours = overlap_s / 3600.0
        max_span_s = max(sim_end - sim_start, act_end - act_start, 0.0)
        if max_span_s > _EPS:
            overlap_ratio = overlap_s / max_span_s
        elif abs(sim_start - act_start) <= _EPS:
            overlap_ratio = 1.0
        else:
            overlap_ratio = 0.0
        aligned = overlap_ratio >= thresholds.min_window_overlap_ratio
        if not aligned:
            findings.append(
                DiagnosticFinding(
                    code="WINDOW_MISMATCH",
                    severity="warn",
                    dimension="window",
                    scope="total",
                    summary=(
                        f"Window overlap is {overlap_ratio:.1%}, below threshold "
                        f"{thresholds.min_window_overlap_ratio:.1%}"
                    ),
                    evidence={
                        "overlap_hours": overlap_hours,
                        "overlap_ratio": overlap_ratio,
                        "sim_hours": sim_hours,
                        "actual_hours": act_hours,
                    },
                    suggested_action=(
                        "Replay the exact same UTC start/end recording window as the actual run."
                    ),
                )
            )

    return (
        {
            "sim_start_ts": sim_start,
            "sim_end_ts": sim_end,
            "sim_hours": sim_hours,
            "actual_start_ts": act_start,
            "actual_end_ts": act_end,
            "actual_hours": act_hours,
            "overlap_hours": overlap_hours,
            "overlap_ratio": overlap_ratio,
            "aligned": aligned,
        },
        findings,
    )


def _compare_fill_rate(
    sim_fr: Mapping[str, Any],
    act_fr: Mapping[str, Any],
) -> dict[str, Any]:
    fields = (
        "submitted_orders",
        "accepted_orders",
        "resting_orders",
        "filled_orders",
        "fill_count",
        "fills_per_hour",
        "order_fill_rate_vs_resting",
        "order_fill_rate_vs_accepted",
        "qty_fill_rate",
        "post_only_reject_rate",
        "cancel_to_fill_ratio",
        "maker_fill_ratio",
    )
    out: dict[str, Any] = {
        key: _diff_entry(sim_fr.get(key), act_fr.get(key)) for key in fields
    }
    sim_rest = sim_fr.get("resting_time_ms") or {}
    act_rest = act_fr.get("resting_time_ms") or {}
    out["resting_time_p50_ms"] = _diff_entry(
        sim_rest.get("p50_ms") if isinstance(sim_rest, Mapping) else None,
        act_rest.get("p50_ms") if isinstance(act_rest, Mapping) else None,
    )
    sim_sides = sim_fr.get("by_side") or {}
    act_sides = act_fr.get("by_side") or {}
    by_side: dict[str, dict[str, Any]] = {}
    for side in ("BUY", "SELL"):
        ss = sim_sides.get(side) if isinstance(sim_sides, Mapping) else {}
        ac = act_sides.get(side) if isinstance(act_sides, Mapping) else {}
        ss = ss if isinstance(ss, Mapping) else {}
        ac = ac if isinstance(ac, Mapping) else {}
        by_side[side] = {
            "order_fill_rate_vs_resting": _diff_entry(
                ss.get("order_fill_rate_vs_resting"),
                ac.get("order_fill_rate_vs_resting"),
            ),
            "qty_fill_rate": _diff_entry(ss.get("qty_fill_rate"), ac.get("qty_fill_rate")),
            "fill_count": _diff_entry(ss.get("fill_count"), ac.get("fill_count")),
        }
    out["by_side"] = by_side
    return out


def _welch_t(
    sim_mean: float,
    sim_std: float | None,
    sim_n: int,
    act_mean: float,
    act_std: float | None,
    act_n: int,
) -> float | None:
    if sim_n < 2 or act_n < 2 or sim_std is None or act_std is None:
        return None
    var_sum = (sim_std * sim_std) / sim_n + (act_std * act_std) / act_n
    if var_sum <= 0.0:
        return None
    return (sim_mean - act_mean) / math.sqrt(var_sum)


def _compare_markout(
    sim_mo: Mapping[str, Any],
    act_mo: Mapping[str, Any],
    thresholds: CalibrationThresholds,
) -> dict[str, Any]:
    sim_h = sim_mo.get("horizons") or {}
    act_h = act_mo.get("horizons") or {}
    common_keys = sorted(
        (
            int(k)
            for k in (set(sim_h.keys()) & set(act_h.keys()))
            if _int_or(sim_h[k].get("n"), 0) > 0 and _int_or(act_h[k].get("n"), 0) > 0
        )
    )
    horizons_out: dict[str, dict[str, Any]] = {}
    deltas: list[float] = []
    worst_horizon: int | None = None
    max_abs_bias: float | None = None

    for h in common_keys:
        key = str(h)
        s = sim_h[key]
        a = act_h[key]
        sim_n = _int_or(s.get("n"), 0)
        act_n = _int_or(a.get("n"), 0)
        sim_mean = _float_or(s.get("mean_bps"), 0.0)
        act_mean = _float_or(a.get("mean_bps"), 0.0)
        delta_mean = sim_mean - act_mean
        sim_nw = _opt_float(s.get("notional_weighted_mean_bps"))
        act_nw = _opt_float(a.get("notional_weighted_mean_bps"))
        sim_net = _opt_float(s.get("net_mean_bps"))
        act_net = _opt_float(a.get("net_mean_bps"))
        welch = _welch_t(
            sim_mean,
            _opt_float(s.get("std_bps")),
            sim_n,
            act_mean,
            _opt_float(a.get("std_bps")),
            act_n,
        )
        exceeds = abs(delta_mean) > thresholds.max_markout_bias_bps
        significant = (
            welch is not None and abs(welch) >= thresholds.min_markout_significance_t
        )
        horizons_out[key] = {
            "sim_n": sim_n,
            "actual_n": act_n,
            "sim_mean_bps": sim_mean,
            "actual_mean_bps": act_mean,
            "delta_mean_bps": delta_mean,
            "sim_nw_mean_bps": sim_nw,
            "actual_nw_mean_bps": act_nw,
            "delta_nw_mean_bps": (
                sim_nw - act_nw if sim_nw is not None and act_nw is not None else None
            ),
            "sim_net_mean_bps": sim_net,
            "actual_net_mean_bps": act_net,
            "delta_net_mean_bps": (
                sim_net - act_net if sim_net is not None and act_net is not None else None
            ),
            "welch_t_stat": welch,
            "exceeds_tolerance": exceeds,
            "statistically_significant": significant,
        }
        deltas.append(delta_mean)
        abs_d = abs(delta_mean)
        if max_abs_bias is None or abs_d > max_abs_bias:
            max_abs_bias = abs_d
            worst_horizon = h

    if deltas:
        rmse = math.sqrt(sum(d * d for d in deltas) / len(deltas))
        mae = sum(abs(d) for d in deltas) / len(deltas)
        mean_bias = sum(deltas) / len(deltas)
    else:
        rmse = None
        mae = None
        mean_bias = None

    sim_by_side = sim_mo.get("by_side") or {}
    act_by_side = act_mo.get("by_side") or {}
    by_side_out: dict[str, dict[str, dict[str, Any]]] = {}
    for side in ("BUY", "SELL"):
        s_side = sim_by_side.get(side) if isinstance(sim_by_side, Mapping) else {}
        a_side = act_by_side.get(side) if isinstance(act_by_side, Mapping) else {}
        s_side = s_side if isinstance(s_side, Mapping) else {}
        a_side = a_side if isinstance(a_side, Mapping) else {}
        side_h: dict[str, dict[str, Any]] = {}
        for h in common_keys:
            k = str(h)
            sd = s_side.get(k) or {}
            ad = a_side.get(k) or {}
            side_h[k] = _diff_entry(sd.get("mean_bps"), ad.get("mean_bps"))
        by_side_out[side] = side_h

    sim_curve = sim_mo.get("curve_summary") or {}
    act_curve = act_mo.get("curve_summary") or {}
    return {
        "common_horizons_ms": common_keys,
        "horizons": horizons_out,
        "rmse_bps": rmse,
        "mae_bps": mae,
        "mean_bias_bps": mean_bias,
        "max_abs_bias_bps": max_abs_bias,
        "worst_horizon_ms": worst_horizon,
        "sim_turns_negative_at_ms": sim_curve.get("turns_negative_at_ms"),
        "actual_turns_negative_at_ms": act_curve.get("turns_negative_at_ms"),
        "by_side": by_side_out,
    }


def _compare_latency(
    sim_lat: Mapping[str, Any],
    act_lat: Mapping[str, Any],
) -> dict[str, Any]:
    sim_m = sim_lat.get("metrics") or {}
    act_m = act_lat.get("metrics") or {}
    sim_keys = set(sim_m.keys())
    act_keys = set(act_m.keys())

    common: dict[str, dict[str, Any]] = {}
    for name in sorted(sim_keys & act_keys):
        s = sim_m[name]
        a = act_m[name]
        p50 = _diff_entry(s.get("p50_ms"), a.get("p50_ms"))
        p99 = _diff_entry(s.get("p99_ms"), a.get("p99_ms"))
        common[name] = {
            "sim_n": _int_or(s.get("n"), 0),
            "actual_n": _int_or(a.get("n"), 0),
            "sim_p50_ms": p50["sim"],
            "actual_p50_ms": p50["actual"],
            "delta_p50_ms": p50["delta"],
            "ratio_p50": p50["ratio"],
            "sim_p99_ms": p99["sim"],
            "actual_p99_ms": p99["actual"],
            "delta_p99_ms": p99["delta"],
            "ratio_p99": p99["ratio"],
            "sim_tail_ratio": _opt_float(s.get("tail_ratio_p99_p50")),
            "actual_tail_ratio": _opt_float(a.get("tail_ratio_p99_p50")),
        }

    def _only_summary(source: Mapping[str, Any], keys: set[str]) -> dict[str, dict[str, Any]]:
        return {
            name: {
                "n": _int_or(source[name].get("n"), 0),
                "p50_ms": _opt_float(source[name].get("p50_ms")),
                "p99_ms": _opt_float(source[name].get("p99_ms")),
                "max_ms": _opt_float(source[name].get("max_ms")),
            }
            for name in sorted(keys)
        }

    return {
        "metrics": common,
        "sim_only_metrics": _only_summary(sim_m, sim_keys - act_keys),
        "actual_only_metrics": _only_summary(act_m, act_keys - sim_keys),
    }


def _compare_pnl_attribution(
    sim_pnl: Mapping[str, Any],
    act_pnl: Mapping[str, Any],
) -> dict[str, Any]:
    sim_h = _int_or(sim_pnl.get("attribution_horizon_ms"), 0)
    act_h = _int_or(act_pnl.get("attribution_horizon_ms"), 0)
    layers_bps = (
        "spread_capture_bps",
        "adverse_selection_bps",
        "gross_markout_bps",
        "fee_bps",
        "funding_bps",
        "inventory_residual_bps",
        "net_pnl_bps",
    )
    layers_usdt = (
        "spread_capture_usdt",
        "adverse_selection_usdt",
        "gross_markout_pnl_usdt",
        "fee_pnl_usdt",
        "funding_pnl_usdt",
        "inventory_residual_usdt",
        "total_net_pnl_usdt",
    )
    return {
        "sim_attribution_horizon_ms": sim_h,
        "actual_attribution_horizon_ms": act_h,
        "horizon_matched": sim_h == act_h,
        "bps": {k: _diff_entry(sim_pnl.get(k), act_pnl.get(k)) for k in layers_bps},
        "usdt": {k: _diff_entry(sim_pnl.get(k), act_pnl.get(k)) for k in layers_usdt},
        "attribution_coverage": _diff_entry(
            sim_pnl.get("attribution_coverage"),
            act_pnl.get("attribution_coverage"),
        ),
    }


def _evaluate_scope(
    scope: str,
    sim_slice: Mapping[str, Any],
    act_slice: Mapping[str, Any],
    thresholds: CalibrationThresholds,
) -> dict[str, Any]:
    sim_fr = sim_slice.get("fill_rate") or {}
    act_fr = act_slice.get("fill_rate") or {}
    sim_mo = sim_slice.get("markout") or {}
    act_mo = act_slice.get("markout") or {}
    sim_lat = sim_slice.get("latency") or {}
    act_lat = act_slice.get("latency") or {}
    sim_pnl = sim_slice.get("pnl_attribution") or {}
    act_pnl = act_slice.get("pnl_attribution") or {}

    fill_cmp = _compare_fill_rate(sim_fr, act_fr)
    mo_cmp = _compare_markout(sim_mo, act_mo, thresholds)
    lat_cmp = _compare_latency(sim_lat, act_lat)
    pnl_cmp = _compare_pnl_attribution(sim_pnl, act_pnl)

    sim_fills = _int_or(sim_fr.get("fill_count"), 0)
    act_fills = _int_or(act_fr.get("fill_count"), 0)
    act_orders = _int_or(act_fr.get("submitted_orders"), 0)

    findings: list[DiagnosticFinding] = []
    sufficient = (
        act_fills >= thresholds.min_actual_fills
        and sim_fills >= thresholds.min_sim_fills
        and act_orders >= thresholds.min_actual_orders
    )

    if not sufficient:
        findings.append(
            DiagnosticFinding(
                code="INSUFFICIENT_SAMPLE_SIZE",
                severity="info",
                dimension="fill_rate",
                scope=scope,
                summary=(
                    f"Insufficient samples (sim_fills={sim_fills}, "
                    f"actual_fills={act_fills}, actual_orders={act_orders})"
                ),
                evidence={
                    "sim_fills": sim_fills,
                    "actual_fills": act_fills,
                    "actual_orders": act_orders,
                    "min_sim_fills": thresholds.min_sim_fills,
                    "min_actual_fills": thresholds.min_actual_fills,
                    "min_actual_orders": thresholds.min_actual_orders,
                },
                suggested_action="Collect more overlapping fills and orders before trusting calibration.",
            )
        )
        status = "INSUFFICIENT_DATA"
    else:
        # 1. Queue / fill-rate realism.
        fr_entry = fill_cmp["order_fill_rate_vs_resting"]
        fr_delta = _opt_float(fr_entry["delta"])
        fr_rel = _opt_float(fr_entry["rel_error"])
        if fr_delta is not None:
            if fr_delta > thresholds.max_fill_rate_abs_gap or (
                fr_rel is not None
                and fr_rel > thresholds.max_fill_rate_rel_gap
                and fr_delta > 0.02
            ):
                findings.append(
                    DiagnosticFinding(
                        code="SIM_OPTIMISTIC_QUEUE_MODEL",
                        severity="error",
                        dimension="fill_rate",
                        scope=scope,
                        summary=(
                            f"Simulated resting fill rate exceeds actual by "
                            f"{fr_delta:+.1%} (sim={fr_entry['sim']:.1%}, "
                            f"actual={fr_entry['actual']:.1%})"
                        ),
                        evidence=dict(fr_entry),
                        suggested_action=(
                            "Lower cancel_ahead_fraction, verify strict queue insertion at level tail, "
                            "and disable optimistic cross_fills if live fills lag."
                        ),
                    )
                )
            elif fr_delta < -thresholds.max_fill_rate_abs_gap or (
                fr_rel is not None
                and fr_rel < -thresholds.max_fill_rate_rel_gap
                and fr_delta < -0.02
            ):
                findings.append(
                    DiagnosticFinding(
                        code="SIM_PESSIMISTIC_QUEUE_MODEL",
                        severity="error",
                        dimension="fill_rate",
                        scope=scope,
                        summary=(
                            f"Simulated resting fill rate trails actual by "
                            f"{fr_delta:+.1%} (sim={fr_entry['sim']:.1%}, "
                            f"actual={fr_entry['actual']:.1%})"
                        ),
                        evidence=dict(fr_entry),
                        suggested_action=(
                            "Inspect cancel-ahead depletion model and ensure hidden/mid-book fills "
                            "and trade aggregation match the venue feed."
                        ),
                    )
                )

        # 2. Markout curve / adverse selection.
        exceeding = [
            (int(h_key), stats)
            for h_key, stats in mo_cmp["horizons"].items()
            if stats["exceeds_tolerance"]
        ]
        target_mo: tuple[int, dict[str, Any]] | None = None
        if exceeding:
            target_mo = max(exceeding, key=lambda item: abs(item[1]["delta_mean_bps"]))
        elif (
            mo_cmp["actual_turns_negative_at_ms"] is not None
            and mo_cmp["sim_turns_negative_at_ms"] is None
            and (mo_cmp["mean_bias_bps"] or 0.0) > thresholds.max_markout_bias_bps
            and mo_cmp["worst_horizon_ms"] is not None
        ):
            wh = mo_cmp["worst_horizon_ms"]
            target_mo = (wh, mo_cmp["horizons"][str(wh)])

        if target_mo is not None:
            h_ms, h_stats = target_mo
            delta_mo = float(h_stats["delta_mean_bps"])
            welch = _opt_float(h_stats["welch_t_stat"])
            is_severe = (
                bool(h_stats["statistically_significant"])
                or welch is None
                or abs(delta_mo) > 2.0 * thresholds.max_markout_bias_bps
            )
            severity = "error" if is_severe else "warn"
            if delta_mo > 0.0:
                findings.append(
                    DiagnosticFinding(
                        code="SIM_UNDERESTIMATED_ADVERSE_SELECTION",
                        severity=severity,
                        dimension="markout",
                        scope=scope,
                        summary=(
                            f"Simulated {h_ms}ms markout is {delta_mo:+.2f}bps higher than actual "
                            f"(sim={h_stats['sim_mean_bps']:+.2f}bps, "
                            f"actual={h_stats['actual_mean_bps']:+.2f}bps)"
                        ),
                        evidence={"horizon_ms": h_ms, **h_stats},
                        suggested_action=(
                            "Increase cancel/order latency toward empirical p95/p99, add venue "
                            "market-impact awareness, and replay on exchange_ts with realistic feed lag."
                        ),
                    )
                )
            else:
                findings.append(
                    DiagnosticFinding(
                        code="SIM_OVERESTIMATED_ADVERSE_SELECTION",
                        severity=severity,
                        dimension="markout",
                        scope=scope,
                        summary=(
                            f"Simulated {h_ms}ms markout is {delta_mo:+.2f}bps lower than actual "
                            f"(sim={h_stats['sim_mean_bps']:+.2f}bps, "
                            f"actual={h_stats['actual_mean_bps']:+.2f}bps)"
                        ),
                        evidence={"horizon_ms": h_ms, **h_stats},
                        suggested_action=(
                            "Check whether simulated feed delay or stale trade alignment over-penalizes "
                            "passive fills compared with actual execution."
                        ),
                    )
                )

        # 3. Order/cancel latency, post-only rejections, and tail jitter.
        po_entry = fill_cmp["post_only_reject_rate"]
        po_act_minus_sim = (
            float(po_entry["actual"]) - float(po_entry["sim"])
            if po_entry["actual"] is not None and po_entry["sim"] is not None
            else None
        )
        p50_breaches = {
            name: lat_cmp["metrics"][name]
            for name in _ORDER_CANCEL_LATENCY_METRICS
            if name in lat_cmp["metrics"]
            and lat_cmp["metrics"][name]["actual_p50_ms"] is not None
            and lat_cmp["metrics"][name]["sim_p50_ms"] is not None
            and (
                float(lat_cmp["metrics"][name]["actual_p50_ms"])
                - float(lat_cmp["metrics"][name]["sim_p50_ms"])
                > thresholds.max_latency_p50_gap_ms
            )
        }
        if (
            po_act_minus_sim is not None
            and po_act_minus_sim > thresholds.max_post_only_reject_gap
        ) or p50_breaches:
            findings.append(
                DiagnosticFinding(
                    code="SIM_UNDERESTIMATED_ORDER_LATENCY",
                    severity="error",
                    dimension="latency",
                    scope=scope,
                    summary="Actual order/cancel latency or post-only reject rate exceeds simulator.",
                    evidence={
                        "post_only_reject_actual_minus_sim": po_act_minus_sim,
                        "p50_breach_metrics": p50_breaches,
                    },
                    suggested_action=(
                        "Sample order/cancel/return latency from fresh measure_latency.py CSVs "
                        "and increase extra_latency_ms to match venue ack overhead."
                    ),
                )
            )

        p99_breaches = {
            name: stats
            for name, stats in lat_cmp["metrics"].items()
            if stats["actual_p99_ms"] is not None
            and stats["sim_p99_ms"] is not None
            and (
                float(stats["actual_p99_ms"]) - float(stats["sim_p99_ms"])
                > thresholds.max_latency_p99_gap_ms
            )
        }
        if p99_breaches:
            max_tail_gap = max(
                float(s["actual_p99_ms"]) - float(s["sim_p99_ms"])
                for s in p99_breaches.values()
            )
            tail_sev = (
                "error"
                if max_tail_gap > 2.0 * thresholds.max_latency_p99_gap_ms
                else "warn"
            )
            findings.append(
                DiagnosticFinding(
                    code="SIM_MISSING_TAIL_LATENCY",
                    severity=tail_sev,
                    dimension="latency",
                    scope=scope,
                    summary=f"Actual p99 latency exceeds simulated p99 by up to {max_tail_gap:.2f}ms.",
                    evidence={"p99_breach_metrics": p99_breaches},
                    suggested_action=(
                        "Replace fixed mean latency with full empirical latency distribution "
                        "sampling to capture tail stalls."
                    ),
                )
            )

        unmodeled_local = {
            name: lat_cmp["actual_only_metrics"][name]
            for name in _LOCAL_HOTPATH_METRICS
            if name in lat_cmp["actual_only_metrics"]
            and (lat_cmp["actual_only_metrics"][name]["p99_ms"] or 0.0)
            > thresholds.max_unmodeled_local_p99_ms
        }
        if unmodeled_local:
            findings.append(
                DiagnosticFinding(
                    code="UNMODELED_LOCAL_HOTPATH_LATENCY",
                    severity="warn",
                    dimension="latency",
                    scope=scope,
                    summary="Actual run recorded local compute/queue p99 latency not present in simulator.",
                    evidence={"local_metrics": unmodeled_local},
                    suggested_action=(
                        "Fold local processing jitter into simulator extra_latency_ms and "
                        "profile hot-path tail stalls."
                    ),
                )
            )

        # 4. P&L attribution layers.
        fee_gap = _opt_float(pnl_cmp["bps"]["fee_bps"]["delta"])
        if fee_gap is not None and abs(fee_gap) > thresholds.max_fee_gap_bps:
            findings.append(
                DiagnosticFinding(
                    code="SIM_FEE_MODEL_MISMATCH",
                    severity="error",
                    dimension="pnl_attribution",
                    scope=scope,
                    summary=(
                        f"Fee/rebate gap is {fee_gap:+.2f}bps "
                        f"(sim={pnl_cmp['bps']['fee_bps']['sim']:+.2f}bps, "
                        f"actual={pnl_cmp['bps']['fee_bps']['actual']:+.2f}bps)"
                    ),
                    evidence=dict(pnl_cmp["bps"]["fee_bps"]),
                    suggested_action=(
                        "Align paper_trade maker_fee, taker_fee, and rpi_commission_rates "
                        "with actual exchange fee tier."
                    ),
                )
            )

        funding_gap = _opt_float(pnl_cmp["bps"]["funding_bps"]["delta"])
        actual_funding = _float_or(pnl_cmp["usdt"]["funding_pnl_usdt"]["actual"], 0.0)
        if (
            funding_gap is not None
            and abs(funding_gap) > thresholds.max_funding_gap_bps
            and abs(actual_funding) > _EPS
        ):
            findings.append(
                DiagnosticFinding(
                    code="SIM_MISSING_FUNDING_COST",
                    severity="warn",
                    dimension="pnl_attribution",
                    scope=scope,
                    summary=(
                        f"Funding P&L gap is {funding_gap:+.2f}bps "
                        f"(actual_funding={actual_funding:+.4f} USDT)"
                    ),
                    evidence={
                        "bps": dict(pnl_cmp["bps"]["funding_bps"]),
                        "usdt": dict(pnl_cmp["usdt"]["funding_pnl_usdt"]),
                    },
                    suggested_action=(
                        "Include recorded funding rates/cash flows in replay venue accounting "
                        "for multi-hour evaluations."
                    ),
                )
            )

        spread_gap = _opt_float(pnl_cmp["bps"]["spread_capture_bps"]["delta"])
        if spread_gap is not None and abs(spread_gap) > thresholds.max_spread_capture_gap_bps:
            spread_sev = (
                "error"
                if abs(spread_gap) > 2.0 * thresholds.max_spread_capture_gap_bps
                else "warn"
            )
            findings.append(
                DiagnosticFinding(
                    code="SIM_SPREAD_CAPTURE_GAP",
                    severity=spread_sev,
                    dimension="pnl_attribution",
                    scope=scope,
                    summary=(
                        f"Spread capture gap is {spread_gap:+.2f}bps "
                        f"(sim={pnl_cmp['bps']['spread_capture_bps']['sim']:+.2f}bps, "
                        f"actual={pnl_cmp['bps']['spread_capture_bps']['actual']:+.2f}bps)"
                    ),
                    evidence=dict(pnl_cmp["bps"]["spread_capture_bps"]),
                    suggested_action=(
                        "Verify simulated tick_size rounding, mid_at_fill timestamp alignment, "
                        "and quote pricing parity with production config."
                    ),
                )
            )

        severities = {f.severity for f in findings}
        if "error" in severities:
            status = "DIVERGENT"
        elif "warn" in severities:
            status = "NEEDS_CALIBRATION"
        else:
            status = "TRUSTED"

    return {
        "scope": scope,
        "status": status,
        "sample_counts": {
            "sim_fills": sim_fills,
            "actual_fills": act_fills,
            "actual_orders": act_orders,
        },
        "fill_rate": fill_cmp,
        "markout": mo_cmp,
        "latency": lat_cmp,
        "pnl_attribution": pnl_cmp,
        "diagnostics": [f.to_dict() for f in findings],
    }


def calibrate_scorecards(
    simulated: DeskScorecard | Mapping[str, Any],
    actual: DeskScorecard | Mapping[str, Any],
    thresholds: CalibrationThresholds | None = None,
) -> CalibrationReport:
    """Compare simulated and actual desk scorecards and emit trust/gap diagnostics."""
    sim_doc = _as_scorecard_dict(simulated)
    act_doc = _as_scorecard_dict(actual)
    thr = thresholds or CalibrationThresholds()

    window_alignment, window_findings = _compare_window(
        sim_doc.get("window") or {},
        act_doc.get("window") or {},
        thr,
    )

    sim_symbols = set(str(s).upper() for s in (sim_doc.get("symbols") or ()))
    act_symbols = set(str(s).upper() for s in (act_doc.get("symbols") or ()))
    common_symbols = tuple(sorted(sim_symbols & act_symbols))
    sim_only_symbols = tuple(sorted(sim_symbols - act_symbols))
    actual_only_symbols = tuple(sorted(act_symbols - sim_symbols))
    symbol_alignment = {
        "common_symbols": list(common_symbols),
        "sim_only_symbols": list(sim_only_symbols),
        "actual_only_symbols": list(actual_only_symbols),
    }

    total_eval = _evaluate_scope(
        "total",
        sim_doc.get("total") or {},
        act_doc.get("total") or {},
        thr,
    )

    sim_by_sym = sim_doc.get("by_symbol") or {}
    act_by_sym = act_doc.get("by_symbol") or {}
    by_symbol = {
        sym: _evaluate_scope(sym, sim_by_sym.get(sym) or {}, act_by_sym.get(sym) or {}, thr)
        for sym in common_symbols
    }

    sim_by_strat = sim_doc.get("by_strategy") or {}
    act_by_strat = act_doc.get("by_strategy") or {}
    common_strats = sorted(set(sim_by_strat.keys()) & set(act_by_strat.keys()))
    by_strategy = {
        strat: _evaluate_scope(
            f"strategy:{strat}",
            sim_by_strat[strat],
            act_by_strat[strat],
            thr,
        )
        for strat in common_strats
    }

    sim_by_bucket = sim_doc.get("by_time_bucket") or {}
    act_by_bucket = act_doc.get("by_time_bucket") or {}
    common_buckets = sorted(set(sim_by_bucket.keys()) & set(act_by_bucket.keys()))
    by_time_bucket = {
        bucket: {
            "fill_rate": _compare_fill_rate(
                (sim_by_bucket[bucket].get("fill_rate") or {}),
                (act_by_bucket[bucket].get("fill_rate") or {}),
            ),
            "markout": _compare_markout(
                (sim_by_bucket[bucket].get("markout") or {}),
                (act_by_bucket[bucket].get("markout") or {}),
                thr,
            ),
            "pnl_attribution": _compare_pnl_attribution(
                (sim_by_bucket[bucket].get("pnl_attribution") or {}),
                (act_by_bucket[bucket].get("pnl_attribution") or {}),
            ),
        }
        for bucket in common_buckets
    }

    trusted_symbols = [s for s, v in by_symbol.items() if v["status"] == "TRUSTED"]
    needs_cal_symbols = [
        s for s, v in by_symbol.items() if v["status"] == "NEEDS_CALIBRATION"
    ]
    divergent_symbols = [s for s, v in by_symbol.items() if v["status"] == "DIVERGENT"]
    insufficient_symbols = [
        s for s, v in by_symbol.items() if v["status"] == "INSUFFICIENT_DATA"
    ]
    trusted_ratio = (
        len(trusted_symbols) / len(common_symbols) if common_symbols else 0.0
    )

    if total_eval["status"] == "DIVERGENT" or divergent_symbols:
        overall_status = "DIVERGENT"
    elif total_eval["status"] == "INSUFFICIENT_DATA" and not (
        trusted_symbols or needs_cal_symbols
    ):
        overall_status = "INSUFFICIENT_DATA"
    elif (
        total_eval["status"] == "NEEDS_CALIBRATION"
        or needs_cal_symbols
        or window_alignment.get("aligned") is False
    ):
        overall_status = "NEEDS_CALIBRATION"
    else:
        overall_status = "TRUSTED"

    trust_summary = {
        "overall_status": overall_status,
        "total_status": total_eval["status"],
        "trusted_symbols": trusted_symbols,
        "needs_calibration_symbols": needs_cal_symbols,
        "divergent_symbols": divergent_symbols,
        "insufficient_data_symbols": insufficient_symbols,
        "trusted_symbol_ratio": trusted_ratio,
    }

    all_diagnostics: list[dict[str, Any]] = [f.to_dict() for f in window_findings]
    all_diagnostics.extend(total_eval["diagnostics"])
    for sym in common_symbols:
        all_diagnostics.extend(by_symbol[sym]["diagnostics"])
    all_diagnostics.sort(
        key=lambda d: (
            _SEVERITY_RANK.get(str(d.get("severity")), 9),
            str(d.get("scope")),
            str(d.get("code")),
        )
    )

    thr_dict = sanitize_json_value(thr.to_dict())
    win_clean = sanitize_json_value(window_alignment)
    sym_align_clean = sanitize_json_value(symbol_alignment)
    trust_clean = sanitize_json_value(trust_summary)
    total_clean = sanitize_json_value(total_eval)
    by_sym_clean = sanitize_json_value(by_symbol)
    by_strat_clean = sanitize_json_value(by_strategy)
    by_bucket_clean = sanitize_json_value(by_time_bucket)
    diag_clean = tuple(sanitize_json_value(all_diagnostics))

    canonical = {
        "schema": CALIBRATION_SCHEMA,
        "window_alignment": win_clean,
        "symbol_alignment": sym_align_clean,
        "thresholds": thr_dict,
        "trust_summary": trust_clean,
        "total": total_clean,
        "by_symbol": by_sym_clean,
        "by_strategy": by_strat_clean,
        "by_time_bucket": by_bucket_clean,
        "diagnostics": list(diag_clean),
    }
    digest = hashlib.sha256(
        json.dumps(
            canonical,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    ).hexdigest()

    return CalibrationReport(
        schema=CALIBRATION_SCHEMA,
        digest=digest,
        simulated_source=sanitize_json_value(dict(sim_doc.get("source") or {})),
        actual_source=sanitize_json_value(dict(act_doc.get("source") or {})),
        window_alignment=win_clean,
        symbol_alignment=sym_align_clean,
        thresholds=thr_dict,
        trust_summary=trust_clean,
        total=total_clean,
        by_symbol=by_sym_clean,
        by_strategy=by_strat_clean,
        by_time_bucket=by_bucket_clean,
        diagnostics=diag_clean,
    )


def _fmt_opt(val: float | None, spec: str, suffix: str = "") -> str:
    return f"{val:{spec}}{suffix}" if val is not None else "n/a"


def format_calibration_text(report: CalibrationReport) -> str:
    sim_src = report.simulated_source
    act_src = report.actual_source
    trust = report.trust_summary
    win = report.window_alignment
    overlap = _fmt_opt(win.get("overlap_ratio"), ".1%")

    lines = [
        f"=== Simulator Calibration [{trust['overall_status']}] "
        f"sim={sim_src.get('kind')}:{sim_src.get('label')} "
        f"vs actual={act_src.get('kind')}:{act_src.get('label')} "
        f"overlap={overlap} digest={report.digest[:16]} ===",
    ]

    tot = report.total
    fr_d = tot["fill_rate"]["order_fill_rate_vs_resting"]["delta"]
    mo_bias = tot["markout"]["mean_bias_bps"]
    mo_rmse = tot["markout"]["rmse_bps"]
    net_d = tot["pnl_attribution"]["bps"]["net_pnl_bps"]["delta"]
    fee_d = tot["pnl_attribution"]["bps"]["fee_bps"]["delta"]
    spread_d = tot["pnl_attribution"]["bps"]["spread_capture_bps"]["delta"]
    adv_d = tot["pnl_attribution"]["bps"]["adverse_selection_bps"]["delta"]
    lines.append(
        f"[Total ({tot['status']})] "
        f"fill_rate_Δ={_fmt_opt(fr_d, '+.1%')} "
        f"markout_bias={_fmt_opt(mo_bias, '+.2f', 'bps')} "
        f"rmse={_fmt_opt(mo_rmse, '.2f', 'bps')} "
        f"spread_Δ={_fmt_opt(spread_d, '+.2f', 'bps')} "
        f"adv_Δ={_fmt_opt(adv_d, '+.2f', 'bps')} "
        f"fee_Δ={_fmt_opt(fee_d, '+.2f', 'bps')} "
        f"net_Δ={_fmt_opt(net_d, '+.2f', 'bps')}"
    )

    if report.by_symbol:
        lines.append("[Per-Symbol Trust Matrix]")
        lines.append(
            f"  {'SYMBOL':<12}{'STATUS':<19}{'FILLS(S/A)':<13}"
            f"{'FR_Δ':>8}{'MO_BIAS':>10}{'MO_RMSE':>10}{'LAT_P99_Δ':>11}{'NET_Δ':>10}"
        )
        for sym, sec in report.by_symbol.items():
            cnt = sec["sample_counts"]
            s_fr_d = sec["fill_rate"]["order_fill_rate_vs_resting"]["delta"]
            s_mo_b = sec["markout"]["mean_bias_bps"]
            s_mo_r = sec["markout"]["rmse_bps"]
            s_net_d = sec["pnl_attribution"]["bps"]["net_pnl_bps"]["delta"]
            p99_gaps = [
                float(m["delta_p99_ms"])
                for m in sec["latency"]["metrics"].values()
                if m["delta_p99_ms"] is not None
            ]
            worst_p99_d = max(p99_gaps, key=abs) if p99_gaps else None
            fills_pair = f"{cnt['sim_fills']}/{cnt['actual_fills']}"
            lines.append(
                f"  {sym:<12}{sec['status']:<19}"
                f"{fills_pair:<13}"
                f"{_fmt_opt(s_fr_d, '+.1%'):>8}"
                f"{_fmt_opt(s_mo_b, '+.2f'):>10}"
                f"{_fmt_opt(s_mo_r, '.2f'):>10}"
                f"{_fmt_opt(worst_p99_d, '+.1f', 'ms'):>11}"
                f"{_fmt_opt(s_net_d, '+.2f'):>10}"
            )

    if report.diagnostics:
        lines.append(f"[Diagnostics ({len(report.diagnostics)})]")
        for diag in report.diagnostics:
            sev = str(diag["severity"]).upper()
            lines.append(
                f"  [{sev}] {diag['code']} ({diag['scope']}): "
                f"{diag['summary']} -> {diag['suggested_action']}"
            )
    else:
        lines.append("[Diagnostics] none (simulator aligns with actual)")
    return "\n".join(lines)


__all__ = [
    "CALIBRATION_SCHEMA",
    "CalibrationReport",
    "CalibrationThresholds",
    "DiagnosticFinding",
    "calibrate_scorecards",
    "format_calibration_text",
    "load_scorecard_json",
]
