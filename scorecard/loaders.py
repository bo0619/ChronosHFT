"""Data source loaders normalizing Replay, Paper SQLite, and Live OMS v3 journals."""

from __future__ import annotations

import glob
import json
import math
import sqlite3
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from oms.journal import OMSJournal

from .models import (
    FundingEvent,
    LatencySample,
    NormalizedFill,
    NormalizedOrder,
    ScorecardDataset,
)

_EPS = 1e-12
_MANIFEST_SUFFIX = ".v3-manifest.json"
_ACCEPTED_STATUSES = frozenset(
    {"NEW", "OPEN", "PARTIALLY_FILLED", "FILLED", "CANCELLING", "CANCELED", "CANCELLED"}
)
_TERMINAL_STATUSES = frozenset(
    {"FILLED", "CANCELED", "CANCELLED", "EXPIRED", "REJECTED", "REJECTED_LOCALLY"}
)
_CANCELED_STATUSES = frozenset({"CANCELED", "CANCELLED"})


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


def _pos_float(value: Any) -> float | None:
    parsed = _opt_float(value)
    return parsed if parsed is not None and parsed > 0.0 else None


def _parse_iso_ts(value: Any) -> float | None:
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def _normalize_symbol_filter(symbols: Sequence[str] | None) -> frozenset[str] | None:
    if not symbols:
        return None
    cleaned = frozenset(str(s).strip().upper() for s in symbols if str(s).strip())
    return cleaned or None


def _in_window(ts: float | None, start_ts: float | None, end_ts: float | None) -> bool:
    if start_ts is None and end_ts is None:
        return True
    if ts is None:
        return False
    if start_ts is not None and ts < start_ts:
        return False
    if end_ts is not None and ts >= end_ts:
        return False
    return True


def load_latency_csv(
    path: str | Path,
    *,
    start_ts: float | None = None,
    end_ts: float | None = None,
) -> tuple[LatencySample, ...]:
    """Load empirical latency samples written by ``scripts/measure_latency.py``."""
    csv_path = Path(path)
    if not csv_path.is_file():
        raise FileNotFoundError(f"Latency samples CSV not found: {csv_path}")
    df = pd.read_csv(csv_path)
    if df.empty or "probe" not in df.columns or "ms" not in df.columns:
        return ()
    has_ts = "ts" in df.columns
    samples: list[LatencySample] = []
    for row in df.itertuples(index=False):
        ms = _opt_float(getattr(row, "ms", None))
        probe = str(getattr(row, "probe", "") or "").strip()
        if ms is None or not probe:
            continue
        ts = _opt_float(getattr(row, "ts", None)) if has_ts else None
        if not _in_window(ts, start_ts, end_ts):
            continue
        samples.append(
            LatencySample(
                metric=f"probe:{probe}",
                value_ms=ms,
                timestamp=ts,
            )
        )
    return tuple(samples)


def _read_mid_hdf(
    directory: Path,
    symbol: str,
    kind: str,
    start_ts: float | None,
    end_ts: float | None,
) -> tuple[np.ndarray, np.ndarray] | None:
    pattern = str(directory / f"{symbol.upper()}_{kind}_*_v2.h5")
    files = sorted(glob.glob(pattern))
    if not files:
        return None
    time_parts: list[np.ndarray] = []
    mid_parts: list[np.ndarray] = []
    for path in files:
        for chunk in pd.read_hdf(path, kind, chunksize=1_000_000):
            if chunk.empty:
                continue
            if "exchange_ts" in chunk.columns:
                ex_ts = chunk["exchange_ts"].to_numpy(dtype=float)
                if "received_ts" in chunk.columns:
                    rc_ts = chunk["received_ts"].to_numpy(dtype=float)
                    ts = np.where(np.isfinite(ex_ts) & (ex_ts > 0.0), ex_ts, rc_ts)
                else:
                    ts = ex_ts
            elif "received_ts" in chunk.columns:
                ts = chunk["received_ts"].to_numpy(dtype=float)
            else:
                continue

            if kind == "ticker" and {"bid_p", "ask_p"}.issubset(chunk.columns):
                bid = chunk["bid_p"].to_numpy(dtype=float)
                ask = chunk["ask_p"].to_numpy(dtype=float)
                valid_px = np.isfinite(bid) & np.isfinite(ask) & (bid > 0.0) & (ask > 0.0)
                mid = (bid + ask) / 2.0
            elif kind == "depth" and {"bid1_p", "ask1_p"}.issubset(chunk.columns):
                bid = chunk["bid1_p"].to_numpy(dtype=float)
                ask = chunk["ask1_p"].to_numpy(dtype=float)
                valid_px = np.isfinite(bid) & np.isfinite(ask) & (bid > 0.0) & (ask > 0.0)
                mid = (bid + ask) / 2.0
            elif kind == "mark" and "mark_price" in chunk.columns:
                mid = chunk["mark_price"].to_numpy(dtype=float)
                valid_px = np.isfinite(mid) & (mid > 0.0)
            else:
                continue

            keep = valid_px & np.isfinite(ts) & (ts > 0.0)
            if start_ts is not None:
                keep &= ts >= start_ts
            if end_ts is not None:
                keep &= ts < end_ts
            if keep.any():
                time_parts.append(ts[keep])
                mid_parts.append(mid[keep])
    if not time_parts:
        return None
    all_ts = np.concatenate(time_parts)
    all_mid = np.concatenate(mid_parts)
    order = np.argsort(all_ts, kind="mergesort")
    return all_ts[order], all_mid[order]


def load_hdf5_mid_series(
    recording_dir: str | Path,
    symbols: Sequence[str],
    *,
    start_ts: float | None = None,
    end_ts: float | None = None,
) -> dict[str, tuple[np.ndarray, np.ndarray]]:
    """Load sorted (timestamp, mid_price) series from v2 HDF5 recordings."""
    root = Path(recording_dir)
    if not root.is_dir():
        return {}
    out: dict[str, tuple[np.ndarray, np.ndarray]] = {}
    for raw_symbol in symbols:
        sym = str(raw_symbol).strip().upper()
        if not sym:
            continue
        for kind in ("ticker", "depth", "mark"):
            series = _read_mid_hdf(root, sym, kind, start_ts, end_ts)
            if series is not None and series[0].size > 0:
                out[sym] = series
                break
    return out


def _extract_replay_dataset(
    payload: Mapping[str, Any],
    *,
    source_kind: str,
    label: str,
    source_path: str = "",
    latency_csv_path: str = "",
    recording_dir: str = "",
) -> ScorecardDataset:
    raw_orders = list(payload.get("orders", ()) or ())
    raw_fills = list(payload.get("fills", ()) or ())
    summary = payload.get("summary", {}) or {}
    sym_summary = summary.get("symbols", {}) if isinstance(summary, Mapping) else {}
    total_summary = summary.get("total", {}) if isinstance(summary, Mapping) else {}

    orders: list[NormalizedOrder] = []
    latency_samples: list[LatencySample] = []
    order_strategy_map: dict[str, str] = {}
    symbols_seen: set[str] = set()

    for row in raw_orders:
        symbol = str(row.get("symbol", "") or "").upper()
        if symbol:
            symbols_seen.add(symbol)
        client_oid = str(row.get("client_oid", "") or "")
        strategy_id = str(row.get("strategy_id", "") or "default")
        if client_oid:
            order_strategy_map[client_oid] = strategy_id
        submit_t = _opt_float(row.get("submit_time"))
        accept_t = _opt_float(row.get("venue_accept_time"))
        terminal_t = _opt_float(row.get("venue_terminal_time"))
        cancel_req_t = _opt_float(row.get("cancel_request_time"))
        eng_accept_t = _opt_float(row.get("engine_accept_time"))
        eng_terminal_t = _opt_float(row.get("engine_terminal_time"))
        cum_filled = _float_or(row.get("cum_filled_qty"), 0.0)
        term_status = str(row.get("terminal_status", "") or "").upper()
        term_reason = str(row.get("terminal_reason", "") or "")
        accepted = (accept_t is not None) or (cum_filled > _EPS)
        post_only_rejected = term_reason == "POST_ONLY_WOULD_CROSS"
        tif = str(row.get("time_in_force", "") or "").upper()

        sub_to_acc = (
            (accept_t - submit_t) * 1000.0
            if submit_t is not None and accept_t is not None and accept_t >= submit_t
            else None
        )
        ord_ack_rtt = (
            (eng_accept_t - submit_t) * 1000.0
            if submit_t is not None and eng_accept_t is not None and eng_accept_t >= submit_t
            else None
        )
        cancel_to_venue = (
            (terminal_t - cancel_req_t) * 1000.0
            if term_status in _CANCELED_STATUSES
            and cancel_req_t is not None
            and terminal_t is not None
            and terminal_t >= cancel_req_t
            else None
        )
        cancel_ack_rtt = (
            (eng_terminal_t - cancel_req_t) * 1000.0
            if term_status in _CANCELED_STATUSES
            and cancel_req_t is not None
            and eng_terminal_t is not None
            and eng_terminal_t >= cancel_req_t
            else None
        )
        resting_ms = (
            (terminal_t - accept_t) * 1000.0
            if accepted
            and not post_only_rejected
            and accept_t is not None
            and terminal_t is not None
            and terminal_t >= accept_t
            else None
        )

        if sub_to_acc is not None:
            latency_samples.append(
                LatencySample("order_submit_to_venue_ms", sub_to_acc, symbol, strategy_id, submit_t)
            )
        if ord_ack_rtt is not None:
            latency_samples.append(
                LatencySample("order_ack_rtt_ms", ord_ack_rtt, symbol, strategy_id, submit_t)
            )
        if cancel_to_venue is not None:
            latency_samples.append(
                LatencySample("cancel_to_venue_ms", cancel_to_venue, symbol, strategy_id, cancel_req_t)
            )
        if cancel_ack_rtt is not None:
            latency_samples.append(
                LatencySample("cancel_ack_rtt_ms", cancel_ack_rtt, symbol, strategy_id, cancel_req_t)
            )

        orders.append(
            NormalizedOrder(
                client_oid=client_oid,
                symbol=symbol,
                strategy_id=strategy_id,
                side=str(row.get("side", "") or "").upper(),
                order_type=str(row.get("order_type", "LIMIT") or "LIMIT").upper(),
                time_in_force=tif,
                is_post_only=bool(row.get("post_only", False)),
                is_rpi=tif == "RPI",
                price=_float_or(row.get("price"), 0.0),
                qty=_float_or(row.get("qty"), 0.0),
                filled_qty=cum_filled,
                avg_price=_float_or(row.get("avg_price"), 0.0),
                submit_time=submit_t,
                accept_time=accept_t,
                terminal_time=terminal_t,
                cancel_request_time=cancel_req_t,
                accepted=accepted,
                post_only_rejected=post_only_rejected,
                terminal_status=term_status,
                terminal_reason=term_reason,
                submit_to_accept_ms=sub_to_acc,
                order_ack_rtt_ms=ord_ack_rtt,
                cancel_to_venue_ms=cancel_to_venue,
                cancel_ack_rtt_ms=cancel_ack_rtt,
                resting_time_ms=resting_ms,
            )
        )

    fills: list[NormalizedFill] = []
    for idx, row in enumerate(raw_fills):
        symbol = str(row.get("symbol", "") or "").upper()
        if symbol:
            symbols_seen.add(symbol)
        client_oid = str(row.get("client_oid", "") or "")
        strategy_id = str(
            row.get("strategy_id", "") or order_strategy_map.get(client_oid, "default")
        )
        fill_t = _float_or(row.get("t"), 0.0)
        price = _float_or(row.get("price"), 0.0)
        qty = _float_or(row.get("qty"), 0.0)
        notional = _float_or(row.get("notional"), price * qty)
        eng_recv_t = _opt_float(row.get("engine_receive_t"))
        fill_return_ms = (
            (eng_recv_t - fill_t) * 1000.0
            if eng_recv_t is not None and eng_recv_t >= fill_t
            else None
        )
        quote_age_ms = _opt_float(row.get("quote_age_ms"))
        if fill_return_ms is not None:
            latency_samples.append(
                LatencySample("fill_return_ms", fill_return_ms, symbol, strategy_id, fill_t)
            )
        if quote_age_ms is not None:
            latency_samples.append(
                LatencySample("quote_age_at_fill_ms", quote_age_ms, symbol, strategy_id, fill_t)
            )
        markouts: dict[int, float] = {}
        for key, val in row.items():
            if not str(key).startswith("m_"):
                continue
            try:
                horizon_ms = int(str(key)[2:])
            except ValueError:
                continue
            parsed = _opt_float(val)
            if horizon_ms > 0 and parsed is not None:
                markouts[horizon_ms] = parsed
        trade_id = row.get("trade_id", idx)
        fills.append(
            NormalizedFill(
                fill_id=f"{client_oid}:{trade_id}",
                client_oid=client_oid,
                symbol=symbol,
                strategy_id=strategy_id,
                side=str(row.get("side", "") or "").upper(),
                timestamp=fill_t,
                price=price,
                qty=qty,
                notional=notional,
                commission=_float_or(row.get("commission"), 0.0),
                realized_pnl=_float_or(row.get("realized_pnl"), 0.0),
                is_maker=bool(row.get("is_maker", False)),
                is_rpi=bool(row.get("is_rpi", False)),
                fill_trigger=str(row.get("fill_trigger", "") or ""),
                mid_at_fill=_pos_float(row.get("mid_at_fill")),
                best_bid_at_fill=_pos_float(row.get("best_bid_at_fill")),
                best_ask_at_fill=_pos_float(row.get("best_ask_at_fill")),
                queue_ahead_before=_opt_float(row.get("queue_ahead_before")),
                quote_age_ms=quote_age_ms,
                fill_return_ms=fill_return_ms,
                markouts_bps=markouts,
            )
        )

    lat_by_symbol = payload.get("latency_samples_by_symbol")
    if isinstance(lat_by_symbol, Mapping) and lat_by_symbol:
        for raw_sym, metric_map in lat_by_symbol.items():
            sym = str(raw_sym).upper()
            if not isinstance(metric_map, Mapping):
                continue
            for metric, vals in metric_map.items():
                for val in vals or ():
                    parsed = _opt_float(val)
                    if parsed is not None:
                        latency_samples.append(LatencySample(str(metric), parsed, sym))
    else:
        lat_map = payload.get("latency_samples")
        if isinstance(lat_map, Mapping):
            for metric, vals in lat_map.items():
                for val in vals or ():
                    parsed = _opt_float(val)
                    if parsed is not None:
                        latency_samples.append(LatencySample(str(metric), parsed))

    if latency_csv_path:
        latency_samples.extend(load_latency_csv(latency_csv_path))

    unrealized_by_symbol: dict[str, float] = {}
    if isinstance(sym_summary, Mapping):
        for raw_sym, stats in sym_summary.items():
            if isinstance(stats, Mapping):
                unrealized_by_symbol[str(raw_sym).upper()] = _float_or(
                    stats.get("unrealized_pnl"), 0.0
                )
    total_unrealized = (
        _opt_float(total_summary.get("unrealized_pnl"))
        if isinstance(total_summary, Mapping)
        else None
    )
    if total_unrealized is None:
        total_unrealized = sum(unrealized_by_symbol.values())

    for sym in payload.get("symbols", ()) or ():
        symbols_seen.add(str(sym).upper())
    mid_series = (
        load_hdf5_mid_series(recording_dir, sorted(symbols_seen))
        if recording_dir
        else {}
    )
    hours = _opt_float(payload.get("hours"))
    return ScorecardDataset(
        source_kind=source_kind,
        label=label,
        source_digest=str(payload.get("digest", "") or ""),
        source_path=source_path,
        orders=tuple(orders),
        fills=tuple(fills),
        latency_samples=tuple(latency_samples),
        unrealized_pnl_by_symbol=unrealized_by_symbol,
        total_unrealized_pnl=total_unrealized,
        mid_series=mid_series,
        hours=hours,
    )


def from_replay_result(
    result: Any,
    *,
    label: str = "replay",
    latency_csv_path: str = "",
    recording_dir: str = "",
) -> ScorecardDataset:
    """Normalize an in-memory ``ReplayResult`` into a ``ScorecardDataset``."""
    payload = {
        "digest": getattr(result, "digest", ""),
        "hours": getattr(result, "hours", 0.0),
        "symbols": list(getattr(result, "symbols", ()) or ()),
        "summary": getattr(result, "summary", {}) or {},
        "orders": list(getattr(result, "orders", ()) or ()),
        "fills": list(getattr(result, "fills", ()) or ()),
        "latency_samples": getattr(result, "latency_samples", {}) or {},
        "latency_samples_by_symbol": getattr(result, "latency_samples_by_symbol", {}) or {},
    }
    return _extract_replay_dataset(
        payload,
        source_kind="replay",
        label=label,
        latency_csv_path=latency_csv_path,
        recording_dir=recording_dir,
    )


def from_replay_json(
    path: str | Path,
    *,
    label: str = "",
    latency_csv_path: str = "",
    recording_dir: str = "",
) -> ScorecardDataset:
    """Load and normalize a ``replay_production_engine.py --json-out`` artifact."""
    json_path = Path(path)
    if not json_path.is_file():
        raise FileNotFoundError(f"Replay JSON not found: {json_path}")
    payload = json.loads(json_path.read_text(encoding="utf-8"))
    if not isinstance(payload, Mapping):
        raise ValueError(f"Replay JSON must be an object: {json_path}")
    return _extract_replay_dataset(
        payload,
        source_kind="replay_json",
        label=label or json_path.stem,
        source_path=str(json_path.resolve()),
        latency_csv_path=latency_csv_path,
        recording_dir=recording_dir,
    )


def _sqlite_tables(connection: sqlite3.Connection) -> set[str]:
    rows = connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'"
    ).fetchall()
    return {str(row[0]) for row in rows}


def _build_where(
    *,
    run_id: str,
    symbols: frozenset[str] | None,
    has_symbol: bool,
) -> tuple[str, list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if run_id and run_id != "ALL":
        clauses.append("run_id = ?")
        params.append(run_id)
    if symbols and has_symbol:
        placeholders = ",".join("?" for _ in symbols)
        clauses.append(f"UPPER(symbol) IN ({placeholders})")
        params.extend(sorted(symbols))
    return (f"WHERE {' AND '.join(clauses)}" if clauses else ""), params


def from_paper_database(
    db_path: str | Path,
    *,
    run_id: str = "",
    symbols: Sequence[str] | None = None,
    start_ts: float | None = None,
    end_ts: float | None = None,
    recording_dir: str = "",
    latency_csv_path: str = "",
    label: str = "",
) -> ScorecardDataset:
    """Load a Paper trading run strictly read-only from the v5 SQLite projection."""
    path = Path(db_path)
    if not path.is_file():
        raise FileNotFoundError(f"Paper trade database not found: {path}")
    sym_filter = _normalize_symbol_filter(symbols)

    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        tables = _sqlite_tables(conn)
        selected_run = str(run_id or "").strip()
        if not selected_run:
            if "paper_runs" in tables:
                row = conn.execute(
                    "SELECT run_id FROM paper_runs ORDER BY started_at_utc DESC, rowid DESC LIMIT 1"
                ).fetchone()
                if row is not None:
                    selected_run = str(row["run_id"])
            if not selected_run and "paper_fills" in tables:
                row = conn.execute(
                    "SELECT run_id FROM paper_fills ORDER BY journal_seq DESC LIMIT 1"
                ).fetchone()
                if row is not None:
                    selected_run = str(row["run_id"])

        run_start_ts: float | None = None
        run_end_ts: float | None = None
        if selected_run and selected_run != "ALL" and "paper_runs" in tables:
            row = conn.execute(
                "SELECT started_at_utc, stopped_at_utc FROM paper_runs WHERE run_id = ?",
                (selected_run,),
            ).fetchone()
            if row is not None:
                run_start_ts = _parse_iso_ts(row["started_at_utc"])
                run_end_ts = _parse_iso_ts(row["stopped_at_utc"])

        # Order events aggregated per client_oid in event_id order.
        orders_agg: dict[str, dict[str, Any]] = {}
        latency_samples: list[LatencySample] = []
        if "paper_order_events" in tables:
            where_sql, params = _build_where(
                run_id=selected_run, symbols=sym_filter, has_symbol=True
            )
            for row in conn.execute(
                f"SELECT * FROM paper_order_events {where_sql} ORDER BY event_id ASC",
                params,
            ):
                ev_ts = _opt_float(row["event_time"]) or _parse_iso_ts(row["recorded_at_utc"])
                if not _in_window(ev_ts, start_ts, end_ts):
                    continue
                oid = str(row["client_oid"] or "")
                if not oid:
                    continue
                status = str(row["status"] or "").upper()
                created_m = _opt_float(row["created_monotonic"])
                updated_m = _opt_float(row["updated_monotonic"])
                entry = orders_agg.setdefault(
                    oid,
                    {
                        "client_oid": oid,
                        "symbol": str(row["symbol"] or "").upper(),
                        "strategy_id": str(row["strategy_id"] or "default"),
                        "side": str(row["side"] or "").upper(),
                        "order_type": str(row["order_type"] or "LIMIT").upper(),
                        "time_in_force": str(row["time_in_force"] or "").upper(),
                        "is_post_only": bool(row["is_post_only"]),
                        "is_rpi": bool(row["is_rpi"]),
                        "price": _float_or(row["price"], 0.0),
                        "qty": _float_or(row["quantity"], 0.0),
                        "filled_qty": 0.0,
                        "avg_price": 0.0,
                        "submit_time": ev_ts,
                        "accept_time": None,
                        "terminal_time": None,
                        "cancel_request_time": None,
                        "accepted": False,
                        "post_only_rejected": False,
                        "terminal_status": "",
                        "terminal_reason": "",
                        "created_m": created_m,
                        "accept_m": None,
                        "terminal_m": None,
                    },
                )
                entry["symbol"] = str(row["symbol"] or entry["symbol"]).upper()
                entry["strategy_id"] = str(row["strategy_id"] or entry["strategy_id"])
                entry["filled_qty"] = max(entry["filled_qty"], _float_or(row["filled_quantity"], 0.0))
                avg_px = _float_or(row["average_price"], 0.0)
                if avg_px > 0.0:
                    entry["avg_price"] = avg_px
                err = str(row["error_message"] or "")
                if err:
                    entry["terminal_reason"] = err
                if "POST_ONLY" in err.upper() and status == "EXPIRED":
                    entry["post_only_rejected"] = True
                if entry["created_m"] is None and created_m is not None:
                    entry["created_m"] = created_m
                if status in _ACCEPTED_STATUSES and not entry["accepted"]:
                    entry["accepted"] = True
                    entry["accept_time"] = ev_ts
                    entry["accept_m"] = updated_m
                if status == "CANCELLING" and entry["cancel_request_time"] is None:
                    entry["cancel_request_time"] = ev_ts
                if status in _TERMINAL_STATUSES:
                    entry["terminal_status"] = status
                    entry["terminal_time"] = ev_ts
                    entry["terminal_m"] = updated_m
                if entry["filled_qty"] > _EPS:
                    entry["accepted"] = True

        orders: list[NormalizedOrder] = []
        symbols_seen: set[str] = set()
        for entry in orders_agg.values():
            if entry["symbol"]:
                symbols_seen.add(entry["symbol"])
            created_m = entry["created_m"]
            accept_m = entry["accept_m"]
            term_m = entry["terminal_m"]
            sub_to_acc = (
                (accept_m - created_m) * 1000.0
                if created_m is not None and accept_m is not None and accept_m >= created_m
                else None
            )
            resting_ms = (
                (term_m - accept_m) * 1000.0
                if entry["accepted"]
                and not entry["post_only_rejected"]
                and accept_m is not None
                and term_m is not None
                and term_m >= accept_m
                else None
            )
            if sub_to_acc is not None:
                latency_samples.append(
                    LatencySample(
                        "order_submit_to_venue_ms",
                        sub_to_acc,
                        entry["symbol"],
                        entry["strategy_id"],
                        entry["submit_time"],
                    )
                )
            orders.append(
                NormalizedOrder(
                    client_oid=entry["client_oid"],
                    symbol=entry["symbol"],
                    strategy_id=entry["strategy_id"],
                    side=entry["side"],
                    order_type=entry["order_type"],
                    time_in_force=entry["time_in_force"],
                    is_post_only=entry["is_post_only"],
                    is_rpi=entry["is_rpi"],
                    price=entry["price"],
                    qty=entry["qty"],
                    filled_qty=entry["filled_qty"],
                    avg_price=entry["avg_price"],
                    submit_time=entry["submit_time"],
                    accept_time=entry["accept_time"],
                    terminal_time=entry["terminal_time"],
                    cancel_request_time=entry["cancel_request_time"],
                    accepted=entry["accepted"],
                    post_only_rejected=entry["post_only_rejected"],
                    terminal_status=entry["terminal_status"],
                    terminal_reason=entry["terminal_reason"],
                    submit_to_accept_ms=sub_to_acc,
                    resting_time_ms=resting_ms,
                )
            )

        # Markouts keyed by (client_oid, trade_id) with fallback by client_oid.
        markouts_by_fill: dict[tuple[str, str], dict[int, float]] = {}
        markouts_by_oid: dict[str, dict[int, float]] = {}
        if "paper_fill_markouts" in tables:
            where_sql, params = _build_where(
                run_id=selected_run, symbols=sym_filter, has_symbol=True
            )
            for row in conn.execute(
                f"SELECT * FROM paper_fill_markouts {where_sql} ORDER BY markout_id ASC",
                params,
            ):
                oid = str(row["client_oid"] or "")
                tid = str(row["trade_id"] or "")
                h = int(row["horizon_ms"])
                val = _opt_float(row["signed_markout_bps"])
                if val is None or h <= 0:
                    continue
                markouts_by_fill.setdefault((oid, tid), {})[h] = val
                markouts_by_oid.setdefault(oid, {})[h] = val

        fills: list[NormalizedFill] = []
        fill_count_by_oid: dict[str, int] = {}
        fill_rows: list[sqlite3.Row] = []
        if "paper_fills" in tables:
            where_sql, params = _build_where(
                run_id=selected_run, symbols=sym_filter, has_symbol=True
            )
            for row in conn.execute(
                f"SELECT * FROM paper_fills {where_sql} ORDER BY journal_seq ASC",
                params,
            ):
                fill_ts = _opt_float(row["exchange_time"]) or _parse_iso_ts(row["journal_ts_utc"])
                if fill_ts is None or not _in_window(fill_ts, start_ts, end_ts):
                    continue
                fill_rows.append(row)
                oid = str(row["client_oid"] or "")
                fill_count_by_oid[oid] = fill_count_by_oid.get(oid, 0) + 1

        for row in fill_rows:
            symbol = str(row["symbol"] or "").upper()
            if symbol:
                symbols_seen.add(symbol)
            oid = str(row["client_oid"] or "")
            tid = str(row["trade_id"])
            strategy_id = str(row["strategy_id"] or "default")
            fill_ts = float(
                _opt_float(row["exchange_time"]) or _parse_iso_ts(row["journal_ts_utc"]) or 0.0
            )
            price = _float_or(row["fill_price"], 0.0)
            qty = _float_or(row["fill_qty"], 0.0)
            notional = _float_or(row["fill_notional"], price * qty)
            comm_raw = _opt_float(row["commission"])
            commission = comm_raw if comm_raw is not None else _float_or(row["booked_fee"], 0.0)
            quote_age = _opt_float(row["quote_age_ms"])
            mkt_lat = _opt_float(row["market_trade_transport_latency_ms"])
            if quote_age is not None:
                latency_samples.append(
                    LatencySample("quote_age_at_fill_ms", quote_age, symbol, strategy_id, fill_ts)
                )
            if mkt_lat is not None:
                latency_samples.append(
                    LatencySample("market_trade_transport_ms", mkt_lat, symbol, strategy_id, fill_ts)
                )
            mo_map = markouts_by_fill.get((oid, tid))
            if mo_map is None and fill_count_by_oid.get(oid) == 1:
                mo_map = markouts_by_oid.get(oid)
            fills.append(
                NormalizedFill(
                    fill_id=str(row["execution_id"] or f"{oid}:{tid}"),
                    client_oid=oid,
                    symbol=symbol,
                    strategy_id=strategy_id,
                    side=str(row["side"] or "").upper(),
                    timestamp=fill_ts,
                    price=price,
                    qty=qty,
                    notional=notional,
                    commission=commission,
                    realized_pnl=_float_or(row["realized_pnl"], 0.0),
                    is_maker=bool(row["is_maker"]) if row["is_maker"] is not None else False,
                    is_rpi=bool(row["is_rpi"]),
                    fill_trigger=str(row["fill_trigger"] or ""),
                    mid_at_fill=_pos_float(row["mid_at_fill"]),
                    best_bid_at_fill=_pos_float(row["best_bid_at_fill"]),
                    best_ask_at_fill=_pos_float(row["best_ask_at_fill"]),
                    queue_ahead_before=_opt_float(row["queue_ahead_before"]),
                    quote_age_ms=quote_age,
                    markouts_bps=dict(mo_map or {}),
                )
            )

        # Strategy and market latency samples + fallback mid series.
        fallback_mids: dict[str, list[tuple[float, float]]] = {}
        if "paper_strategy_samples" in tables:
            where_sql, params = _build_where(
                run_id=selected_run, symbols=sym_filter, has_symbol=True
            )
            lat_cols = (
                ("transport_latency_ms", "market_transport_ms"),
                ("gateway_processing_latency_ms", "gateway_processing_ms"),
                ("strategy_queue_latency_ms", "strategy_queue_ms"),
                ("callback_age_ms", "callback_age_ms"),
                ("strategy_compute_latency_ms", "strategy_compute_ms"),
            )
            for row in conn.execute(
                f"SELECT * FROM paper_strategy_samples {where_sql} ORDER BY sample_id ASC",
                params,
            ):
                s_ts = _opt_float(row["sample_time"])
                if not _in_window(s_ts, start_ts, end_ts):
                    continue
                symbol = str(row["symbol"] or "").upper()
                strategy_id = str(row["strategy_id"] or "default")
                if symbol:
                    symbols_seen.add(symbol)
                mid = _pos_float(row["mid_price"])
                if symbol and s_ts is not None and mid is not None:
                    fallback_mids.setdefault(symbol, []).append((s_ts, mid))
                for col, metric in lat_cols:
                    val = _opt_float(row[col])
                    if val is not None:
                        latency_samples.append(
                            LatencySample(metric, val, symbol, strategy_id, s_ts)
                        )

        if "paper_market_samples" in tables:
            where_sql, params = _build_where(
                run_id=selected_run, symbols=sym_filter, has_symbol=True
            )
            for row in conn.execute(
                f"SELECT * FROM paper_market_samples {where_sql} ORDER BY sample_id ASC",
                params,
            ):
                s_ts = _opt_float(row["sample_time"])
                if not _in_window(s_ts, start_ts, end_ts):
                    continue
                symbol = str(row["symbol"] or "").upper()
                for col, metric in (
                    ("transport_latency_ms", "market_transport_ms"),
                    ("gateway_processing_latency_ms", "gateway_processing_ms"),
                ):
                    val = _opt_float(row[col])
                    if val is not None:
                        latency_samples.append(LatencySample(metric, val, symbol, "", s_ts))

        total_unrealized = 0.0
        if "paper_account_samples" in tables:
            where_sql, params = _build_where(
                run_id=selected_run, symbols=None, has_symbol=False
            )
            row = conn.execute(
                f"SELECT unrealized_pnl FROM paper_account_samples {where_sql} "
                "ORDER BY sample_id DESC LIMIT 1",
                params,
            ).fetchone()
            if row is not None:
                total_unrealized = _float_or(row["unrealized_pnl"], 0.0)
    finally:
        conn.close()

    if latency_csv_path:
        latency_samples.extend(load_latency_csv(latency_csv_path, start_ts=start_ts, end_ts=end_ts))

    if recording_dir:
        mid_series = load_hdf5_mid_series(
            recording_dir, sorted(symbols_seen), start_ts=start_ts, end_ts=end_ts
        )
    else:
        mid_series = {}
        for sym, pairs in fallback_mids.items():
            arr_t = np.array([p[0] for p in pairs], dtype=float)
            arr_m = np.array([p[1] for p in pairs], dtype=float)
            order = np.argsort(arr_t, kind="mergesort")
            mid_series[sym] = (arr_t[order], arr_m[order])

    eff_start = start_ts if start_ts is not None else run_start_ts
    eff_end = end_ts if end_ts is not None else run_end_ts
    return ScorecardDataset(
        source_kind="paper_sqlite",
        label=label or f"paper:{selected_run or path.stem}",
        run_id=selected_run,
        source_path=str(path.resolve()),
        orders=tuple(orders),
        fills=tuple(fills),
        latency_samples=tuple(latency_samples),
        total_unrealized_pnl=total_unrealized,
        mid_series=mid_series,
        start_ts=eff_start,
        end_ts=eff_end,
    )


def _resolve_journal_base(journal_path: str | Path) -> tuple[Path, Path]:
    candidate = Path(journal_path).resolve()
    name = candidate.name
    if name.endswith(_MANIFEST_SUFFIX):
        manifest = candidate
        base = candidate.with_name(name[: -len(_MANIFEST_SUFFIX)])
    else:
        base = candidate
        manifest = Path(f"{candidate}{_MANIFEST_SUFFIX}")
    return base, manifest


def from_oms_journal(
    journal_path: str | Path,
    *,
    symbols: Sequence[str] | None = None,
    start_ts: float | None = None,
    end_ts: float | None = None,
    recording_dir: str = "",
    latency_csv_path: str = "",
    label: str = "",
) -> ScorecardDataset:
    """Load a sealed OMSJournal v3 strictly read-only without mutating files."""
    base_path, manifest_path = _resolve_journal_base(journal_path)
    if not manifest_path.is_file():
        raise FileNotFoundError(f"OMS journal v3 manifest not found: {manifest_path}")
    sym_filter = _normalize_symbol_filter(symbols)

    journal = OMSJournal(
        {
            "oms": {
                "journal_enabled": True,
                "journal_path": str(base_path),
                "journal_require_existing": True,
                "journal_fsync": False,
                "journal_integrity_check": True,
                "replay_journal_on_startup": True,
            }
        }
    )

    orders_agg: dict[str, dict[str, Any]] = {}
    seen_exec_ids: set[str] = set()
    fills: list[NormalizedFill] = []
    seen_income_ids: set[str] = set()
    funding_events: list[FundingEvent] = []
    latency_samples: list[LatencySample] = []
    symbols_seen: set[str] = set()

    def _update_order_snapshot(order_payload: Mapping[str, Any], rec_ts: float | None) -> None:
        oid = str(order_payload.get("client_oid", "") or "")
        if not oid:
            return
        intent = order_payload.get("intent", {})
        intent = intent if isinstance(intent, Mapping) else {}
        sym = str(intent.get("symbol", "") or "").upper()
        if sym_filter and sym not in sym_filter:
            return
        if sym:
            symbols_seen.add(sym)
        status = str(order_payload.get("status", "") or "").upper()
        created_at = _opt_float(order_payload.get("created_at")) or rec_ts
        updated_at = _opt_float(order_payload.get("updated_at")) or rec_ts
        created_m = _opt_float(order_payload.get("created_monotonic"))
        updated_m = _opt_float(order_payload.get("updated_monotonic"))
        tif = str(intent.get("time_in_force", "") or "").upper()
        entry = orders_agg.setdefault(
            oid,
            {
                "client_oid": oid,
                "symbol": sym,
                "strategy_id": str(intent.get("strategy_id", "") or "default"),
                "side": str(intent.get("side", "") or "").upper(),
                "order_type": str(intent.get("order_type", "LIMIT") or "LIMIT").upper(),
                "time_in_force": tif,
                "is_post_only": bool(intent.get("is_post_only", False)),
                "is_rpi": tif == "RPI",
                "price": _float_or(intent.get("price"), 0.0),
                "qty": _float_or(intent.get("volume"), 0.0),
                "filled_qty": 0.0,
                "avg_price": 0.0,
                "submit_time": created_at,
                "accept_time": None,
                "terminal_time": None,
                "cancel_request_time": None,
                "accepted": False,
                "post_only_rejected": False,
                "terminal_status": "",
                "terminal_reason": "",
                "created_m": created_m,
                "accept_m": None,
                "terminal_m": None,
            },
        )
        entry["filled_qty"] = max(
            entry["filled_qty"], _float_or(order_payload.get("filled_volume"), 0.0)
        )
        avg_px = _float_or(order_payload.get("avg_price"), 0.0)
        if avg_px > 0.0:
            entry["avg_price"] = avg_px
        err = str(order_payload.get("error_msg", "") or "")
        if err:
            entry["terminal_reason"] = err
        if "POST_ONLY" in err.upper() and status == "EXPIRED":
            entry["post_only_rejected"] = True
        if entry["created_m"] is None and created_m is not None:
            entry["created_m"] = created_m
        if status in _ACCEPTED_STATUSES and not entry["accepted"]:
            entry["accepted"] = True
            entry["accept_time"] = updated_at
            entry["accept_m"] = updated_m
        if status == "CANCELLING" and entry["cancel_request_time"] is None:
            entry["cancel_request_time"] = updated_at
        if status in _TERMINAL_STATUSES:
            entry["terminal_status"] = status
            entry["terminal_time"] = updated_at
            entry["terminal_m"] = updated_m
        if entry["filled_qty"] > _EPS:
            entry["accepted"] = True

    for record in journal.iter_records():
        kind = str(record.get("kind", "") or "")
        payload = record.get("payload", {})
        if not isinstance(payload, Mapping):
            continue
        rec_ts = _parse_iso_ts(record.get("ts"))

        if kind == "order_snapshot":
            _update_order_snapshot(payload, rec_ts)
        elif kind == "command_prepared":
            order_payload = payload.get("order")
            if isinstance(order_payload, Mapping):
                _update_order_snapshot(order_payload, rec_ts)
            oid = str(payload.get("client_oid", "") or "")
            cmd_type = str(payload.get("command_type", "") or "").upper()
            if oid in orders_agg and cmd_type == "CANCEL":
                if orders_agg[oid]["cancel_request_time"] is None:
                    orders_agg[oid]["cancel_request_time"] = rec_ts
        elif kind == "command_result":
            oid = str(payload.get("client_oid", "") or "")
            err = str(payload.get("error_message", "") or "")
            if oid in orders_agg and err:
                orders_agg[oid]["terminal_reason"] = err
                if "POST_ONLY" in err.upper() or "-5022" in err:
                    orders_agg[oid]["post_only_rejected"] = True
        elif kind == "execution_record":
            exec_id = str(payload.get("execution_id", "") or "")
            if exec_id and exec_id in seen_exec_ids:
                continue
            sym = str(payload.get("symbol", "") or "").upper()
            if sym_filter and sym not in sym_filter:
                continue
            ex_ts = _opt_float(payload.get("exchange_time")) or rec_ts
            if ex_ts is None or not _in_window(ex_ts, start_ts, end_ts):
                continue
            if exec_id:
                seen_exec_ids.add(exec_id)
            if sym:
                symbols_seen.add(sym)
            oid = str(payload.get("client_oid", "") or "")
            strategy_id = str(payload.get("strategy_id", "") or "default")
            price = _float_or(payload.get("fill_price"), 0.0)
            qty = _float_or(payload.get("fill_qty"), 0.0)
            comm_raw = _opt_float(payload.get("commission"))
            commission = (
                comm_raw if comm_raw is not None else _float_or(payload.get("booked_fee"), 0.0)
            )
            quote_age = _opt_float(payload.get("quote_age_ms"))
            mkt_lat = _opt_float(payload.get("market_trade_transport_latency_ms"))
            if quote_age is not None:
                latency_samples.append(
                    LatencySample("quote_age_at_fill_ms", quote_age, sym, strategy_id, ex_ts)
                )
            if mkt_lat is not None:
                latency_samples.append(
                    LatencySample("market_trade_transport_ms", mkt_lat, sym, strategy_id, ex_ts)
                )
            fills.append(
                NormalizedFill(
                    fill_id=exec_id or f"{oid}:{payload.get('trade_id', '')}",
                    client_oid=oid,
                    symbol=sym,
                    strategy_id=strategy_id,
                    side=str(payload.get("side", "") or "").upper(),
                    timestamp=float(ex_ts),
                    price=price,
                    qty=qty,
                    notional=price * qty,
                    commission=commission,
                    realized_pnl=_float_or(payload.get("realized_pnl"), 0.0),
                    is_maker=bool(payload.get("is_maker", False)),
                    is_rpi=bool(payload.get("is_rpi", False)),
                    fill_trigger=str(payload.get("fill_trigger", "") or ""),
                    mid_at_fill=_pos_float(payload.get("mid_at_fill")),
                    best_bid_at_fill=_pos_float(payload.get("best_bid_at_fill")),
                    best_ask_at_fill=_pos_float(payload.get("best_ask_at_fill")),
                    queue_ahead_before=_opt_float(payload.get("queue_ahead_before")),
                    quote_age_ms=quote_age,
                )
            )
        elif kind == "external_cash_flow_record":
            if str(payload.get("income_type", "") or "").upper() != "FUNDING_FEE":
                continue
            income_id = str(payload.get("income_id", "") or "")
            if income_id and income_id in seen_income_ids:
                continue
            sym = str(payload.get("symbol", "") or "").upper()
            if sym_filter and sym and sym not in sym_filter:
                continue
            income_ms = _opt_float(payload.get("income_time_ms"))
            ts = (income_ms / 1000.0) if (income_ms is not None and income_ms > 0.0) else rec_ts
            if ts is None or not _in_window(ts, start_ts, end_ts):
                continue
            if income_id:
                seen_income_ids.add(income_id)
            if sym:
                symbols_seen.add(sym)
            funding_events.append(
                FundingEvent(
                    symbol=sym,
                    timestamp=float(ts),
                    amount=_float_or(payload.get("amount"), 0.0),
                    income_id=income_id,
                )
            )

    orders: list[NormalizedOrder] = []
    for entry in orders_agg.values():
        if not _in_window(entry["submit_time"], start_ts, end_ts):
            continue
        created_m = entry["created_m"]
        accept_m = entry["accept_m"]
        term_m = entry["terminal_m"]
        sub_to_acc = (
            (accept_m - created_m) * 1000.0
            if created_m is not None and accept_m is not None and accept_m >= created_m
            else None
        )
        resting_ms = (
            (term_m - accept_m) * 1000.0
            if entry["accepted"]
            and not entry["post_only_rejected"]
            and accept_m is not None
            and term_m is not None
            and term_m >= accept_m
            else None
        )
        if sub_to_acc is not None:
            latency_samples.append(
                LatencySample(
                    "order_submit_to_venue_ms",
                    sub_to_acc,
                    entry["symbol"],
                    entry["strategy_id"],
                    entry["submit_time"],
                )
            )
        orders.append(
            NormalizedOrder(
                client_oid=entry["client_oid"],
                symbol=entry["symbol"],
                strategy_id=entry["strategy_id"],
                side=entry["side"],
                order_type=entry["order_type"],
                time_in_force=entry["time_in_force"],
                is_post_only=entry["is_post_only"],
                is_rpi=entry["is_rpi"],
                price=entry["price"],
                qty=entry["qty"],
                filled_qty=entry["filled_qty"],
                avg_price=entry["avg_price"],
                submit_time=entry["submit_time"],
                accept_time=entry["accept_time"],
                terminal_time=entry["terminal_time"],
                cancel_request_time=entry["cancel_request_time"],
                accepted=entry["accepted"],
                post_only_rejected=entry["post_only_rejected"],
                terminal_status=entry["terminal_status"],
                terminal_reason=entry["terminal_reason"],
                submit_to_accept_ms=sub_to_acc,
                resting_time_ms=resting_ms,
            )
        )

    if latency_csv_path:
        latency_samples.extend(load_latency_csv(latency_csv_path, start_ts=start_ts, end_ts=end_ts))

    mid_series = (
        load_hdf5_mid_series(
            recording_dir, sorted(symbols_seen), start_ts=start_ts, end_ts=end_ts
        )
        if recording_dir
        else {}
    )
    return ScorecardDataset(
        source_kind="oms_journal",
        label=label or f"oms:{base_path.name}",
        run_id=str(getattr(journal, "journal_id", "") or ""),
        source_path=str(manifest_path),
        orders=tuple(orders),
        fills=tuple(fills),
        latency_samples=tuple(latency_samples),
        funding_events=tuple(funding_events),
        mid_series=mid_series,
        start_ts=start_ts,
        end_ts=end_ts,
    )


__all__ = [
    "from_oms_journal",
    "from_paper_database",
    "from_replay_json",
    "from_replay_result",
    "load_hdf5_mid_series",
    "load_latency_csv",
]
