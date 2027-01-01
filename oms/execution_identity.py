"""Parsing and compaction helpers for durable execution identities."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable


def canonical_execution_trade_key(
    execution_id: object,
) -> tuple[str, int] | None:
    """Return ``(symbol, trade_id)`` for ``VENUE:SYMBOL:TRADE_ID`` IDs."""

    normalized = str(execution_id or "")
    parts = normalized.split(":")
    if len(parts) != 3:
        return None
    venue, symbol, raw_trade_id = parts
    venue = venue.strip().upper()
    symbol = symbol.strip().upper()
    if not venue or not symbol:
        return None
    try:
        trade_id = int(raw_trade_id)
    except (TypeError, ValueError):
        return None
    if trade_id < 0 or str(trade_id) != raw_trade_id:
        return None
    return symbol, trade_id


def compact_execution_id_queue(
    execution_ids: set[str],
    order_queue: deque[str],
    *,
    max_size: int | None = None,
) -> int:
    """Deduplicate and align ``order_queue`` with ``execution_ids`` in place."""

    seen: set[str] = set()
    kept: list[str] = []
    for execution_id in order_queue:
        if execution_id in execution_ids and execution_id not in seen:
            seen.add(execution_id)
            kept.append(execution_id)
    if len(seen) < len(execution_ids):
        for execution_id in sorted(execution_ids - seen):
            kept.append(execution_id)
    order_queue.clear()
    order_queue.extend(kept)

    evicted = 0
    if max_size is not None and max_size > 0:
        while len(execution_ids) > max_size and order_queue:
            oldest = order_queue.popleft()
            if oldest in execution_ids:
                execution_ids.discard(oldest)
                evicted += 1
    return evicted


def remember_execution_id(
    execution_ids: set[str],
    order_queue: deque[str],
    execution_id: str,
    *,
    max_size: int,
) -> int:
    """Record ``execution_id`` with bounded FIFO eviction for streaming runs."""

    if max_size < 1:
        raise ValueError("max_size must be a positive integer")
    if not execution_id or execution_id in execution_ids:
        return 0
    execution_ids.add(execution_id)
    order_queue.append(execution_id)

    evicted = 0
    while len(execution_ids) > max_size and order_queue:
        oldest = order_queue.popleft()
        if oldest in execution_ids:
            execution_ids.discard(oldest)
            evicted += 1
    if len(order_queue) > max(max_size * 2, len(execution_ids) * 2 + 128):
        evicted += compact_execution_id_queue(
            execution_ids,
            order_queue,
            max_size=max_size,
        )
    return evicted


def discard_cursor_covered_execution_ids(
    execution_ids: set[str],
    *,
    symbol: str,
    trade_id: int,
    keep: Iterable[str] = (),
    order_queue: deque[str] | None = None,
) -> int:
    """Discard canonical IDs proven covered by a persisted REST cursor."""

    normalized_symbol = str(symbol or "").strip().upper()
    cursor = int(trade_id)
    if not normalized_symbol or cursor < 0:
        return 0
    keep_set = set(keep)
    covered = {
        execution_id
        for execution_id in execution_ids
        if (
            execution_id not in keep_set
            and (trade_key := canonical_execution_trade_key(execution_id))
            is not None
            and trade_key[0] == normalized_symbol
            and trade_key[1] <= cursor
        )
    }
    execution_ids.difference_update(covered)
    if order_queue is not None and covered:
        if not execution_ids:
            order_queue.clear()
        elif len(order_queue) > len(execution_ids) * 2 + 128:
            compact_execution_id_queue(execution_ids, order_queue)
    return len(covered)


def retain_cursor_uncovered_execution_ids(
    execution_ids: set[str],
    trade_cursors: dict[str, int],
) -> set[str]:
    """Return IDs which cannot be replaced by a recovered REST cursor."""

    retained = set()
    for execution_id in execution_ids:
        trade_key = canonical_execution_trade_key(execution_id)
        if trade_key is None:
            retained.add(execution_id)
            continue
        symbol, trade_id = trade_key
        if trade_id > int(trade_cursors.get(symbol, -1)):
            retained.add(execution_id)
    return retained


__all__ = [
    "canonical_execution_trade_key",
    "compact_execution_id_queue",
    "discard_cursor_covered_execution_ids",
    "remember_execution_id",
    "retain_cursor_uncovered_execution_ids",
]
