from __future__ import annotations

from collections import deque
from unittest.mock import patch

import pytest

from event.type import (
    ExchangeOrderUpdate,
    OrderIntent,
    OrderStatus,
    Side,
)
from oms.engine import OMS
from oms.execution_identity import (
    compact_execution_id_queue,
    discard_cursor_covered_execution_ids,
    remember_execution_id,
)
from oms.order import Order
from tests.test_oms_survivability import DummyEngine, DummyGateway


def _make_config() -> dict:
    return {
        "symbols": ["KORUUSDT"],
        "oms": {
            "journal_enabled": False,
            "replay_journal_on_startup": False,
            "tombstone_max": 20,
            "trade_tail_verification_enabled": True,
            "trade_tail_verification_delay_sec": 0.0,
            "trade_tail_verification_retry_sec": 0.0,
            "trade_tail_verification_attempts": 2,
        },
        "risk": {"active": False},
    }


def _make_order(client_oid: str, exchange_oid: str, volume: float = 1.0) -> Order:
    intent = OrderIntent(
        symbol="KORUUSDT",
        side=Side.BUY,
        price=100.0,
        volume=volume,
        strategy_id="alpha",
    )
    order = Order(client_oid, intent)
    order.exchange_oid = exchange_oid
    order.status = OrderStatus.NEW
    return order


def test_remember_execution_id_bounds_set_and_queue_with_fifo_eviction():
    execution_ids: set[str] = set()
    order_queue: deque[str] = deque()

    with pytest.raises(ValueError, match="positive integer"):
        remember_execution_id(execution_ids, order_queue, "a", max_size=0)

    for i in range(60):
        # 5-part synthetic IDs cannot be compacted by a numeric trade cursor.
        exec_id = f"BINANCE:KORUUSDT:ord-{i}:1700000000:{i}"
        remember_execution_id(execution_ids, order_queue, exec_id, max_size=20)
        assert len(execution_ids) <= 20
        assert len(order_queue) <= 20

    assert len(execution_ids) == 20
    assert len(order_queue) == 20
    assert "BINANCE:KORUUSDT:ord-0:1700000000:0" not in execution_ids
    assert "BINANCE:KORUUSDT:ord-59:1700000000:59" in execution_ids
    assert remember_execution_id(
        execution_ids,
        order_queue,
        "BINANCE:KORUUSDT:ord-59:1700000000:59",
        max_size=20,
    ) == 0


def test_discard_cursor_covered_keeps_expected_and_compacts_stale_queue():
    execution_ids = {f"BINANCE:KORUUSDT:{i}" for i in range(1, 301)}
    order_queue: deque[str] = deque(sorted(execution_ids))
    # Inject duplicates/stale items to exercise queue compaction threshold.
    order_queue.extend(f"BINANCE:KORUUSDT:stale-{i}" for i in range(200))

    removed = discard_cursor_covered_execution_ids(
        execution_ids,
        symbol="KORUUSDT",
        trade_id=295,
        keep=("BINANCE:KORUUSDT:100",),
        order_queue=order_queue,
    )
    assert removed == 294
    assert "BINANCE:KORUUSDT:100" in execution_ids
    assert "BINANCE:KORUUSDT:296" in execution_ids
    assert "BINANCE:KORUUSDT:1" not in execution_ids
    assert set(order_queue) == execution_ids
    assert len(order_queue) == len(execution_ids)

    compact_execution_id_queue(execution_ids, order_queue, max_size=3)
    assert len(execution_ids) == 3
    assert len(order_queue) == 3


def test_oms_record_execution_bounds_streaming_execution_ids():
    oms = OMS(DummyEngine(), DummyGateway(), _make_config())
    try:
        oms.EXECUTION_ID_MAX = 20
        for i in range(55):
            order = _make_order(f"c-{i}", f"e-{i}")
            # Mix numeric and 5-part synthetic IDs.
            update = ExchangeOrderUpdate(
                client_oid=order.client_oid,
                exchange_oid=order.exchange_oid,
                symbol="KORUUSDT",
                status="FILLED",
                filled_qty=1.0,
                filled_price=100.0,
                cum_filled_qty=1.0,
                update_time=1000.0 + i,
                seq=i + 1,
                trade_id=-1 if i % 2 == 0 else i + 1,
            )
            assert oms._record_execution(order, update, 1.0, 0.0) is True

        assert len(oms.execution_ids) == 20
        assert len(oms.execution_id_queue) == 20
        # Most recent ID is still deduplicated.
        last_order = _make_order("c-54", "e-54")
        dup_update = ExchangeOrderUpdate(
            client_oid=last_order.client_oid,
            exchange_oid=last_order.exchange_oid,
            symbol="KORUUSDT",
            status="FILLED",
            filled_qty=1.0,
            filled_price=100.0,
            cum_filled_qty=1.0,
            update_time=1054.0,
            seq=55,
            trade_id=-1,
        )
        assert oms._record_execution(last_order, dup_update, 1.0, 0.0) is False
    finally:
        oms.stop()


def test_oms_apply_exchange_trade_skips_unawaited_rest_confirmed_ids():
    gateway = DummyGateway()
    gateway.get_user_trades = lambda symbol, **kwargs: []
    oms = OMS(DummyEngine(), gateway, _make_config())
    try:
        order = _make_order("c-1", "ex-1")
        oms.order_store.add(order)
        oms.exchange_id_map["ex-1"] = order
        exec_id = "BINANCE:KORUUSDT:10"
        remember_execution_id(
            oms.execution_ids,
            oms.execution_id_queue,
            exec_id,
            max_size=oms.EXECUTION_ID_MAX,
        )

        ok = oms._apply_exchange_trade(
            {
                "symbol": "KORUUSDT",
                "id": 10,
                "orderId": "ex-1",
                "qty": "1.0",
                "price": "100.0",
                "time": 1_700_000_000_000,
            }
        )
        assert ok is True
        assert oms.rest_confirmed_execution_ids == set()
        assert exec_id not in oms.execution_ids
    finally:
        oms.stop()


def test_oms_trade_tail_verification_confirms_and_cleans_up_on_success_and_failure():
    gateway = DummyGateway()
    gateway.get_user_trades = lambda symbol, **kwargs: []
    oms = OMS(DummyEngine(), gateway, _make_config())
    try:
        # 1) Success path: expected ID is confirmed via _apply_exchange_trade and cleaned up.
        order = _make_order("c-tail-1", "ex-tail-1")
        oms.order_store.add(order)
        oms.exchange_id_map["ex-tail-1"] = order
        expected_ok = "BINANCE:KORUUSDT:101"
        remember_execution_id(
            oms.execution_ids,
            oms.execution_id_queue,
            expected_ok,
            max_size=oms.EXECUTION_ID_MAX,
        )

        def run_sync(_key, callback, *args, name="", delay_sec=0.0, **kwargs):
            del name, delay_sec
            callback(*args, **kwargs)
            return object()

        def backfill_confirming(*, symbols=None, end_time_ms=None):
            return oms._apply_exchange_trade(
                {
                    "symbol": "KORUUSDT",
                    "id": 101,
                    "orderId": "ex-tail-1",
                    "qty": "1.0",
                    "price": "100.0",
                    "time": 1_700_000_000_000,
                }
            )

        with (
            patch.object(oms, "_submit_background_task", side_effect=run_sync),
            patch.object(oms, "_backfill_trade_history", side_effect=backfill_confirming),
        ):
            assert oms._schedule_trade_tail_verification(
                "KORUUSDT",
                trade_id=101,
                reason="test_ok",
            )
        assert oms.rest_confirmed_execution_ids == set()
        assert "KORUUSDT" not in oms.trade_tail_expected_ids
        assert "KORUUSDT" not in oms.trade_tail_verification_inflight

        # 2) Failure/timeout path: partial confirmed ID is cleaned up in finally.
        expected_fail_a = "BINANCE:KORUUSDT:201"
        expected_fail_b = "BINANCE:KORUUSDT:202"
        oms.trade_tail_expected_ids["KORUUSDT"] = {expected_fail_a, expected_fail_b}
        oms.rest_confirmed_execution_ids.add(expected_fail_a)
        with (
            patch.object(oms, "_submit_background_task", side_effect=run_sync),
            patch.object(oms, "_backfill_trade_history", return_value=False),
            patch.object(oms, "trigger_reconcile") as trigger_reconcile,
        ):
            assert oms._schedule_trade_tail_verification(
                "KORUUSDT",
                trade_id=202,
                reason="test_fail",
            )
        trigger_reconcile.assert_called_once()
        assert oms.rest_confirmed_execution_ids == set()
        assert "KORUUSDT" not in oms.trade_tail_expected_ids
        assert "KORUUSDT" not in oms.trade_tail_verification_inflight

        # 3) Rejected submission path: handle is None clears expected and confirmed IDs.
        oms.rest_confirmed_execution_ids.add("BINANCE:KORUUSDT:301")
        with patch.object(oms, "_submit_background_task", return_value=None):
            assert not oms._schedule_trade_tail_verification(
                "KORUUSDT",
                trade_id=301,
                reason="test_rejected",
            )
        assert oms.rest_confirmed_execution_ids == set()
        assert "KORUUSDT" not in oms.trade_tail_expected_ids
        assert "KORUUSDT" not in oms.trade_tail_verification_inflight
    finally:
        oms.stop()


def test_oms_advance_trade_cursor_compacts_execution_and_rest_confirmed_ids():
    oms = OMS(DummyEngine(), DummyGateway(), _make_config())
    try:
        for tid in (1, 2, 3, 4):
            remember_execution_id(
                oms.execution_ids,
                oms.execution_id_queue,
                f"BINANCE:KORUUSDT:{tid}",
                max_size=oms.EXECUTION_ID_MAX,
            )
        oms.rest_confirmed_execution_ids.update(
            {"BINANCE:KORUUSDT:1", "BINANCE:KORUUSDT:2", "BINANCE:KORUUSDT:3"}
        )
        oms.trade_tail_expected_ids["KORUUSDT"] = {"BINANCE:KORUUSDT:2"}

        assert oms._advance_trade_cursor("KORUUSDT", 2, 1000.0, source="rest_backfill")
        assert oms.execution_ids == {"BINANCE:KORUUSDT:3", "BINANCE:KORUUSDT:4"}
        assert oms.rest_confirmed_execution_ids == {
            "BINANCE:KORUUSDT:2",
            "BINANCE:KORUUSDT:3",
        }
    finally:
        oms.stop()
