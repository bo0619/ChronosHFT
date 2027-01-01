"""4-dimension trading desk scorecard computation, slicing, and formatting."""

from __future__ import annotations

import hashlib
import json
import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

import numpy as np

from .models import (
    SCORECARD_SCHEMA,
    DeskScorecard,
    FundingEvent,
    LatencySample,
    NormalizedFill,
    NormalizedOrder,
    ScorecardConfig,
    ScorecardDataset,
    format_scorecard_text,
    sanitize_json_value,
)

_EPS = 1e-12
_TERMINAL_STATUSES = frozenset(
    {"FILLED", "CANCELED", "CANCELLED", "EXPIRED", "REJECTED", "REJECTED_LOCALLY"}
)
_CANCELED_STATUSES = frozenset({"CANCELED", "CANCELLED"})
_REJECTED_STATUSES = frozenset({"REJECTED", "REJECTED_LOCALLY"})


def _is_pos_finite(value: Any) -> bool:
    if value is None or isinstance(value, bool):
        return False
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(parsed) and parsed > 0.0


def _finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _side_sign(side: str) -> float:
    return 1.0 if str(side).upper() == "BUY" else -1.0


def _safe_ratio(num: float, den: float) -> float:
    return (num / den) if den > 0.0 else 0.0


def _safe_bps(pnl: float, notional: float) -> float | None:
    return (pnl / notional * 10_000.0) if notional > 0.0 else None


def _resolve_mid_at_fill(
    fill: NormalizedFill,
    mid_series: Mapping[str, tuple[np.ndarray, np.ndarray]],
    max_lag_ms: int,
) -> float | None:
    if _is_pos_finite(fill.mid_at_fill):
        return float(fill.mid_at_fill)  # type: ignore[arg-type]
    series = mid_series.get(fill.symbol)
    if series is None:
        return None
    times, mids = series
    if times.size == 0 or mids.size == 0:
        return None
    idx = int(np.searchsorted(times, fill.timestamp, side="right")) - 1
    if idx < 0:
        return None
    lag_s = fill.timestamp - float(times[idx])
    if lag_s < 0.0 or lag_s > max_lag_ms / 1000.0:
        return None
    mid = float(mids[idx])
    return mid if math.isfinite(mid) and mid > 0.0 else None


def _resolve_horizon_mid_and_markout(
    fill: NormalizedFill,
    horizon_ms: int,
    mid_series: Mapping[str, tuple[np.ndarray, np.ndarray]],
    max_lag_ms: int,
) -> tuple[float | None, float | None]:
    sign = _side_sign(fill.side)
    precomputed = fill.markouts_bps.get(horizon_ms)
    if precomputed is not None and math.isfinite(float(precomputed)):
        signed_bps = float(precomputed)
        mid_h = (
            fill.price * math.exp(sign * signed_bps / 10_000.0)
            if _is_pos_finite(fill.price)
            else None
        )
        if mid_h is not None and not math.isfinite(mid_h):
            mid_h = None
        return signed_bps, mid_h

    series = mid_series.get(fill.symbol)
    if series is None or not _is_pos_finite(fill.price):
        return None, None
    times, mids = series
    if times.size == 0 or mids.size == 0:
        return None, None
    target = fill.timestamp + horizon_ms / 1000.0
    idx = int(np.searchsorted(times, target, side="left"))
    if idx >= times.size:
        return None, None
    if float(times[idx]) - target > max_lag_ms / 1000.0:
        return None, None
    mid_h = float(mids[idx])
    if not (math.isfinite(mid_h) and mid_h > 0.0):
        return None, None
    signed_bps = sign * math.log(mid_h / fill.price) * 10_000.0
    return (signed_bps if math.isfinite(signed_bps) else None), mid_h


def _summarize_markout_rows(
    rows: list[tuple[float, float, float, float | None]],
    total_fills: int,
) -> dict[str, Any]:
    if not rows:
        return {
            "n": 0,
            "coverage": 0.0,
            "mean_bps": None,
            "notional_weighted_mean_bps": None,
            "net_mean_bps": None,
            "net_notional_weighted_mean_bps": None,
            "median_bps": None,
            "p10_bps": None,
            "p25_bps": None,
            "p75_bps": None,
            "p90_bps": None,
            "std_bps": None,
            "t_stat": None,
            "positive_ratio": None,
            "mean_mid_move_bps": None,
            "notional_weighted_mid_move_bps": None,
        }
    signed = np.array([r[0] for r in rows], dtype=float)
    net = np.array([r[1] for r in rows], dtype=float)
    weights = np.array([max(0.0, r[2]) for r in rows], dtype=float)
    wsum = float(weights.sum())
    n = int(signed.size)
    mean = float(signed.mean())
    net_mean = float(net.mean())
    nw_mean = float(np.dot(signed, weights) / wsum) if wsum > 0.0 else mean
    net_nw_mean = float(np.dot(net, weights) / wsum) if wsum > 0.0 else net_mean
    std = float(signed.std(ddof=1)) if n > 1 else 0.0
    se = std / math.sqrt(n) if n > 1 and std > 0.0 else 0.0
    t_stat = (mean / se) if se > 0.0 else None
    p10, p25, p50, p75, p90 = (float(x) for x in np.percentile(signed, [10, 25, 50, 75, 90]))
    mid_pairs = [(r[3], max(0.0, r[2])) for r in rows if r[3] is not None and math.isfinite(r[3])]
    if mid_pairs:
        mm_arr = np.array([p[0] for p in mid_pairs], dtype=float)
        mm_w = np.array([p[1] for p in mid_pairs], dtype=float)
        mm_wsum = float(mm_w.sum())
        mean_mm = float(mm_arr.mean())
        nw_mm = float(np.dot(mm_arr, mm_w) / mm_wsum) if mm_wsum > 0.0 else mean_mm
    else:
        mean_mm = None
        nw_mm = None
    return {
        "n": n,
        "coverage": _safe_ratio(float(n), float(total_fills)),
        "mean_bps": mean,
        "notional_weighted_mean_bps": nw_mean,
        "net_mean_bps": net_mean,
        "net_notional_weighted_mean_bps": net_nw_mean,
        "median_bps": p50,
        "p10_bps": p10,
        "p25_bps": p25,
        "p75_bps": p75,
        "p90_bps": p90,
        "std_bps": std if n > 1 else None,
        "t_stat": t_stat,
        "positive_ratio": float((signed > 0.0).mean()),
        "mean_mid_move_bps": mean_mm,
        "notional_weighted_mid_move_bps": nw_mm,
    }


def _summarize_markout_subset(
    rows: list[tuple[float, float, float]],
) -> dict[str, Any]:
    if not rows:
        return {
            "n": 0,
            "mean_bps": None,
            "notional_weighted_mean_bps": None,
            "net_mean_bps": None,
        }
    signed = np.array([r[0] for r in rows], dtype=float)
    net = np.array([r[1] for r in rows], dtype=float)
    weights = np.array([max(0.0, r[2]) for r in rows], dtype=float)
    wsum = float(weights.sum())
    mean = float(signed.mean())
    return {
        "n": int(signed.size),
        "mean_bps": mean,
        "notional_weighted_mean_bps": (
            float(np.dot(signed, weights) / wsum) if wsum > 0.0 else mean
        ),
        "net_mean_bps": float(net.mean()),
    }


def compute_markout_dimension(
    fills: Sequence[NormalizedFill],
    mid_series: Mapping[str, tuple[np.ndarray, np.ndarray]],
    horizons_ms: tuple[int, ...],
    max_lag_ms: int,
    max_mid_at_fill_lag_ms: int,
) -> dict[str, Any]:
    horizon_set = set(int(h) for h in horizons_ms)
    for fill in fills:
        horizon_set.update(int(h) for h in fill.markouts_bps.keys() if int(h) > 0)
    effective_horizons = tuple(sorted(horizon_set))

    by_horizon: dict[str, dict[str, Any]] = {}
    by_side: dict[str, dict[str, dict[str, Any]]] = {"BUY": {}, "SELL": {}}
    by_liquidity: dict[str, dict[str, dict[str, Any]]] = {"maker": {}, "taker": {}}

    mid0_cache = [
        _resolve_mid_at_fill(fill, mid_series, max_mid_at_fill_lag_ms)
        for fill in fills
    ]

    populated_means: list[tuple[int, float]] = []
    for h in effective_horizons:
        h_rows: list[tuple[float, float, float, float | None]] = []
        side_rows: dict[str, list[tuple[float, float, float]]] = {"BUY": [], "SELL": []}
        liq_rows: dict[str, list[tuple[float, float, float]]] = {"maker": [], "taker": []}
        for fill, mid_0 in zip(fills, mid0_cache):
            signed_bps, mid_h = _resolve_horizon_mid_and_markout(
                fill, h, mid_series, max_lag_ms
            )
            if signed_bps is None:
                continue
            fee_bps = (
                (fill.commission / fill.notional) * 10_000.0
                if fill.notional > 0.0
                else 0.0
            )
            net_bps = signed_bps - fee_bps
            mid_move_bps: float | None = None
            if _is_pos_finite(mid_0) and _is_pos_finite(mid_h):
                mid_move_bps = (
                    _side_sign(fill.side) * math.log(mid_h / mid_0) * 10_000.0  # type: ignore[operator]
                )
            h_rows.append((signed_bps, net_bps, fill.notional, mid_move_bps))
            side_key = "BUY" if str(fill.side).upper() == "BUY" else "SELL"
            side_rows[side_key].append((signed_bps, net_bps, fill.notional))
            liq_key = "maker" if fill.is_maker else "taker"
            liq_rows[liq_key].append((signed_bps, net_bps, fill.notional))

        summary = _summarize_markout_rows(h_rows, len(fills))
        by_horizon[str(h)] = summary
        if summary["mean_bps"] is not None:
            populated_means.append((h, float(summary["mean_bps"])))
        for side_key in ("BUY", "SELL"):
            by_side[side_key][str(h)] = _summarize_markout_subset(side_rows[side_key])
        for liq_key in ("maker", "taker"):
            by_liquidity[liq_key][str(h)] = _summarize_markout_subset(liq_rows[liq_key])

    curve_decay = (
        populated_means[-1][1] - populated_means[0][1]
        if len(populated_means) >= 2
        else None
    )
    turns_negative = next((h for h, mean in populated_means if mean < 0.0), None)
    return {
        "horizons": by_horizon,
        "by_side": by_side,
        "by_liquidity": by_liquidity,
        "curve_summary": {
            "horizons_ms": list(effective_horizons),
            "curve_decay_bps": curve_decay,
            "turns_negative_at_ms": turns_negative,
        },
    }


def _summarize_latency_values(values: list[float]) -> dict[str, Any]:
    arr = np.array(values, dtype=float)
    n = int(arr.size)
    p50, p75, p90, p95, p99, p999 = (
        float(x) for x in np.percentile(arr, [50, 75, 90, 95, 99, 99.9])
    )
    return {
        "n": n,
        "mean_ms": float(arr.mean()),
        "std_ms": float(arr.std(ddof=1)) if n > 1 else 0.0,
        "min_ms": float(arr.min()),
        "p50_ms": p50,
        "p75_ms": p75,
        "p90_ms": p90,
        "p95_ms": p95,
        "p99_ms": p99,
        "p999_ms": p999,
        "max_ms": float(arr.max()),
        "tail_ratio_p99_p50": (p99 / p50) if p50 > 1e-9 else None,
    }


def compute_latency_dimension(
    latency_samples: Sequence[LatencySample],
) -> dict[str, Any]:
    grouped: dict[str, list[float]] = defaultdict(list)
    total = 0
    for sample in latency_samples:
        val = _finite_float(sample.value_ms)
        if val is None:
            continue
        grouped[str(sample.metric)].append(val)
        total += 1
    metrics = {
        name: _summarize_latency_values(grouped[name])
        for name in sorted(grouped.keys())
    }
    return {
        "metrics": metrics,
        "total_samples": total,
    }


def compute_fill_rate_dimension(
    orders: Sequence[NormalizedOrder],
    fills: Sequence[NormalizedFill],
    hours: float,
) -> dict[str, Any]:
    submitted = len(orders)
    accepted = sum(1 for o in orders if o.accepted)
    post_only_rejected = sum(1 for o in orders if o.post_only_rejected)
    resting = sum(
        1
        for o in orders
        if (o.accepted and not o.post_only_rejected) or o.filled_qty > _EPS
    )
    filled = sum(1 for o in orders if o.filled_qty > _EPS)
    full_filled = sum(
        1 for o in orders if o.qty > _EPS and o.filled_qty >= o.qty - _EPS
    )
    partial_filled = filled - full_filled
    canceled = sum(1 for o in orders if o.terminal_status in _CANCELED_STATUSES)
    rejected = sum(1 for o in orders if o.terminal_status in _REJECTED_STATUSES)
    open_orders = sum(1 for o in orders if o.terminal_status not in _TERMINAL_STATUSES)

    submitted_qty = sum(max(0.0, float(o.qty)) for o in orders)
    filled_qty = (
        sum(max(0.0, float(o.filled_qty)) for o in orders)
        if orders
        else sum(max(0.0, float(f.qty)) for f in fills)
    )
    submitted_notional = sum(
        max(0.0, float(o.qty) * float(o.price)) for o in orders if o.price > 0.0
    )
    filled_notional = (
        sum(max(0.0, float(f.notional)) for f in fills)
        if fills
        else sum(max(0.0, float(o.filled_qty) * float(o.avg_price)) for o in orders)
    )

    trigger_mix: dict[str, int] = {}
    maker_fills = 0
    rpi_fills = 0
    for fill in fills:
        if fill.is_maker:
            maker_fills += 1
        if fill.is_rpi:
            rpi_fills += 1
        trig = str(fill.fill_trigger or "unknown")
        trigger_mix[trig] = trigger_mix.get(trig, 0) + 1

    resting_times = [
        float(o.resting_time_ms)
        for o in orders
        if o.resting_time_ms is not None
        and math.isfinite(float(o.resting_time_ms))
        and float(o.resting_time_ms) >= 0.0
    ]

    by_side: dict[str, dict[str, Any]] = {}
    for side in ("BUY", "SELL"):
        s_orders = [o for o in orders if str(o.side).upper() == side]
        s_fills = [f for f in fills if str(f.side).upper() == side]
        s_accepted = sum(1 for o in s_orders if o.accepted)
        s_resting = sum(
            1
            for o in s_orders
            if (o.accepted and not o.post_only_rejected) or o.filled_qty > _EPS
        )
        s_filled = sum(1 for o in s_orders if o.filled_qty > _EPS)
        s_sub_qty = sum(max(0.0, float(o.qty)) for o in s_orders)
        s_fill_qty = (
            sum(max(0.0, float(o.filled_qty)) for o in s_orders)
            if s_orders
            else sum(max(0.0, float(f.qty)) for f in s_fills)
        )
        by_side[side] = {
            "submitted_orders": len(s_orders),
            "accepted_orders": s_accepted,
            "resting_orders": s_resting,
            "filled_orders": s_filled,
            "order_fill_rate_vs_resting": _safe_ratio(float(s_filled), float(s_resting)),
            "qty_fill_rate": _safe_ratio(s_fill_qty, s_sub_qty),
            "fill_count": len(s_fills),
            "notional": sum(max(0.0, float(f.notional)) for f in s_fills),
        }

    return {
        "submitted_orders": submitted,
        "accepted_orders": accepted,
        "post_only_rejected_orders": post_only_rejected,
        "resting_orders": resting,
        "filled_orders": filled,
        "full_filled_orders": full_filled,
        "partial_filled_orders": partial_filled,
        "canceled_orders": canceled,
        "rejected_orders": rejected,
        "open_orders": open_orders,
        "order_fill_rate_vs_submitted": _safe_ratio(float(filled), float(submitted)),
        "order_fill_rate_vs_accepted": _safe_ratio(float(filled), float(accepted)),
        "order_fill_rate_vs_resting": _safe_ratio(float(filled), float(resting)),
        "post_only_reject_rate": _safe_ratio(float(post_only_rejected), float(submitted)),
        "cancel_rate": _safe_ratio(float(canceled), float(accepted)),
        "cancel_to_fill_ratio": (canceled / filled) if filled > 0 else None,
        "submitted_qty": submitted_qty,
        "filled_qty": filled_qty,
        "qty_fill_rate": _safe_ratio(filled_qty, submitted_qty),
        "submitted_notional": submitted_notional,
        "filled_notional": filled_notional,
        "notional_fill_rate": _safe_ratio(filled_notional, submitted_notional),
        "fill_count": len(fills),
        "maker_fill_count": maker_fills,
        "taker_fill_count": len(fills) - maker_fills,
        "maker_fill_ratio": _safe_ratio(float(maker_fills), float(len(fills))),
        "rpi_fill_count": rpi_fills,
        "fills_per_hour": (len(fills) / hours) if hours > 0.0 else None,
        "orders_per_hour": (submitted / hours) if hours > 0.0 else None,
        "trigger_mix": dict(sorted(trigger_mix.items())),
        "resting_time_ms": (
            _summarize_latency_values(resting_times) if resting_times else None
        ),
        "by_side": by_side,
    }


def _choose_attribution_horizon(
    fills: Sequence[NormalizedFill],
    mid_series: Mapping[str, tuple[np.ndarray, np.ndarray]],
    attribution_horizon_ms: int,
    candidate_horizons_ms: tuple[int, ...],
    max_lag_ms: int,
) -> int:
    def _has_coverage(h: int) -> bool:
        for fill in fills:
            signed_bps, _ = _resolve_horizon_mid_and_markout(
                fill, h, mid_series, max_lag_ms
            )
            if signed_bps is not None:
                return True
        return False

    if not fills or _has_coverage(attribution_horizon_ms):
        return attribution_horizon_ms
    extra = sorted(
        {int(h) for h in candidate_horizons_ms}
        | {int(h) for f in fills for h in f.markouts_bps.keys() if int(h) > 0},
        key=lambda h: (abs(h - attribution_horizon_ms), h),
    )
    for h in extra:
        if h != attribution_horizon_ms and _has_coverage(h):
            return h
    return attribution_horizon_ms


def _empty_pnl_bucket() -> dict[str, float | int]:
    return {
        "fill_count": 0,
        "covered_fills": 0,
        "notional": 0.0,
        "covered_notional": 0.0,
        "spread_capture_usdt": 0.0,
        "adverse_selection_usdt": 0.0,
        "fee_pnl_usdt": 0.0,
        "gross_markout_pnl_usdt": 0.0,
        "net_markout_pnl_usdt": 0.0,
        "realized_pnl_usdt": 0.0,
    }


def _finalize_pnl_bucket(bucket: dict[str, float | int]) -> dict[str, Any]:
    notional = float(bucket["notional"])
    cov_notional = float(bucket["covered_notional"])
    spread = float(bucket["spread_capture_usdt"])
    adverse = float(bucket["adverse_selection_usdt"])
    fee_pnl = float(bucket["fee_pnl_usdt"])
    gross_mo = float(bucket["gross_markout_pnl_usdt"])
    net_mo = float(bucket["net_markout_pnl_usdt"])
    return {
        "fill_count": int(bucket["fill_count"]),
        "covered_fills": int(bucket["covered_fills"]),
        "notional": notional,
        "covered_notional": cov_notional,
        "spread_capture_usdt": spread,
        "spread_capture_bps": _safe_bps(spread, cov_notional),
        "adverse_selection_usdt": adverse,
        "adverse_selection_bps": _safe_bps(adverse, cov_notional),
        "fee_pnl_usdt": fee_pnl,
        "fee_bps": _safe_bps(fee_pnl, notional),
        "gross_markout_pnl_usdt": gross_mo,
        "gross_markout_bps": _safe_bps(gross_mo, cov_notional),
        "net_markout_pnl_usdt": net_mo,
        "net_markout_bps": _safe_bps(net_mo, cov_notional),
        "realized_pnl_usdt": float(bucket["realized_pnl_usdt"]),
    }


def compute_pnl_attribution_dimension(
    fills: Sequence[NormalizedFill],
    mid_series: Mapping[str, tuple[np.ndarray, np.ndarray]],
    funding_events: Sequence[FundingEvent],
    unrealized_pnl: float,
    attribution_horizon_ms: int,
    max_lag_ms: int,
    max_mid_at_fill_lag_ms: int,
    candidate_horizons_ms: tuple[int, ...],
) -> dict[str, Any]:
    effective_horizon = _choose_attribution_horizon(
        fills,
        mid_series,
        attribution_horizon_ms,
        candidate_horizons_ms,
        max_lag_ms,
    )
    spread_capture = 0.0
    adverse_selection = 0.0
    gross_markout_pnl = 0.0
    covered_fills = 0
    covered_notional = 0.0
    total_notional = 0.0
    realized_pnl = 0.0
    commission = 0.0

    by_liquidity = {"maker": _empty_pnl_bucket(), "taker": _empty_pnl_bucket()}
    by_side = {"BUY": _empty_pnl_bucket(), "SELL": _empty_pnl_bucket()}

    for fill in fills:
        sign = _side_sign(fill.side)
        notional = max(0.0, float(fill.notional))
        fee_pnl = -float(fill.commission)
        total_notional += notional
        realized_pnl += float(fill.realized_pnl)
        commission += float(fill.commission)

        liq_bucket = by_liquidity["maker" if fill.is_maker else "taker"]
        side_bucket = by_side["BUY" if sign > 0.0 else "SELL"]
        for bucket in (liq_bucket, side_bucket):
            bucket["fill_count"] = int(bucket["fill_count"]) + 1
            bucket["notional"] = float(bucket["notional"]) + notional
            bucket["fee_pnl_usdt"] = float(bucket["fee_pnl_usdt"]) + fee_pnl
            bucket["net_markout_pnl_usdt"] = float(bucket["net_markout_pnl_usdt"]) + fee_pnl
            bucket["realized_pnl_usdt"] = float(bucket["realized_pnl_usdt"]) + float(
                fill.realized_pnl
            )

        mid_0 = _resolve_mid_at_fill(fill, mid_series, max_mid_at_fill_lag_ms)
        _, mid_h = _resolve_horizon_mid_and_markout(
            fill, effective_horizon, mid_series, max_lag_ms
        )
        if _is_pos_finite(mid_0) and _is_pos_finite(mid_h):
            f_spread = sign * (float(mid_0) - float(fill.price)) * float(fill.qty)  # type: ignore[arg-type]
            f_adverse = sign * (float(mid_h) - float(mid_0)) * float(fill.qty)  # type: ignore[arg-type]
            f_gross_mo = sign * (float(mid_h) - float(fill.price)) * float(fill.qty)  # type: ignore[arg-type]
            spread_capture += f_spread
            adverse_selection += f_adverse
            gross_markout_pnl += f_gross_mo
            covered_fills += 1
            covered_notional += notional
            for bucket in (liq_bucket, side_bucket):
                bucket["covered_fills"] = int(bucket["covered_fills"]) + 1
                bucket["covered_notional"] = float(bucket["covered_notional"]) + notional
                bucket["spread_capture_usdt"] = float(bucket["spread_capture_usdt"]) + f_spread
                bucket["adverse_selection_usdt"] = (
                    float(bucket["adverse_selection_usdt"]) + f_adverse
                )
                bucket["gross_markout_pnl_usdt"] = (
                    float(bucket["gross_markout_pnl_usdt"]) + f_gross_mo
                )
                bucket["net_markout_pnl_usdt"] = (
                    float(bucket["net_markout_pnl_usdt"]) + f_gross_mo
                )

    unrealized = float(unrealized_pnl)
    fee_pnl_total = -commission
    funding_pnl = sum(float(ev.amount) for ev in funding_events)
    gross_trading_pnl = realized_pnl + unrealized
    total_net_pnl = realized_pnl + unrealized + fee_pnl_total + funding_pnl
    net_markout_pnl = gross_markout_pnl + fee_pnl_total
    inventory_residual = total_net_pnl - net_markout_pnl - funding_pnl

    adverse_bps = _safe_bps(adverse_selection, covered_notional)
    return {
        "attribution_horizon_ms": effective_horizon,
        "requested_horizon_ms": attribution_horizon_ms,
        "covered_fills": covered_fills,
        "total_fills": len(fills),
        "attribution_coverage": _safe_ratio(float(covered_fills), float(len(fills))),
        "total_notional": total_notional,
        "covered_notional": covered_notional,
        "spread_capture_usdt": spread_capture,
        "spread_capture_bps": _safe_bps(spread_capture, covered_notional),
        "adverse_selection_usdt": adverse_selection,
        "adverse_selection_bps": adverse_bps,
        "adverse_selection_cost_usdt": -adverse_selection,
        "adverse_selection_cost_bps": (-adverse_bps if adverse_bps is not None else None),
        "gross_markout_pnl_usdt": gross_markout_pnl,
        "gross_markout_bps": _safe_bps(gross_markout_pnl, covered_notional),
        "commission_usdt": commission,
        "fee_pnl_usdt": fee_pnl_total,
        "fee_bps": _safe_bps(fee_pnl_total, total_notional),
        "net_markout_pnl_usdt": net_markout_pnl,
        "net_markout_bps": _safe_bps(net_markout_pnl, covered_notional),
        "funding_pnl_usdt": funding_pnl,
        "funding_bps": _safe_bps(funding_pnl, total_notional),
        "inventory_residual_usdt": inventory_residual,
        "inventory_residual_bps": _safe_bps(inventory_residual, total_notional),
        "realized_pnl_usdt": realized_pnl,
        "unrealized_pnl_usdt": unrealized,
        "gross_trading_pnl_usdt": gross_trading_pnl,
        "total_net_pnl_usdt": total_net_pnl,
        "net_pnl_bps": _safe_bps(total_net_pnl, total_notional),
        "waterfall_check_usdt": (
            spread_capture + adverse_selection + fee_pnl_total + funding_pnl + inventory_residual
        ),
        "by_liquidity": {k: _finalize_pnl_bucket(v) for k, v in by_liquidity.items()},
        "by_side": {k: _finalize_pnl_bucket(v) for k, v in by_side.items()},
    }


def _build_slice(
    *,
    orders: Sequence[NormalizedOrder],
    fills: Sequence[NormalizedFill],
    latency_samples: Sequence[LatencySample],
    funding_events: Sequence[FundingEvent],
    mid_series: Mapping[str, tuple[np.ndarray, np.ndarray]],
    unrealized_pnl: float,
    hours: float,
    config: ScorecardConfig,
) -> dict[str, Any]:
    return {
        "markout": compute_markout_dimension(
            fills,
            mid_series,
            config.markout_horizons_ms,
            config.max_markout_lag_ms,
            config.max_mid_at_fill_lag_ms,
        ),
        "latency": compute_latency_dimension(latency_samples),
        "fill_rate": compute_fill_rate_dimension(orders, fills, hours),
        "pnl_attribution": compute_pnl_attribution_dimension(
            fills,
            mid_series,
            funding_events,
            unrealized_pnl,
            config.attribution_horizon_ms,
            config.max_markout_lag_ms,
            config.max_mid_at_fill_lag_ms,
            config.markout_horizons_ms,
        ),
    }


def _order_timestamp(order: NormalizedOrder) -> float | None:
    for val in (order.submit_time, order.accept_time, order.terminal_time):
        if _is_pos_finite(val):
            return float(val)  # type: ignore[arg-type]
    return None


def _bucket_key(ts: float, bucket_sec: int) -> str:
    floored = math.floor(ts / bucket_sec) * bucket_sec
    return (
        datetime.fromtimestamp(floored, tz=timezone.utc)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _infer_window(dataset: ScorecardDataset) -> tuple[float | None, float | None, float]:
    timestamps: list[float] = []
    for order in dataset.orders:
        for val in (order.submit_time, order.accept_time, order.terminal_time):
            if _is_pos_finite(val):
                timestamps.append(float(val))  # type: ignore[arg-type]
    for fill in dataset.fills:
        if _is_pos_finite(fill.timestamp):
            timestamps.append(float(fill.timestamp))
    for fund in dataset.funding_events:
        if _is_pos_finite(fund.timestamp):
            timestamps.append(float(fund.timestamp))
    for sample in dataset.latency_samples:
        if _is_pos_finite(sample.timestamp):
            timestamps.append(float(sample.timestamp))  # type: ignore[arg-type]
    start_ts = dataset.start_ts if _is_pos_finite(dataset.start_ts) else (
        min(timestamps) if timestamps else None
    )
    end_ts = dataset.end_ts if _is_pos_finite(dataset.end_ts) else (
        max(timestamps) if timestamps else None
    )
    if dataset.hours is not None and math.isfinite(dataset.hours) and dataset.hours >= 0.0:
        hours = float(dataset.hours)
    elif start_ts is not None and end_ts is not None and end_ts >= start_ts:
        hours = (end_ts - start_ts) / 3600.0
    else:
        hours = 0.0
    return start_ts, end_ts, hours


def build_scorecard(
    dataset: ScorecardDataset,
    config: ScorecardConfig | None = None,
) -> DeskScorecard:
    cfg = config or ScorecardConfig()
    start_ts, end_ts, hours = _infer_window(dataset)

    symbol_set = {
        str(o.symbol).upper() for o in dataset.orders if o.symbol
    } | {
        str(f.symbol).upper() for f in dataset.fills if f.symbol
    } | {
        str(s.symbol).upper() for s in dataset.latency_samples if s.symbol
    } | {
        str(fe.symbol).upper() for fe in dataset.funding_events if fe.symbol
    } | {
        str(sym).upper() for sym in dataset.unrealized_pnl_by_symbol.keys() if sym
    }
    symbols = tuple(sorted(symbol_set))

    strategy_set = {
        str(o.strategy_id or "default") for o in dataset.orders
    } | {
        str(f.strategy_id or "default") for f in dataset.fills
    } | {
        str(s.strategy_id) for s in dataset.latency_samples if s.strategy_id
    }
    strategies = tuple(sorted(strategy_set))

    total_unrealized = (
        float(dataset.total_unrealized_pnl)
        if dataset.total_unrealized_pnl is not None
        else sum(float(v) for v in dataset.unrealized_pnl_by_symbol.values())
    )

    total = _build_slice(
        orders=dataset.orders,
        fills=dataset.fills,
        latency_samples=dataset.latency_samples,
        funding_events=dataset.funding_events,
        mid_series=dataset.mid_series,
        unrealized_pnl=total_unrealized,
        hours=hours,
        config=cfg,
    )

    by_symbol: dict[str, dict[str, Any]] = {}
    for sym in symbols:
        sym_orders = [o for o in dataset.orders if str(o.symbol).upper() == sym]
        sym_fills = [f for f in dataset.fills if str(f.symbol).upper() == sym]
        sym_lat = [s for s in dataset.latency_samples if str(s.symbol).upper() == sym]
        sym_fund = [fe for fe in dataset.funding_events if str(fe.symbol).upper() == sym]
        sym_unreal = float(dataset.unrealized_pnl_by_symbol.get(sym, 0.0))
        by_symbol[sym] = _build_slice(
            orders=sym_orders,
            fills=sym_fills,
            latency_samples=sym_lat,
            funding_events=sym_fund,
            mid_series=dataset.mid_series,
            unrealized_pnl=sym_unreal,
            hours=hours,
            config=cfg,
        )

    by_strategy: dict[str, dict[str, Any]] = {}
    for strat in strategies:
        st_orders = [o for o in dataset.orders if str(o.strategy_id or "default") == strat]
        st_fills = [f for f in dataset.fills if str(f.strategy_id or "default") == strat]
        st_lat = [s for s in dataset.latency_samples if str(s.strategy_id) == strat]
        st_unreal = total_unrealized if len(strategies) == 1 else 0.0
        st_fund = dataset.funding_events if len(strategies) == 1 else ()
        by_strategy[strat] = _build_slice(
            orders=st_orders,
            fills=st_fills,
            latency_samples=st_lat,
            funding_events=st_fund,
            mid_series=dataset.mid_series,
            unrealized_pnl=st_unreal,
            hours=hours,
            config=cfg,
        )

    bucket_sec = cfg.time_bucket_minutes * 60
    bucket_hours = cfg.time_bucket_minutes / 60.0
    b_orders: dict[str, list[NormalizedOrder]] = defaultdict(list)
    b_fills: dict[str, list[NormalizedFill]] = defaultdict(list)
    b_lat: dict[str, list[LatencySample]] = defaultdict(list)
    b_fund: dict[str, list[FundingEvent]] = defaultdict(list)

    for order in dataset.orders:
        ts = _order_timestamp(order)
        if ts is not None:
            b_orders[_bucket_key(ts, bucket_sec)].append(order)
    for fill in dataset.fills:
        if _is_pos_finite(fill.timestamp):
            b_fills[_bucket_key(fill.timestamp, bucket_sec)].append(fill)
    for sample in dataset.latency_samples:
        if _is_pos_finite(sample.timestamp):
            b_lat[_bucket_key(float(sample.timestamp), bucket_sec)].append(sample)  # type: ignore[arg-type]
    for fund in dataset.funding_events:
        if _is_pos_finite(fund.timestamp):
            b_fund[_bucket_key(fund.timestamp, bucket_sec)].append(fund)

    bucket_keys = sorted(
        set(b_orders.keys()) | set(b_fills.keys()) | set(b_lat.keys()) | set(b_fund.keys())
    )
    by_time_bucket = {
        key: _build_slice(
            orders=b_orders[key],
            fills=b_fills[key],
            latency_samples=b_lat[key],
            funding_events=b_fund[key],
            mid_series=dataset.mid_series,
            unrealized_pnl=0.0,
            hours=bucket_hours,
            config=cfg,
        )
        for key in bucket_keys
    }

    source = sanitize_json_value(
        {
            "kind": dataset.source_kind,
            "label": dataset.label,
            "run_id": dataset.run_id,
            "source_digest": dataset.source_digest,
            "source_path": dataset.source_path,
        }
    )
    window = sanitize_json_value(
        {
            "start_ts": start_ts,
            "end_ts": end_ts,
            "hours": hours,
        }
    )
    cfg_dict = sanitize_json_value(cfg.to_dict())
    total_clean = sanitize_json_value(total)
    by_symbol_clean = sanitize_json_value(by_symbol)
    by_strategy_clean = sanitize_json_value(by_strategy)
    by_time_bucket_clean = sanitize_json_value(by_time_bucket)

    canonical_payload = {
        "schema": SCORECARD_SCHEMA,
        "window": window,
        "config": cfg_dict,
        "symbols": list(symbols),
        "strategies": list(strategies),
        "total": total_clean,
        "by_symbol": by_symbol_clean,
        "by_strategy": by_strategy_clean,
        "by_time_bucket": by_time_bucket_clean,
    }
    digest = hashlib.sha256(
        json.dumps(
            canonical_payload,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    ).hexdigest()

    return DeskScorecard(
        schema=SCORECARD_SCHEMA,
        source=source,
        window=window,
        config=cfg_dict,
        symbols=symbols,
        strategies=strategies,
        digest=digest,
        total=total_clean,
        by_symbol=by_symbol_clean,
        by_strategy=by_strategy_clean,
        by_time_bucket=by_time_bucket_clean,
    )


__all__ = [
    "build_scorecard",
    "compute_fill_rate_dimension",
    "compute_latency_dimension",
    "compute_markout_dimension",
    "compute_pnl_attribution_dimension",
    "format_scorecard_text",
]
