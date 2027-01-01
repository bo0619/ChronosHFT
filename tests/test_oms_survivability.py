import logging
import math
import os
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import patch

from data.cache import data_cache

if "requests" not in sys.modules:
    requests_stub = types.ModuleType("requests")
    requests_stub.get = lambda *args, **kwargs: None
    requests_stub.Session = lambda *args, **kwargs: None
    requests_stub.Request = object
    sys.modules["requests"] = requests_stub

from event.type import (
    Event,
    ExchangeAccountUpdate,
    ExchangeOrderUpdate,
    ExecutionPolicy,
    EVENT_EXCHANGE_ACCOUNT_UPDATE,
    EVENT_EXCHANGE_ORDER_UPDATE,
    EVENT_ACCOUNT_UPDATE,
    EVENT_ORDER_UPDATE,
    LifecycleState,
    OMSCapabilityMode,
    OrderIntent,
    OrderStatus,
    Side,
)
from infrastructure.system_health import handle_system_health_event
from infrastructure.single_writer_fence import (
    SingleWriterFence,
    SingleWriterFenceError,
)
from infrastructure.truth_monitor import TruthMonitor
from oms.engine import OMS
from risk.venue_dms import VenueDMSController
from oms.exchange_snapshot import ExchangeTruthSnapshot
from oms.journal import (
    decode_legacy_journal,
    JournalCorruptionError,
    JournalWriteError,
    OMSJournal,
)
from oms.order import Order
from strategy.base import StrategyTemplate


class DummyEngine:
    def __init__(self):
        self.events = []

    def put(self, event):
        self.events.append(event)

    def register(self, _event_type, _handler):
        return None


class DummyGateway:
    def __init__(self):
        self.gateway_name = "BINANCE"
        self.open_orders = []
        self.positions = []
        self.account = {
            "totalWalletBalance": "1000",
            "totalInitialMargin": "0",
        }
        self.cancelled_symbols = []
        self.cancel_requests = []
        self.sent_orders = []
        self.cancel_response = None
        self.dead_man_requests = []
        self.dead_man_status_code = 200
        self.cancel_all_status_code = 200

    def send_order(self, req, client_oid):
        self.sent_orders.append((req, client_oid))
        return f"ex-order-{len(self.sent_orders)}"

    def cancel_order(self, req):
        self.cancel_requests.append(req)
        return self.cancel_response

    def cancel_all_orders(self, symbol):
        self.cancelled_symbols.append(symbol)
        return types.SimpleNamespace(
            status_code=self.cancel_all_status_code,
            json=lambda: {},
        )

    def set_countdown_cancel_all(self, symbol, countdown_time_ms):
        self.dead_man_requests.append((symbol, countdown_time_ms))
        return types.SimpleNamespace(status_code=self.dead_man_status_code)

    def get_account_info(self):
        return self.account

    def get_all_positions(self):
        return self.positions

    def get_open_orders(self):
        return self.open_orders


class DummyRiskController:
    def __init__(self):
        self.reasons = []

    def trigger_kill_switch(self, reason):
        self.reasons.append(reason)


class DummyScopedOms:
    def __init__(self):
        self.gateway = types.SimpleNamespace(gateway_name="BINANCE")
        self.symbol_freezes = []
        self.venue_freezes = []
        self.strategy_freezes = []
        self.cleared_symbols = []
        self.cleared_venues = []
        self.venue_verifications = []
        self.orderbook_clears = []

    def freeze_symbol(self, symbol, reason, cancel_active_orders=True):
        self.symbol_freezes.append((symbol, reason, cancel_active_orders))

    def clear_symbol_freeze(self, symbol, reason=""):
        self.cleared_symbols.append((symbol, reason))

    def clear_orderbook_freeze(self, symbol, recovery_token, reason=""):
        self.orderbook_clears.append((symbol, recovery_token, reason))
        return True

    def freeze_venue(self, venue, reason, cancel_active_orders=True):
        self.venue_freezes.append((venue, reason, cancel_active_orders))

    def clear_venue_freeze(self, venue, reason=""):
        self.cleared_venues.append((venue, reason))

    def request_venue_recovery_verification(self, venue, reason=""):
        self.venue_verifications.append((venue, reason))
        return True

    def freeze_strategy(self, strategy_id, reason, symbol="", cancel_active_orders=True):
        self.strategy_freezes.append((strategy_id, symbol, reason, cancel_active_orders))


class DummyResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


class OMSSurvivabilityTests(unittest.TestCase):
    def make_config(self):
        return {
            "symbols": ["BTCUSDT"],
            "account": {
                "initial_balance_usdt": 1000.0,
                "leverage": 10,
            },
            "backtest": {
                "taker_fee": 0.0,
                "maker_fee": 0.0,
            },
            "oms": {
                "journal_enabled": False,
                "replay_journal_on_startup": False,
            },
            "risk": {
                "limits": {
                    "max_pos_notional": 5000.0,
                }
            },
        }

    def make_journaled_config(self, journal_path):
        config = self.make_config()
        config["oms"] = {
            "journal_enabled": True,
            "replay_journal_on_startup": True,
            "journal_path": journal_path,
        }
        return config

    def test_single_writer_fence_rejects_second_owner_and_releases(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            fence_path = os.path.join(temp_dir, "oms.lock")
            first = SingleWriterFence(
                fence_path,
                owner_metadata={"component": "writer-one"},
            )
            second = SingleWriterFence(
                fence_path,
                owner_metadata={"component": "writer-two"},
            )
            self.assertTrue(first.acquire())
            self.assertTrue(first.health_snapshot()["held"])

            with self.assertRaisesRegex(
                SingleWriterFenceError,
                "writer-one",
            ):
                second.acquire()

            self.assertTrue(first.release())
            self.assertTrue(second.acquire())
            self.assertTrue(second.release())

    def test_oms_holds_single_writer_fence_until_stop(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config = self.make_config()
            config["oms"]["single_writer_fence"] = {
                "enabled": True,
                "path": os.path.join(temp_dir, "oms.lock"),
            }
            first = OMS(DummyEngine(), DummyGateway(), config)
            try:
                with self.assertRaises(SingleWriterFenceError):
                    OMS(DummyEngine(), DummyGateway(), config)
            finally:
                first.stop()

            replacement = OMS(DummyEngine(), DummyGateway(), config)
            replacement.stop()

    def test_filled_close_books_realized_pnl_into_balance(self):
        gateway = DummyGateway()
        oms = OMS(DummyEngine(), gateway, self.make_config())
        try:
            oms.exposure.force_sync("BTCUSDT", 1.0, 100.0)
            oms.account.force_sync(1000.0, 0.0)

            intent = OrderIntent(
                "test",
                "BTCUSDT",
                Side.SELL,
                90.0,
                1.0,
                is_post_only=False,
                policy=ExecutionPolicy.AGGRESSIVE,
            )
            order = Order("oid-close", intent)
            order.mark_submitting()
            order.mark_pending_ack("ex-close")
            order.mark_new("ex-close", update_time=1.0, seq=1)
            oms.order_store.add(order)
            oms.exchange_id_map[order.exchange_oid] = order

            update = ExchangeOrderUpdate(
                client_oid="oid-close",
                exchange_oid="ex-close",
                symbol="BTCUSDT",
                status="FILLED",
                filled_qty=1.0,
                filled_price=90.0,
                cum_filled_qty=1.0,
                update_time=2.0,
                seq=2,
                trade_id=1,
            )

            oms._apply_event(Event(EVENT_EXCHANGE_ORDER_UPDATE, update))

            self.assertAlmostEqual(oms.account.balance, 990.0)
            self.assertAlmostEqual(oms.account.equity, 990.0)
            self.assertAlmostEqual(oms.exposure.net_positions["BTCUSDT"], 0.0)
        finally:
            oms.stop()

    def test_nonfinite_exchange_fill_is_quarantined_before_state_mutation(self):
        gateway = DummyGateway()
        oms = OMS(DummyEngine(), gateway, self.make_config())
        try:
            oms.state = LifecycleState.LIVE
            oms._sync_capability_mode("test_live")
            order = Order(
                "oid-nan-fill",
                OrderIntent(
                    "alpha",
                    "BTCUSDT",
                    Side.BUY,
                    100.0,
                    1.0,
                ),
            )
            order.mark_submitting()
            order.mark_pending_ack("ex-nan-fill")
            order.mark_new("ex-nan-fill", update_time=1.0, seq=1)
            oms.order_store.add(order)
            oms.exchange_id_map[order.exchange_oid] = order
            oms.exposure.update_open_orders(oms.orders)
            queued = []
            oms._queue_reconcile_request_locked = (
                lambda reason, suspicious_oid="": queued.append(
                    (reason, suspicious_oid)
                )
            )

            oms._apply_event(
                Event(
                    EVENT_EXCHANGE_ORDER_UPDATE,
                    ExchangeOrderUpdate(
                        client_oid=order.client_oid,
                        exchange_oid=order.exchange_oid,
                        symbol="BTCUSDT",
                        status="PARTIALLY_FILLED",
                        filled_qty=1.0,
                        filled_price=float("nan"),
                        cum_filled_qty=1.0,
                        update_time=2.0,
                        seq=2,
                        trade_id=17,
                    ),
                )
            )

            self.assertEqual(order.status, OrderStatus.NEW)
            self.assertEqual(order.filled_volume, 0.0)
            self.assertEqual(order.cumulative_cost, 0.0)
            self.assertTrue(math.isfinite(order.avg_price))
            self.assertEqual(oms.exposure.net_positions["BTCUSDT"], 0.0)
            self.assertEqual(oms.execution_ids, set())
            self.assertEqual(oms.state, LifecycleState.FROZEN)
            self.assertIn("filled_price:not_finite", oms.last_freeze_reason)
            self.assertEqual(queued[-1][1], order.client_oid)
        finally:
            oms.stop()

    def test_unsupported_exchange_status_is_quarantined(self):
        oms = OMS(DummyEngine(), DummyGateway(), self.make_config())
        try:
            oms.state = LifecycleState.LIVE
            oms._sync_capability_mode("test_live")
            order = Order(
                "oid-unknown-status",
                OrderIntent(
                    "alpha",
                    "BTCUSDT",
                    Side.BUY,
                    100.0,
                    1.0,
                ),
            )
            order.mark_submitting()
            order.mark_pending_ack("ex-unknown-status")
            order.mark_new("ex-unknown-status", update_time=1.0, seq=1)
            oms.order_store.add(order)
            oms.exchange_id_map[order.exchange_oid] = order
            queued = []
            oms._queue_reconcile_request_locked = (
                lambda reason, suspicious_oid="": queued.append(
                    (reason, suspicious_oid)
                )
            )

            oms._apply_event(
                Event(
                    EVENT_EXCHANGE_ORDER_UPDATE,
                    ExchangeOrderUpdate(
                        client_oid=order.client_oid,
                        exchange_oid=order.exchange_oid,
                        symbol="BTCUSDT",
                        status="PENDING_MAGIC",
                        filled_qty=0.0,
                        filled_price=0.0,
                        cum_filled_qty=0.0,
                        update_time=2.0,
                        seq=2,
                    ),
                )
            )

            self.assertEqual(order.status, OrderStatus.NEW)
            self.assertEqual(oms.state, LifecycleState.FROZEN)
            self.assertIn(
                "status:unsupported:PENDING_MAGIC",
                oms.last_freeze_reason,
            )
            self.assertEqual(queued[-1][1], order.client_oid)
        finally:
            oms.stop()

    def test_order_rejects_nonfinite_direct_fill(self):
        order = Order(
            "oid-direct-nan",
            OrderIntent(
                "alpha",
                "BTCUSDT",
                Side.BUY,
                100.0,
                1.0,
            ),
        )
        order.mark_submitting()
        order.mark_pending_ack("ex-direct-nan")
        order.mark_new("ex-direct-nan")

        for quantity, price in (
            (float("nan"), 100.0),
            (1.0, float("nan")),
            (1.0, float("inf")),
        ):
            with self.subTest(quantity=quantity, price=price):
                with self.assertRaises(ValueError):
                    order.add_fill(quantity, price)
                self.assertEqual(order.filled_volume, 0.0)
                self.assertEqual(order.cumulative_cost, 0.0)

    def test_internal_account_and_exposure_ledgers_reject_nonfinite_truth(self):
        oms = OMS(DummyEngine(), DummyGateway(), self.make_config())
        try:
            original_balance = oms.account.balance
            with self.assertRaises(ValueError):
                oms.account.force_sync(float("nan"), 0.0)
            self.assertEqual(oms.account.balance, original_balance)
            self.assertFalse(oms.account.exchange_balance_synced)

            with self.assertRaises(ValueError):
                oms.exposure.force_sync(
                    "BTCUSDT",
                    float("nan"),
                    100.0,
                )
            self.assertEqual(oms.exposure.net_positions["BTCUSDT"], 0.0)
        finally:
            oms.stop()

    def test_nonfinite_exchange_account_update_is_quarantined(self):
        oms = OMS(DummyEngine(), DummyGateway(), self.make_config())
        try:
            oms.state = LifecycleState.LIVE
            oms._sync_capability_mode("test_live")
            oms.account.force_sync(
                1000.0,
                0.0,
                available=900.0,
                asset="USDT",
            )
            oms.exposure.force_sync("BTCUSDT", 0.5, 100.0)
            queued = []
            oms._queue_reconcile_request_locked = (
                lambda reason, suspicious_oid="": queued.append(
                    (reason, suspicious_oid)
                )
            )

            oms.on_exchange_account_update(
                Event(
                    EVENT_ACCOUNT_UPDATE,
                    ExchangeAccountUpdate(
                        asset="USDT",
                        wallet_balance=float("nan"),
                        available_balance=800.0,
                        balances={
                            "USDT": {
                                "wallet_balance": float("nan"),
                                "available_balance": 800.0,
                            }
                        },
                        positions={
                            "BTCUSDT": {
                                "volume": 1.0,
                                "entry_price": 101.0,
                            }
                        },
                        reason="ORDER",
                        event_time=2.0,
                    ),
                )
            )

            self.assertEqual(oms.account.balance, 1000.0)
            self.assertEqual(
                oms.exposure.net_positions["BTCUSDT"],
                0.5,
            )
            self.assertEqual(oms.state, LifecycleState.FROZEN)
            self.assertIn("wallet_balance:not_finite", oms.last_freeze_reason)
            self.assertTrue(queued)
        finally:
            oms.stop()

    def test_order_validator_rejects_nonfinite_price_and_volume(self):
        oms = OMS(DummyEngine(), DummyGateway(), self.make_config())
        try:
            for price, volume in (
                (float("nan"), 1.0),
                (100.0, float("nan")),
                (float("inf"), 1.0),
                (100.0, float("inf")),
            ):
                with self.subTest(price=price, volume=volume):
                    accepted, reason = oms.validator.validate_params(
                        OrderIntent(
                            "alpha",
                            "BTCUSDT",
                            Side.BUY,
                            price,
                            volume,
                        )
                    )
                    self.assertFalse(accepted)
                    self.assertEqual(
                        reason,
                        "non_finite_price_or_volume",
                    )
        finally:
            oms.stop()

    def test_rest_truth_rejects_nonfinite_order_and_trade_rows(self):
        oms = OMS(DummyEngine(), DummyGateway(), self.make_config())
        try:
            self.assertFalse(
                oms._apply_exchange_order_snapshot(
                    {
                        "symbol": "BTCUSDT",
                        "orderId": "ex-rest-nan",
                        "clientOrderId": "oid-rest-nan",
                        "side": "BUY",
                        "status": "NEW",
                        "origQty": "1",
                        "executedQty": float("nan"),
                        "price": "100",
                        "avgPrice": "0",
                        "updateTime": 2000,
                    }
                )
            )
            self.assertNotIn("oid-rest-nan", oms.orders)

            self.assertFalse(
                oms._apply_exchange_trade(
                    {
                        "symbol": "BTCUSDT",
                        "id": 71,
                        "orderId": "ex-rest-nan",
                        "qty": float("nan"),
                        "price": "100",
                        "commission": "0",
                        "realizedPnl": "0",
                        "time": 2000,
                    }
                )
            )
            self.assertEqual(oms.execution_ids, set())
        finally:
            oms.stop()

    def test_trade_history_baseline_rejects_non_list_response(self):
        gateway = DummyGateway()
        gateway.get_user_trades = lambda *_args, **_kwargs: {
            "code": -1000
        }
        oms = OMS(DummyEngine(), gateway, self.make_config())
        try:
            self.assertFalse(
                oms._prime_trade_history_baseline(
                    2000,
                    symbols={"BTCUSDT"},
                )
            )
            self.assertEqual(oms.trade_cursors, {})
        finally:
            oms.stop()

    def test_journal_rejects_nonfinite_json_on_write_and_read(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            journal_path = os.path.join(temp_dir, "oms_journal.jsonl")
            config = self.make_journaled_config(journal_path)
            journal = OMSJournal(config)

            with self.assertRaises(JournalWriteError):
                journal.append("invalid", {"fill_price": float("nan")})
            self.assertFalse(os.path.exists(journal_path))

            with open(journal_path, "w", encoding="utf-8") as journal_file:
                journal_file.write('{"kind":"invalid","fill_price":NaN}\n')

            with self.assertRaises(JournalCorruptionError):
                decode_legacy_journal(journal_path)

            with self.assertRaisesRegex(
                JournalCorruptionError,
                "mixed v3 and legacy layouts",
            ):
                OMSJournal(config)

    def test_journal_replay_rejects_string_encoded_nonfinite_amount(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            journal_path = os.path.join(temp_dir, "oms_journal.jsonl")
            config = self.make_journaled_config(journal_path)
            journal = OMSJournal(config)
            journal.append(
                "external_cash_flow_record",
                {
                    "income_id": "TRANSFER:bad",
                    "amount": "NaN",
                },
            )

            with self.assertRaises(JournalCorruptionError):
                OMS(DummyEngine(), DummyGateway(), config)

    def test_order_recovery_rejects_string_encoded_nonfinite_state(self):
        order = Order(
            "oid-record-nan",
            OrderIntent(
                "alpha",
                "BTCUSDT",
                Side.BUY,
                100.0,
                1.0,
            ),
        )
        record = order.to_record()
        record["filled_volume"] = "NaN"

        with self.assertRaisesRegex(ValueError, "non-finite"):
            Order.from_record(record)

    def test_full_reset_halts_if_remote_open_orders_survive_cancel_all(self):
        gateway = DummyGateway()
        gateway.open_orders = [
            {
                "symbol": "BTCUSDT",
                "orderId": 123,
                "clientOrderId": "orphan-1",
                "side": "BUY",
            }
        ]
        gateway.positions = []
        oms = OMS(DummyEngine(), gateway, self.make_config())
        try:
            oms._perform_full_reset()
            self.assertEqual(oms.state, LifecycleState.HALTED)
            self.assertIn("BTCUSDT", gateway.cancelled_symbols)
        finally:
            oms.stop()

    def test_reconcile_resets_on_orphan_remote_open_order(self):
        gateway = DummyGateway()
        gateway.positions = []
        gateway.open_orders = [
            {
                "symbol": "BTCUSDT",
                "orderId": 456,
                "clientOrderId": "ghost-456",
                "side": "SELL",
            }
        ]
        oms = OMS(DummyEngine(), gateway, self.make_config())
        try:
            called = []
            oms._perform_full_reset = lambda: called.append("reset")
            oms._execute_reconcile(None)
            self.assertEqual(called, ["reset"])
        finally:
            oms.stop()

    def test_idle_stablecoin_does_not_move_balance_or_force_reset(self):
        # Binance single-asset mode, which live requires: totalWalletBalance
        # covers USDT only, while assets also lists the idle USDC.
        for symbols, expected_balance in (
            (["BTCUSDT"], 1000.0),
            (["BTCUSDT", "ETHUSDC"], 1500.0),
        ):
            with self.subTest(symbols=symbols):
                gateway = DummyGateway()
                gateway.account = {
                    "totalWalletBalance": "1000",
                    "totalInitialMargin": "0",
                    "availableBalance": "1000",
                    "assets": [
                        {"asset": "USDT", "walletBalance": "1000", "availableBalance": "1000"},
                        {"asset": "USDC", "walletBalance": "500", "availableBalance": "500"},
                    ],
                }
                config = self.make_config()
                config["symbols"] = symbols
                oms = OMS(DummyEngine(), gateway, config)
                try:
                    oms.halt_system("operator_test")
                    self.assertTrue(oms.rearm_system("operator_ack"))
                    self.assertAlmostEqual(oms.account.balance, expected_balance)

                    # A USDT-M fill only carries the USDT row.
                    oms.on_exchange_account_update(
                        Event(
                            EVENT_EXCHANGE_ACCOUNT_UPDATE,
                            ExchangeAccountUpdate(
                                asset="USDT",
                                wallet_balance=1000.0,
                                available_balance=1000.0,
                                balances={
                                    "USDT": {
                                        "wallet_balance": 1000.0,
                                        "available_balance": 1000.0,
                                    }
                                },
                                positions={},
                                reason="ORDER",
                                event_time=time.time() + 1.0,
                            ),
                        )
                    )
                    self.assertAlmostEqual(oms.account.balance, expected_balance)

                    resets = []
                    oms._perform_full_reset = lambda resets=resets: resets.append("reset")
                    oms.state = LifecycleState.RECONCILING
                    oms._sync_capability_mode("test_reconcile")
                    oms._execute_reconcile(None)

                    self.assertEqual(resets, [])
                    self.assertEqual(oms.state, LifecycleState.LIVE)
                finally:
                    oms.stop()

    def test_stable_snapshot_rejects_nonfinite_account_truth(self):
        gateway = DummyGateway()
        gateway.account["totalWalletBalance"] = float("nan")
        oms = OMS(DummyEngine(), gateway, self.make_config())
        try:
            with self.assertRaisesRegex(ValueError, "not finite"):
                oms._capture_stable_exchange_snapshot()
        finally:
            oms.stop()

    def test_stable_snapshot_rejects_nonfinite_position_truth(self):
        gateway = DummyGateway()
        gateway.positions = [
            {
                "symbol": "BTCUSDT",
                "positionAmt": float("nan"),
                "entryPrice": 100.0,
                "positionSide": "BOTH",
            }
        ]
        oms = OMS(DummyEngine(), gateway, self.make_config())
        try:
            with self.assertRaisesRegex(ValueError, "not finite"):
                oms._capture_stable_exchange_snapshot()
        finally:
            oms.stop()

    def test_full_reset_imports_but_halts_on_off_config_position(self):
        gateway = DummyGateway()
        oms = OMS(DummyEngine(), gateway, self.make_config())
        snapshot = ExchangeTruthSnapshot(
            open_orders=[],
            account={
                "totalWalletBalance": "1000",
                "totalInitialMargin": "10",
                "availableBalance": "990",
                "totalMaintMargin": "1",
                "totalMarginBalance": "1000",
            },
            positions=[
                {
                    "symbol": "ETHUSDT",
                    "positionAmt": "0.5",
                    "entryPrice": "2000",
                }
            ],
            signature=(),
            capture_started_ms=900.0,
            account_floor=1.0,
            positions_floor=1.0,
            end_time_ms=1000.0,
            attempt=1,
        )
        try:
            oms._ensure_venue_dead_man_switch_armed = lambda *_args: True
            oms.query_open_orders = lambda: []
            oms._cancel_all_orders_unchecked = lambda *_args, **_kwargs: True
            oms._capture_stable_exchange_snapshot = lambda **_kwargs: snapshot
            oms._prime_trade_history_baseline = lambda *_args, **_kwargs: True
            oms._backfill_trade_history = lambda *_args, **_kwargs: True

            oms._perform_full_reset()

            self.assertEqual(oms.state, LifecycleState.HALTED)
            self.assertTrue(oms.manual_rearm_required)
            self.assertEqual(oms.exposure.net_positions["ETHUSDT"], 0.5)
            self.assertIn("Off-config nonzero positions", oms.last_halt_reason)
        finally:
            oms.stop()

    def test_full_reset_completion_cannot_overwrite_newer_halt(self):
        gateway = DummyGateway()
        oms = OMS(DummyEngine(), gateway, self.make_config())
        snapshot = ExchangeTruthSnapshot(
            open_orders=[],
            account={
                "totalWalletBalance": "1000",
                "totalInitialMargin": "0",
                "availableBalance": "1000",
                "totalMaintMargin": "0",
                "totalMarginBalance": "1000",
            },
            positions=[],
            signature=(),
            capture_started_ms=900.0,
            account_floor=1.0,
            positions_floor=1.0,
            end_time_ms=1000.0,
            attempt=1,
        )
        try:
            oms._ensure_venue_dead_man_switch_armed = lambda *_args: True
            oms.query_open_orders = lambda: []
            oms._cancel_all_orders_unchecked = lambda *_args, **_kwargs: True
            oms._capture_stable_exchange_snapshot = lambda **_kwargs: snapshot
            oms._prime_trade_history_baseline = lambda *_args, **_kwargs: True
            oms._backfill_trade_history = lambda *_args, **_kwargs: True
            halt_injected = False

            def halt_before_commit(_symbol):
                nonlocal halt_injected
                if not halt_injected:
                    halt_injected = True
                    oms.halt_system("newer reset halt")

            oms._emit_position_update = halt_before_commit

            oms._perform_full_reset()

            self.assertEqual(oms.state, LifecycleState.HALTED)
            self.assertTrue(oms.manual_rearm_required)
            self.assertEqual(oms.last_halt_reason, "newer reset halt")
        finally:
            oms.stop()

    def test_manual_rearm_requires_explicit_reset_path(self):
        gateway = DummyGateway()
        gateway.account = {
            "totalWalletBalance": "1125",
            "totalInitialMargin": "0",
            "availableBalance": "1050",
            "assets": [
                {
                    "asset": "USDT",
                    "walletBalance": "1000",
                    "availableBalance": "950",
                },
                {
                    "asset": "USDC",
                    "walletBalance": "125",
                    "availableBalance": "100",
                },
            ],
        }
        engine = DummyEngine()
        oms = OMS(engine, gateway, self.make_config())
        try:
            intent = OrderIntent(
                "test",
                "BTCUSDT",
                Side.BUY,
                100.0,
                1.0,
            )
            order = Order("rearm-order", intent)
            order.mark_submitting()
            order.mark_pending_ack("exchange-rearm-order")
            order.mark_new("exchange-rearm-order")
            oms.order_store.add(order)
            oms.exchange_id_map[order.exchange_oid] = order

            strategy = StrategyTemplate(
                engine,
                oms,
                name="test",
                reference_data=object(),
            )
            strategy.active_orders[order.client_oid] = intent
            oms.halt_system("operator_test")

            self.assertEqual(oms.state, LifecycleState.HALTED)
            self.assertTrue(oms.manual_rearm_required)

            rearmed = oms.rearm_system("operator_ack")

            self.assertTrue(rearmed)
            self.assertEqual(oms.state, LifecycleState.LIVE)
            self.assertFalse(oms.manual_rearm_required)
            terminal_updates = [
                event.data
                for event in engine.events
                if event.type == EVENT_ORDER_UPDATE
                and event.data.client_oid == order.client_oid
            ]
            self.assertEqual(len(terminal_updates), 1)
            self.assertEqual(terminal_updates[0].status, OrderStatus.CANCELLED)
            strategy.on_order(terminal_updates[0])
            self.assertNotIn(order.client_oid, strategy.active_orders)
            self.assertIn(order.client_oid, oms.terminated_oids)
            self.assertIn(order.exchange_oid, oms.terminated_oids)
            self.assertEqual(
                oms.account.balances,
                {"USDT": 1000.0, "USDC": 125.0},
            )
        finally:
            oms.stop()

    def test_symbol_freeze_blocks_new_orders_without_halting_account(self):
        gateway = DummyGateway()
        oms = OMS(DummyEngine(), gateway, self.make_config())
        try:
            oms.state = LifecycleState.LIVE
            oms.freeze_symbol("BTCUSDT", "latency:test")

            result = oms.submit_order(
                OrderIntent(
                    "test",
                    "BTCUSDT",
                    Side.BUY,
                    100.0,
                    1.0,
                )
            )

            self.assertFalse(result.accepted)
            self.assertIn("symbol_frozen", result.reason)
            self.assertEqual(oms.state, LifecycleState.LIVE)
        finally:
            oms.stop()

    def test_stale_symbol_epoch_cannot_clear_newer_guard(self):
        gateway = DummyGateway()
        oms = OMS(DummyEngine(), gateway, self.make_config())
        try:
            first_epoch = oms.freeze_symbol(
                "BTCUSDT",
                "latency:first",
                cancel_active_orders=False,
            )
            second_epoch = oms.freeze_symbol(
                "BTCUSDT",
                "truth_plane:newer",
                cancel_active_orders=False,
            )

            self.assertTrue(
                oms.clear_symbol_freeze(
                    "BTCUSDT",
                    reason="stale recovery",
                    expected_epoch=first_epoch,
                    expected_reason="latency:first",
                )
            )
            self.assertEqual(
                oms.get_symbol_freeze_reason("BTCUSDT"),
                "truth_plane:newer",
            )
            self.assertTrue(
                oms.clear_symbol_freeze(
                    "BTCUSDT",
                    reason="current recovery",
                    expected_epoch=second_epoch,
                    expected_reason="truth_plane:newer",
                )
            )
        finally:
            oms.stop()

    def test_independent_symbol_guard_owners_must_each_recover(self):
        oms = OMS(DummyEngine(), DummyGateway(), self.make_config())
        try:
            book_epoch = oms.freeze_symbol(
                "BTCUSDT",
                "system_health:FATAL_GAP:41",
                cancel_active_orders=False,
            )
            latency_epoch = oms.freeze_symbol(
                "BTCUSDT",
                "latency:250ms>100ms",
                cancel_active_orders=False,
            )

            self.assertTrue(
                oms.clear_symbol_freeze(
                    "BTCUSDT",
                    reason="latency recovered",
                    expected_epoch=latency_epoch,
                    expected_reason="latency:250ms>100ms",
                )
            )
            self.assertEqual(
                oms.get_symbol_freeze_reason("BTCUSDT"),
                "system_health:FATAL_GAP:41",
            )
            self.assertEqual(
                oms.get_symbol_freeze_epoch("BTCUSDT"),
                book_epoch,
            )
            self.assertTrue(oms.clear_orderbook_freeze("BTCUSDT", "41"))
            self.assertEqual(oms.get_symbol_freeze_reason("BTCUSDT"), "")
        finally:
            oms.stop()

    def test_order_truth_resolver_only_clears_its_own_order(self):
        oms = OMS(DummyEngine(), DummyGateway(), self.make_config())
        try:
            oms.freeze_symbol(
                "BTCUSDT",
                "order_truth:submit_unknown:order-a",
                cancel_active_orders=False,
            )
            oms.freeze_symbol(
                "BTCUSDT",
                "order_truth:cancel_unknown:order-b",
                cancel_active_orders=False,
            )

            oms._clear_order_truth_guard("BTCUSDT", "order-a")

            owners = oms.get_symbol_freeze_owners("BTCUSDT")
            self.assertNotIn("order_truth:order-a", owners)
            self.assertEqual(
                owners["order_truth:order-b"]["reason"],
                "order_truth:cancel_unknown:order-b",
            )
        finally:
            oms.stop()

    def test_transient_cleanup_snapshot_cannot_clear_reasserted_guard(self):
        oms = OMS(DummyEngine(), DummyGateway(), self.make_config())
        try:
            oms.freeze_symbol(
                "BTCUSDT",
                "truth_plane:position_mismatch:old",
                cancel_active_orders=False,
            )
            with oms.lock:
                snapshot = oms._capture_guard_cleanup_snapshot_locked(
                    prefixes=("truth_plane:",)
                )
            oms.freeze_symbol(
                "BTCUSDT",
                "truth_plane:position_mismatch:new",
                cancel_active_orders=False,
            )

            self.assertEqual(
                oms.clear_transient_guards(
                    prefixes=("truth_plane:",),
                    guard_snapshot=snapshot,
                ),
                0,
            )
            self.assertEqual(
                oms.get_symbol_freeze_reason("BTCUSDT"),
                "truth_plane:position_mismatch:new",
            )
        finally:
            oms.stop()

    def test_reconcile_start_cannot_overwrite_concurrent_halt(self):
        oms = OMS(DummyEngine(), DummyGateway(), self.make_config())
        try:
            oms.state = LifecycleState.LIVE
            oms._sync_capability_mode("test_live")

            def halt_during_freeze(*_args, **_kwargs):
                oms.halt_system("newer halt")

            oms.freeze_system = halt_during_freeze

            self.assertFalse(oms.trigger_reconcile("raced reconcile"))
            self.assertEqual(oms.state, LifecycleState.HALTED)
            self.assertTrue(oms.manual_rearm_required)
            self.assertIsNone(oms._reconcile_thread)
        finally:
            oms.stop()

    def test_reconcile_completion_cannot_overwrite_newer_halt(self):
        oms = OMS(DummyEngine(), DummyGateway(), self.make_config())
        try:
            oms.account.force_sync(1000.0, 0.0, 1000.0)
            oms.state = LifecycleState.RECONCILING
            oms._sync_capability_mode("test_reconcile")
            oms.query_positions = lambda: []
            oms.query_open_orders = lambda: []
            oms.query_account_info = lambda: {"totalWalletBalance": "1000"}
            oms._backfill_trade_history = lambda *_args, **_kwargs: True

            def halt_then_confirm(_remote_orders):
                oms.halt_system("newer reconcile halt")
                return True

            oms._refresh_missing_local_order_terminals = halt_then_confirm

            oms._execute_reconcile(None)

            self.assertEqual(oms.state, LifecycleState.HALTED)
            self.assertTrue(oms.manual_rearm_required)
            self.assertEqual(oms.last_halt_reason, "newer reconcile halt")
        finally:
            oms.stop()

    def test_strategy_freeze_blocks_only_targeted_strategy(self):
        gateway = DummyGateway()
        oms = OMS(DummyEngine(), gateway, self.make_config())
        try:
            oms.state = LifecycleState.LIVE
            oms.exposure.check_risk = lambda *args, **kwargs: (True, "")
            oms.freeze_strategy("alpha", "manual:test")

            blocked = oms.submit_order(OrderIntent("alpha", "BTCUSDT", Side.BUY, 100.0, 1.0))
            allowed = oms.submit_order(OrderIntent("beta", "BTCUSDT", Side.BUY, 100.0, 1.0))

            self.assertFalse(blocked.accepted)
            self.assertIn("strategy_frozen", blocked.reason)
            self.assertTrue(allowed.accepted)
        finally:
            oms.stop()

    def test_venue_freeze_blocks_new_orders_without_halting_account(self):
        gateway = DummyGateway()
        oms = OMS(DummyEngine(), gateway, self.make_config())
        try:
            oms.state = LifecycleState.LIVE
            oms.exposure.check_risk = lambda *args, **kwargs: (True, "")
            oms.freeze_venue("BINANCE", "manual:test", cancel_active_orders=False)

            result = oms.submit_order(OrderIntent("alpha", "BTCUSDT", Side.BUY, 100.0, 1.0))

            self.assertFalse(result.accepted)
            self.assertIn("venue_frozen", result.reason)
            self.assertEqual(oms.state, LifecycleState.LIVE)
        finally:
            oms.stop()

    def test_halted_state_is_cancel_only(self):
        gateway = DummyGateway()
        oms = OMS(DummyEngine(), gateway, self.make_config())
        try:
            active_order = Order(
                "oid-active",
                OrderIntent("alpha", "BTCUSDT", Side.BUY, 100.0, 1.0),
            )
            active_order.mark_submitting()
            active_order.mark_pending_ack("ex-active")
            active_order.mark_new("ex-active", update_time=1.0, seq=1)
            oms.order_store.add(active_order)
            oms.exchange_id_map[active_order.exchange_oid] = active_order

            oms.halt_system("kill:test")

            self.assertEqual(oms.capability_mode, OMSCapabilityMode.CANCEL_ONLY)
            self.assertTrue(oms.can_query_exchange())
            self.assertTrue(oms.can_cancel_orders())
            self.assertFalse(oms.can_open_new_risk())
            self.assertEqual(oms.query_open_orders(), [])

            blocked = oms.submit_order(OrderIntent("alpha", "BTCUSDT", Side.BUY, 100.0, 1.0))
            cancelled = oms.cancel_order("oid-active")

            self.assertFalse(blocked.accepted)
            self.assertIn("open_risk_blocked:CANCEL_ONLY", blocked.reason)
            self.assertTrue(cancelled)
            self.assertEqual(len(gateway.cancel_requests), 1)
        finally:
            oms.stop()

    def test_reconciling_state_is_read_only_for_public_controls(self):
        gateway = DummyGateway()
        gateway.open_orders = [{"symbol": "BTCUSDT", "orderId": 1, "clientOrderId": "ghost-1", "side": "BUY"}]
        oms = OMS(DummyEngine(), gateway, self.make_config())
        try:
            active_order = Order(
                "oid-active",
                OrderIntent("alpha", "BTCUSDT", Side.BUY, 100.0, 1.0),
            )
            active_order.mark_submitting()
            active_order.mark_pending_ack("ex-active")
            active_order.mark_new("ex-active", update_time=1.0, seq=1)
            oms.order_store.add(active_order)
            oms.exchange_id_map[active_order.exchange_oid] = active_order

            oms.state = LifecycleState.RECONCILING

            self.assertEqual(oms.get_capability_snapshot()["mode"], OMSCapabilityMode.READ_ONLY.value)
            self.assertTrue(oms.can_query_exchange())
            self.assertFalse(oms.can_cancel_orders())
            self.assertFalse(oms.can_open_new_risk())
            self.assertEqual(oms.query_open_orders(), gateway.open_orders)
            self.assertFalse(oms.cancel_order("oid-active"))
        finally:
            oms.stop()

    def test_exchange_updates_continue_while_halted(self):
        gateway = DummyGateway()
        oms = OMS(DummyEngine(), gateway, self.make_config())
        try:
            order = Order(
                "oid-active",
                OrderIntent("alpha", "BTCUSDT", Side.BUY, 100.0, 1.0),
            )
            order.mark_submitting()
            order.mark_pending_ack("ex-active")
            order.mark_new("ex-active", update_time=1.0, seq=1)
            oms.order_store.add(order)
            oms.exchange_id_map[order.exchange_oid] = order

            oms.halt_system("operator:test")
            oms.on_exchange_update(
                Event(
                    EVENT_EXCHANGE_ORDER_UPDATE,
                    ExchangeOrderUpdate(
                        client_oid="oid-active",
                        exchange_oid="ex-active",
                        symbol="BTCUSDT",
                        status="CANCELED",
                        filled_qty=0.0,
                        filled_price=0.0,
                        cum_filled_qty=0.0,
                        update_time=2.0,
                        seq=2,
                    ),
                )
            )

            self.assertEqual(oms.orders["oid-active"].status.value, "CANCELLED")
        finally:
            oms.stop()

    def test_out_of_order_new_ack_does_not_trigger_reconcile(self):
        gateway = DummyGateway()
        oms = OMS(DummyEngine(), gateway, self.make_config())
        try:
            order = Order(
                "oid-race",
                OrderIntent("alpha", "BTCUSDT", Side.BUY, 100.0, 1.0),
            )
            order.mark_submitting()
            oms.order_store.add(order)

            oms.on_exchange_update(
                Event(
                    EVENT_EXCHANGE_ORDER_UPDATE,
                    ExchangeOrderUpdate(
                        client_oid="oid-race",
                        exchange_oid="ex-race",
                        symbol="BTCUSDT",
                        status="NEW",
                        filled_qty=0.0,
                        filled_price=0.0,
                        cum_filled_qty=0.0,
                        update_time=2.0,
                        seq=1,
                    ),
                )
            )

            self.assertEqual(order.status, OrderStatus.NEW)
            self.assertEqual(order.exchange_oid, "ex-race")
            self.assertNotEqual(oms.state, LifecycleState.FROZEN)
        finally:
            oms.stop()

    def test_cancel_unknown_order_keeps_local_risk_until_truth_is_known(self):
        gateway = DummyGateway()
        gateway.cancel_response = DummyResponse(
            400,
            {"code": -2011, "msg": "Unknown order sent."},
        )
        oms = OMS(DummyEngine(), gateway, self.make_config())
        try:
            oms.state = LifecycleState.LIVE
            oms._sync_capability_mode("test_live")
            order = Order(
                "oid-cancel-unknown",
                OrderIntent("alpha", "BTCUSDT", Side.BUY, 100.0, 2.0),
            )
            order.mark_submitting()
            order.mark_pending_ack("ex-cancel-unknown")
            order.mark_new("ex-cancel-unknown", update_time=1.0, seq=1)
            oms.order_store.add(order)
            oms.exchange_id_map[order.exchange_oid] = order
            oms.exposure.update_open_orders(oms.orders)

            self.assertGreater(oms.exposure.open_buy_qty["BTCUSDT"], 0.0)
            self.assertTrue(oms.cancel_order(order.client_oid))

            self.assertEqual(order.status, OrderStatus.CANCEL_UNKNOWN)
            self.assertGreater(oms.exposure.open_buy_qty["BTCUSDT"], 0.0)
        finally:
            oms.stop()

    def test_degraded_mode_converts_aggressive_orders_to_passive(self):
        gateway = DummyGateway()
        oms = OMS(DummyEngine(), gateway, self.make_config())
        try:
            oms.state = LifecycleState.LIVE
            oms.set_trading_mode(OMSCapabilityMode.DEGRADED, "processing_lag:test")
            oms.exposure.check_risk = lambda *args, **kwargs: (True, "")

            result = oms.submit_order(
                OrderIntent(
                    "alpha",
                    "BTCUSDT",
                    Side.BUY,
                    100.0,
                    1.0,
                    order_type="LIMIT",
                    time_in_force="IOC",
                    is_post_only=False,
                    policy=ExecutionPolicy.AGGRESSIVE,
                )
            )

            self.assertTrue(result.accepted)
            sent_req, _client_oid = gateway.sent_orders[-1]
            self.assertTrue(sent_req.post_only)
            self.assertEqual(sent_req.time_in_force, "GTX")
            self.assertEqual(sent_req.order_type, "LIMIT")
        finally:
            oms.stop()

    def test_passive_only_blocks_aggressive_orders_but_allows_post_only(self):
        gateway = DummyGateway()
        oms = OMS(DummyEngine(), gateway, self.make_config())
        try:
            oms.state = LifecycleState.LIVE
            oms.set_trading_mode(OMSCapabilityMode.PASSIVE_ONLY, "processing_lag:test")
            oms.exposure.check_risk = lambda *args, **kwargs: (True, "")

            blocked = oms.submit_order(
                OrderIntent(
                    "alpha",
                    "BTCUSDT",
                    Side.BUY,
                    100.0,
                    1.0,
                    order_type="LIMIT",
                    time_in_force="IOC",
                    is_post_only=False,
                    policy=ExecutionPolicy.AGGRESSIVE,
                )
            )
            allowed = oms.submit_order(
                OrderIntent(
                    "alpha",
                    "BTCUSDT",
                    Side.BUY,
                    100.0,
                    1.0,
                    order_type="LIMIT",
                    time_in_force="GTX",
                    is_post_only=True,
                    policy=ExecutionPolicy.PASSIVE,
                )
            )

            self.assertFalse(blocked.accepted)
            self.assertEqual(blocked.reason, "oms_mode_passive_only")
            self.assertTrue(allowed.accepted)
        finally:
            oms.stop()

    def test_reduce_only_mode_blocks_opening_risk_and_allows_position_reduction(self):
        gateway = DummyGateway()
        oms = OMS(DummyEngine(), gateway, self.make_config())
        try:
            oms.state = LifecycleState.LIVE
            oms.exposure.force_sync("BTCUSDT", 1.0, 100.0)
            oms.account.force_sync(1000.0, 0.0, available=1000.0)
            oms.set_trading_mode(OMSCapabilityMode.REDUCE_ONLY, "margin_health:test")
            self.assertFalse(
                oms.set_trading_mode(OMSCapabilityMode.DEGRADED, "processing_lag:test")
            )

            blocked = oms.submit_order(
                OrderIntent(
                    "alpha",
                    "BTCUSDT",
                    Side.BUY,
                    100.0,
                    0.5,
                    is_post_only=True,
                    policy=ExecutionPolicy.PASSIVE,
                )
            )
            allowed = oms.submit_order(
                OrderIntent(
                    "alpha",
                    "BTCUSDT",
                    Side.SELL,
                    100.0,
                    0.5,
                    order_type="MARKET",
                    time_in_force="IOC",
                    is_post_only=False,
                    reduce_only=True,
                    policy=ExecutionPolicy.AGGRESSIVE,
                )
            )

            self.assertFalse(blocked.accepted)
            self.assertEqual(blocked.reason, "oms_mode_reduce_only")
            self.assertTrue(allowed.accepted)
            self.assertEqual(oms.capability_mode, OMSCapabilityMode.REDUCE_ONLY)
            sent_req, _client_oid = gateway.sent_orders[-1]
            self.assertTrue(sent_req.reduce_only)

            self.assertTrue(
                oms.clear_trading_mode(
                    reason="margin recovered",
                    prefixes=("margin_health:",),
                )
            )
            self.assertEqual(oms.capability_mode, OMSCapabilityMode.DEGRADED)
            self.assertTrue(oms.mode_override_reason.startswith("processing_lag:"))
        finally:
            oms.stop()

    def test_entering_reduce_only_cancels_existing_opening_orders(self):
        gateway = DummyGateway()
        oms = OMS(DummyEngine(), gateway, self.make_config())
        try:
            oms.state = LifecycleState.LIVE
            oms.exposure.check_risk = lambda *args, **kwargs: (True, "")
            submitted = oms.submit_order(
                OrderIntent("alpha", "BTCUSDT", Side.BUY, 100.0, 0.5)
            )
            self.assertTrue(submitted.accepted)

            oms.set_trading_mode(OMSCapabilityMode.REDUCE_ONLY, "margin_health:test")

            self.assertTrue(gateway.cancel_requests)
            self.assertEqual(gateway.cancel_requests[-1].symbol, "BTCUSDT")
        finally:
            oms.stop()

    def test_restart_restores_composable_trading_mode_constraints(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            journal_path = os.path.join(tmpdir, "oms_journal.jsonl")
            config = self.make_journaled_config(journal_path)
            oms = OMS(DummyEngine(), DummyGateway(), config)
            oms.state = LifecycleState.LIVE
            oms.set_trading_mode(OMSCapabilityMode.REDUCE_ONLY, "margin_health:test")
            oms.set_trading_mode(OMSCapabilityMode.PASSIVE_ONLY, "processing_lag:test")
            oms.stop()

            recovered = OMS(DummyEngine(), DummyGateway(), config)
            try:
                self.assertEqual(len(recovered.mode_constraints), 2)
                self.assertEqual(recovered.mode_override, OMSCapabilityMode.REDUCE_ONLY)

                recovered.state = LifecycleState.LIVE
                recovered._sync_capability_mode("test_live")
                self.assertTrue(
                    recovered.clear_trading_mode(
                        reason="margin recovered",
                        prefixes=("margin_health:",),
                    )
                )

                self.assertEqual(recovered.capability_mode, OMSCapabilityMode.PASSIVE_ONLY)
                self.assertTrue(recovered.mode_override_reason.startswith("processing_lag:"))
            finally:
                recovered.stop()

    def test_margin_snapshot_gate_is_fail_closed_but_allows_reduction(self):
        gateway = DummyGateway()
        config = self.make_config()
        config["risk"]["margin_health"] = {
            "enabled": True,
            "require_snapshot": True,
            "reduce_only_ratio": 0.70,
            "max_snapshot_age_sec": 1.0,
        }
        oms = OMS(DummyEngine(), gateway, config)
        try:
            oms.state = LifecycleState.LIVE
            oms.exposure.force_sync("BTCUSDT", 1.0, 100.0)
            oms.account.force_sync(1000.0, 0.0, available=1000.0)

            blocked = oms.submit_order(
                OrderIntent("alpha", "BTCUSDT", Side.BUY, 100.0, 0.5)
            )
            reduction = oms.submit_order(
                OrderIntent(
                    "alpha",
                    "BTCUSDT",
                    Side.SELL,
                    100.0,
                    0.5,
                    order_type="MARKET",
                    time_in_force="IOC",
                    reduce_only=True,
                    policy=ExecutionPolicy.AGGRESSIVE,
                )
            )

            self.assertFalse(blocked.accepted)
            self.assertEqual(blocked.reason, "margin_health_unavailable")
            self.assertTrue(reduction.accepted)
        finally:
            oms.stop()

    def test_stale_margin_snapshot_blocks_new_risk_at_submit_boundary(self):
        config = self.make_config()
        config["risk"]["margin_health"] = {
            "enabled": True,
            "require_snapshot": True,
            "reduce_only_ratio": 0.70,
            "max_snapshot_age_sec": 1.0,
        }
        oms = OMS(DummyEngine(), DummyGateway(), config)
        try:
            oms.state = LifecycleState.LIVE
            oms.account.sync_margin_health(
                100.0,
                1000.0,
                snapshot_time=time.time() - 5.0,
            )

            result = oms.submit_order(
                OrderIntent("alpha", "BTCUSDT", Side.BUY, 100.0, 0.5)
            )

            self.assertFalse(result.accepted)
            self.assertTrue(result.reason.startswith("margin_health_stale:"))
        finally:
            oms.stop()

    def test_risk_heartbeat_lease_fails_closed_but_allows_reduction(self):
        gateway = DummyGateway()
        config = self.make_config()
        config["risk"]["risk_control_heartbeat"] = {
            "enabled": True,
            "max_age_sec": 0.05,
        }
        oms = OMS(DummyEngine(), gateway, config)
        try:
            oms.state = LifecycleState.LIVE
            oms.exposure.force_sync("BTCUSDT", 1.0, 100.0)
            oms.account.force_sync(1000.0, 0.0, available=1000.0)
            data_cache.update_mark_price(
                types.SimpleNamespace(
                    symbol="BTCUSDT",
                    mark_price=100.0,
                    datetime=None,
                )
            )

            missing = oms.submit_order(
                OrderIntent("alpha", "BTCUSDT", Side.BUY, 100.0, 0.1)
            )
            self.assertFalse(missing.accepted)
            self.assertEqual(missing.reason, "risk_control_heartbeat_missing")

            self.assertTrue(oms.record_risk_control_heartbeat("test_risk_loop"))
            healthy = oms.submit_order(
                OrderIntent("alpha", "BTCUSDT", Side.BUY, 101.0, 0.1)
            )
            self.assertTrue(healthy.accepted)
            self.assertTrue(oms.get_risk_control_heartbeat_snapshot()["valid"])

            oms.last_risk_control_heartbeat_monotonic -= 1.0
            stale = oms.submit_order(
                OrderIntent("beta", "BTCUSDT", Side.BUY, 102.0, 0.1)
            )
            self.assertFalse(stale.accepted)
            self.assertTrue(stale.reason.startswith("risk_control_heartbeat_stale:"))

            reduction = oms.submit_order(
                OrderIntent(
                    "alpha",
                    "BTCUSDT",
                    Side.SELL,
                    100.0,
                    0.5,
                    order_type="MARKET",
                    time_in_force="IOC",
                    reduce_only=True,
                    policy=ExecutionPolicy.AGGRESSIVE,
                )
            )
            self.assertTrue(reduction.accepted)
        finally:
            oms.stop()
            with data_cache._lock:
                data_cache.mark_prices.pop("BTCUSDT", None)
                data_cache.mark_update_times.pop("BTCUSDT", None)

    def test_risk_heartbeat_rejects_untrusted_in_process_source(self):
        config = self.make_config()
        config["risk"]["risk_control_heartbeat"] = {
            "enabled": True,
            "max_age_sec": 2.0,
            "required_source": "independent_supervisor",
        }
        oms = OMS(DummyEngine(), DummyGateway(), config)
        try:
            self.assertFalse(
                oms.record_risk_control_heartbeat(
                    source="risk_manager",
                    healthy=True,
                )
            )
            rejected = oms.get_risk_control_heartbeat_snapshot()
            self.assertFalse(rejected["valid"])
            self.assertEqual(rejected["status"], "missing")
            self.assertEqual(
                rejected["required_source"],
                "independent_supervisor",
            )

            self.assertTrue(
                oms.record_risk_control_heartbeat(
                    source="independent_supervisor",
                    healthy=True,
                )
            )
            accepted = oms.get_risk_control_heartbeat_snapshot()
            self.assertTrue(accepted["valid"])
            self.assertEqual(accepted["source"], "independent_supervisor")
        finally:
            oms.stop()

    def test_venue_dead_man_switch_fails_closed_and_recovers(self):
        gateway = DummyGateway()
        config = self.make_config()
        config["oms"]["venue_dead_man_switch"] = {
            "enabled": True,
            "countdown_time_ms": 1000,
            "renewal_interval_sec": 0.05,
            "max_renewal_age_sec": 0.10,
            "recovery_checks": 2,
        }
        oms = OMS(DummyEngine(), gateway, config)
        try:
            oms.state = LifecycleState.LIVE
            oms.exposure.force_sync("BTCUSDT", 1.0, 100.0)
            oms.account.force_sync(1000.0, 0.0, available=1000.0)
            data_cache.update_mark_price(
                types.SimpleNamespace(
                    symbol="BTCUSDT",
                    mark_price=100.0,
                    datetime=None,
                )
            )

            missing = oms.submit_order(
                OrderIntent("alpha", "BTCUSDT", Side.BUY, 100.0, 0.1)
            )
            self.assertFalse(missing.accepted)
            self.assertTrue(
                missing.reason.startswith("venue_dead_man_switch:unarmed_symbols:")
            )

            self.assertTrue(oms.renew_venue_dead_man_switch(force=True))
            self.assertEqual(gateway.dead_man_requests, [("BTCUSDT", 1000)])
            healthy = oms.submit_order(
                OrderIntent("alpha", "BTCUSDT", Side.BUY, 101.0, 0.1)
            )
            self.assertTrue(healthy.accepted)
            self.assertTrue(
                oms.get_venue_dead_man_switch_snapshot()["valid"]
            )

            oms.last_venue_dead_man_success_monotonic -= 1.0
            stale = oms.submit_order(
                OrderIntent("beta", "BTCUSDT", Side.BUY, 102.0, 0.1)
            )
            self.assertFalse(stale.accepted)
            self.assertTrue(
                stale.reason.startswith("venue_dead_man_switch:renewal_stale:")
            )

            reduction = oms.submit_order(
                OrderIntent(
                    "alpha",
                    "BTCUSDT",
                    Side.SELL,
                    100.0,
                    0.5,
                    order_type="MARKET",
                    time_in_force="IOC",
                    reduce_only=True,
                    policy=ExecutionPolicy.AGGRESSIVE,
                )
            )
            self.assertTrue(reduction.accepted)

            gateway.dead_man_status_code = 500
            self.assertFalse(oms.renew_venue_dead_man_switch(force=True))
            self.assertEqual(oms.capability_mode, OMSCapabilityMode.REDUCE_ONLY)
            self.assertTrue(
                oms.has_trading_mode_constraint(("venue_dead_man_switch:",))
            )

            gateway.dead_man_status_code = 200
            self.assertTrue(oms.renew_venue_dead_man_switch(force=True))
            self.assertTrue(
                oms.has_trading_mode_constraint(("venue_dead_man_switch:",))
            )
            self.assertTrue(oms.renew_venue_dead_man_switch(force=True))
            self.assertFalse(
                oms.has_trading_mode_constraint(("venue_dead_man_switch:",))
            )
            self.assertEqual(oms.capability_mode, OMSCapabilityMode.LIVE)
        finally:
            oms.stop()
            with data_cache._lock:
                data_cache.mark_prices.pop("BTCUSDT", None)
                data_cache.mark_update_times.pop("BTCUSDT", None)

    def _make_dms_oms(self, gateway):
        config = self.make_config()
        config["oms"]["venue_dead_man_switch"] = {
            "enabled": True,
            "countdown_time_ms": 1000,
            "renewal_interval_sec": 0.001,
            "max_renewal_age_sec": 0.10,
            "recovery_checks": 2,
        }
        oms = OMS(DummyEngine(), gateway, config)
        oms.state = LifecycleState.LIVE
        self.assertTrue(oms.renew_venue_dead_man_switch(force=True))
        controller = VenueDMSController(
            root_config=config,
            oms=oms,
            logger=logging.getLogger("test_venue_dms"),
        )
        return oms, controller

    def _drive_dms_until_valid(self, oms, controller):
        # Same cadence as the risk loop: renew on every tick until healthy.
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            self.assertTrue(
                controller.renew(active=True, kill_switch_triggered=False)
            )
            if (
                not oms.venue_dead_man_renewal_inflight
                and oms.get_venue_dead_man_switch_snapshot()["valid"]
            ):
                return
            time.sleep(0.01)

    def test_guard_raised_during_dms_renewal_check_does_not_latch(self):
        # Truth-plane freeze lands between the controller's health snapshot
        # and its renewal-permission check (seen on a KORUUSDT paper run).
        gateway = DummyGateway()
        oms, controller = self._make_dms_oms(gateway)
        try:
            can_renew = oms.can_renew_venue_dead_man_switch

            def freeze_then_check():
                oms.freeze_symbol(
                    "BTCUSDT",
                    "truth_plane:open_order_mismatch",
                    cancel_active_orders=True,
                )
                return can_renew()

            oms.can_renew_venue_dead_man_switch = freeze_then_check
            self.assertTrue(
                controller.renew(active=True, kill_switch_triggered=False)
            )
            self.assertTrue(controller.renewal_authorized)
            self.assertEqual(controller.failure_reason, "")
            self.assertFalse(
                oms.has_trading_mode_constraint(("venue_dead_man_switch:",))
            )

            oms.can_renew_venue_dead_man_switch = can_renew
            self.assertTrue(
                oms.clear_symbol_freeze(
                    "BTCUSDT",
                    reason="test",
                    expected_epoch=oms.get_symbol_freeze_epoch("BTCUSDT"),
                    expected_reason=oms.get_symbol_freeze_reason("BTCUSDT"),
                )
            )
            self._drive_dms_until_valid(oms, controller)
            self.assertTrue(controller.renewal_authorized)
            self.assertTrue(oms.get_venue_dead_man_switch_snapshot()["valid"])
        finally:
            oms.stop()

    def test_symbol_guard_withholds_dms_and_recovers_after_clear(self):
        gateway = DummyGateway()
        oms, controller = self._make_dms_oms(gateway)
        try:
            oms.freeze_symbol(
                "BTCUSDT",
                "system_health:ORDERBOOK_GAP",
                cancel_active_orders=True,
            )
            self.assertTrue(
                controller.renew(active=True, kill_switch_triggered=False)
            )
            oms.last_venue_dead_man_success_monotonic -= 1.0
            snapshot = oms.get_venue_dead_man_switch_snapshot()
            self.assertFalse(snapshot["valid"])
            self.assertEqual(
                snapshot["reason"],
                "renewal_withheld:oms_guard_active",
            )
            self.assertTrue(
                controller.renew(active=True, kill_switch_triggered=False)
            )
            self.assertTrue(controller.renewal_authorized)
            self.assertFalse(
                oms.has_trading_mode_constraint(("venue_dead_man_switch:",))
            )

            self.assertTrue(
                oms.clear_symbol_freeze(
                    "BTCUSDT",
                    reason="test",
                    expected_epoch=oms.get_symbol_freeze_epoch("BTCUSDT"),
                    expected_reason=oms.get_symbol_freeze_reason("BTCUSDT"),
                )
            )
            renewals_before = len(gateway.dead_man_requests)
            self._drive_dms_until_valid(oms, controller)
            self.assertTrue(controller.renewal_authorized)
            self.assertGreater(len(gateway.dead_man_requests), renewals_before)
            self.assertTrue(oms.get_venue_dead_man_switch_snapshot()["valid"])
            self.assertFalse(
                oms.has_trading_mode_constraint(("venue_dead_man_switch:",))
            )
        finally:
            oms.stop()

    def test_outstanding_dms_attempt_past_max_age_still_latches(self):
        gateway = DummyGateway()
        oms, controller = self._make_dms_oms(gateway)
        try:
            now = time.perf_counter()
            oms.last_venue_dead_man_success_monotonic = now - 1.0
            oms.last_venue_dead_man_attempt_monotonic = now - 0.5
            snapshot = oms.get_venue_dead_man_switch_snapshot()
            self.assertTrue(snapshot["reason"].startswith("renewal_stale:"))
            self.assertFalse(snapshot["stale_recoverable"])
            self.assertFalse(
                controller.renew(active=True, kill_switch_triggered=False)
            )
            self.assertFalse(controller.renewal_authorized)
            self.assertTrue(
                controller.failure_reason.startswith("renewal_stale:")
            )
        finally:
            oms.stop()

    def test_dead_man_renewal_request_does_not_block_risk_loop(self):
        gateway = DummyGateway()
        started = threading.Event()
        release = threading.Event()

        def slow_renew(symbol, countdown_time_ms):
            gateway.dead_man_requests.append((symbol, countdown_time_ms))
            started.set()
            release.wait(timeout=1.0)
            return types.SimpleNamespace(status_code=200)

        gateway.set_countdown_cancel_all = slow_renew
        config = self.make_config()
        config["oms"]["venue_dead_man_switch"] = {
            "enabled": True,
            "countdown_time_ms": 5000,
            "renewal_interval_sec": 0.05,
            "max_renewal_age_sec": 0.5,
        }
        oms = OMS(DummyEngine(), gateway, config)
        try:
            with oms.lock:
                oms.state = LifecycleState.LIVE
                oms.venue_dead_man_armed_symbols = {"BTCUSDT"}
                oms.last_venue_dead_man_success_monotonic = time.perf_counter()
                oms.last_venue_dead_man_success_time = time.time()
            oms._sync_capability_mode("test_live")
            started_at = time.perf_counter()
            self.assertTrue(oms.request_venue_dead_man_switch_renewal())
            elapsed = time.perf_counter() - started_at

            self.assertLess(elapsed, 0.05)
            self.assertTrue(started.wait(timeout=0.5))
            self.assertTrue(oms.venue_dead_man_renewal_inflight)
            release.set()
            oms._venue_dead_man_renewal_thread.join(timeout=1.0)
            self.assertFalse(oms.venue_dead_man_renewal_inflight)
            self.assertTrue(oms.get_venue_dead_man_switch_snapshot()["valid"])
        finally:
            release.set()
            oms.stop()

    def test_mass_cancel_http_failure_remains_unknown_and_frozen(self):
        gateway = DummyGateway()
        gateway.cancel_all_status_code = 500
        oms = OMS(DummyEngine(), gateway, self.make_config())
        retries = []
        truth_checks = []
        oms._schedule_cancel_all_retry = (
            lambda symbol, source: retries.append((symbol, source)) or True
        )
        oms._on_order_truth_check = (
            lambda reason, suspicious_oid=None: truth_checks.append(reason)
        )
        try:
            acknowledged = oms._cancel_all_orders_unchecked(
                "BTCUSDT",
                source="test_failure",
            )

            self.assertFalse(acknowledged)
            self.assertIn("BTCUSDT", oms.symbol_guards)
            self.assertEqual(retries, [("BTCUSDT", "test_failure")])
            self.assertEqual(truth_checks, ["Mass cancel outcome unknown"])
        finally:
            oms.stop()

    def test_journal_failure_mass_cancel_retry_stays_audit_free(self):
        gateway = DummyGateway()
        gateway.cancel_all_status_code = 500
        oms = OMS(DummyEngine(), gateway, self.make_config())
        retries = []
        oms._audit = lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("journal must not be touched")
        )
        oms._schedule_cancel_all_retry = (
            lambda symbol, source, **kwargs: retries.append(
                (symbol, source, kwargs)
            )
            or True
        )
        try:
            acknowledged = oms._cancel_all_orders_unchecked(
                "BTCUSDT",
                source="journal_failure",
                audit=False,
                bypass_message_budget=True,
            )

            self.assertFalse(acknowledged)
            self.assertNotIn("BTCUSDT", oms.symbol_guards)
            self.assertEqual(
                retries,
                [
                    (
                        "BTCUSDT",
                        "journal_failure",
                        {
                            "audit": False,
                            "bypass_message_budget": True,
                        },
                    )
                ],
            )
        finally:
            oms._audit = lambda *_args, **_kwargs: None
            oms.stop()

    def test_halt_audit_failure_still_enters_cancel_only_and_cancels(self):
        gateway = DummyGateway()
        oms = OMS(DummyEngine(), gateway, self.make_config())
        try:
            oms.state = LifecycleState.LIVE
            oms._sync_capability_mode("test_live")
            original_audit = oms._audit
            oms._audit = lambda *_args, **_kwargs: (_ for _ in ()).throw(
                JournalWriteError("disk unavailable")
            )

            oms.halt_system("operator:test")

            self.assertEqual(oms.state, LifecycleState.HALTED)
            self.assertTrue(oms.manual_rearm_required)
            self.assertFalse(oms.can_open_new_risk())
            self.assertIn("BTCUSDT", gateway.cancelled_symbols)
            self.assertIn(
                "durable_journal_unavailable:halt_system",
                oms.last_halt_reason,
            )
            oms._audit = original_audit
        finally:
            oms.stop()

    def test_rearm_audit_failure_remains_halted_and_returns_false(self):
        gateway = DummyGateway()
        oms = OMS(DummyEngine(), gateway, self.make_config())
        try:
            oms.state = LifecycleState.HALTED
            oms.manual_rearm_required = True
            oms._sync_capability_mode("test_halted")
            original_audit = oms._audit
            oms._audit = lambda *_args, **_kwargs: (_ for _ in ()).throw(
                JournalWriteError("disk unavailable")
            )

            rearmed = oms.rearm_system("operator:test")

            self.assertFalse(rearmed)
            self.assertEqual(oms.state, LifecycleState.HALTED)
            self.assertTrue(oms.manual_rearm_required)
            self.assertFalse(oms.can_open_new_risk())
            self.assertIn("BTCUSDT", gateway.cancelled_symbols)
            oms._audit = original_audit
        finally:
            oms.stop()

    def test_freeze_waits_for_inflight_risk_send_before_mass_cancel(self):
        gateway = DummyGateway()
        send_started = threading.Event()
        release_send = threading.Event()
        timeline = []

        def blocking_send(request, client_oid):
            gateway.sent_orders.append((request, client_oid))
            timeline.append("send_started")
            send_started.set()
            release_send.wait(timeout=2.0)
            timeline.append("send_returned")
            return "ex-blocked"

        def record_cancel_all(symbol):
            gateway.cancelled_symbols.append(symbol)
            timeline.append("cancel_all")
            return DummyResponse(200, {})

        gateway.send_order = blocking_send
        gateway.cancel_all_orders = record_cancel_all
        config = self.make_config()
        config["oms"]["outbound_gate_drain_timeout_sec"] = 1.0
        oms = OMS(DummyEngine(), gateway, config)
        submit_results = []
        try:
            oms.state = LifecycleState.LIVE
            oms._sync_capability_mode("test_live")
            oms.account.force_sync(1000.0, 0.0, available=1000.0)
            oms.validator.validate_params = lambda _intent: (True, "")
            oms.exposure.check_risk = lambda *_args, **_kwargs: (True, "")

            submit_thread = threading.Thread(
                target=lambda: submit_results.append(
                    oms.submit_order(
                        OrderIntent(
                            "alpha",
                            "BTCUSDT",
                            Side.BUY,
                            100.0,
                            0.1,
                        )
                    )
                )
            )
            submit_thread.start()
            self.assertTrue(send_started.wait(timeout=1.0))

            freeze_thread = threading.Thread(
                target=lambda: oms.freeze_system(
                    "test_inflight_race",
                    cancel_active_orders=True,
                )
            )
            freeze_thread.start()
            deadline = time.perf_counter() + 1.0
            while oms.get_outbound_gate_snapshot()["open"] and time.perf_counter() < deadline:
                time.sleep(0.005)

            snapshot = oms.get_outbound_gate_snapshot()
            self.assertFalse(snapshot["open"])
            self.assertEqual(snapshot["risk_sends_inflight"], 1)
            self.assertNotIn("cancel_all", timeline)

            blocked = oms.submit_order(
                OrderIntent("alpha", "BTCUSDT", Side.BUY, 101.0, 0.1)
            )
            self.assertFalse(blocked.accepted)
            self.assertEqual(len(gateway.sent_orders), 1)

            release_send.set()
            submit_thread.join(timeout=1.0)
            freeze_thread.join(timeout=1.0)

            self.assertFalse(submit_thread.is_alive())
            self.assertFalse(freeze_thread.is_alive())
            self.assertEqual(timeline, ["send_started", "send_returned", "cancel_all"])
            self.assertTrue(submit_results[0].accepted)
            self.assertEqual(oms.state, LifecycleState.FROZEN)
        finally:
            release_send.set()
            oms.stop()

    def test_symbol_freeze_cancels_twice_and_waits_only_for_target_symbol(self):
        gateway = DummyGateway()
        send_started = {
            "BTCUSDT": threading.Event(),
            "ETHUSDT": threading.Event(),
        }
        release_send = {
            "BTCUSDT": threading.Event(),
            "ETHUSDT": threading.Event(),
        }
        timeline = []
        timeline_lock = threading.Lock()

        def blocking_send(request, client_oid):
            symbol = request.symbol
            with timeline_lock:
                timeline.append(f"send_started:{symbol}")
            send_started[symbol].set()
            release_send[symbol].wait(timeout=2.0)
            with timeline_lock:
                timeline.append(f"send_returned:{symbol}")
            return f"ex-{client_oid}"

        def record_cancel_all(symbol):
            with timeline_lock:
                timeline.append(f"cancel_all:{symbol}")
            return DummyResponse(200, {})

        gateway.send_order = blocking_send
        gateway.cancel_all_orders = record_cancel_all
        config = self.make_config()
        config["symbols"] = ["BTCUSDT", "ETHUSDT"]
        config["oms"]["outbound_gate_drain_timeout_sec"] = 1.0
        oms = OMS(DummyEngine(), gateway, config)
        submit_threads = []
        freeze_thread = None
        try:
            oms.state = LifecycleState.LIVE
            oms._sync_capability_mode("test_live")
            oms.account.force_sync(1000.0, 0.0, available=1000.0)
            oms.validator.validate_params = lambda _intent: (True, "")
            oms.exposure.check_risk = lambda *_args, **_kwargs: (True, "")

            for symbol in ("BTCUSDT", "ETHUSDT"):
                thread = threading.Thread(
                    target=lambda target=symbol: oms.submit_order(
                        OrderIntent(
                            "alpha",
                            target,
                            Side.BUY,
                            100.0,
                            0.1,
                        )
                    )
                )
                submit_threads.append(thread)
                thread.start()
            self.assertTrue(send_started["BTCUSDT"].wait(timeout=1.0))
            self.assertTrue(send_started["ETHUSDT"].wait(timeout=1.0))

            freeze_thread = threading.Thread(
                target=lambda: oms.freeze_symbol(
                    "BTCUSDT",
                    "latency:test",
                    cancel_active_orders=True,
                )
            )
            freeze_thread.start()

            deadline = time.perf_counter() + 1.0
            while time.perf_counter() < deadline:
                with timeline_lock:
                    if timeline.count("cancel_all:BTCUSDT") >= 1:
                        break
                time.sleep(0.005)
            with timeline_lock:
                self.assertEqual(timeline.count("cancel_all:BTCUSDT"), 1)
                self.assertNotIn("cancel_all:ETHUSDT", timeline)
                self.assertNotIn("send_returned:BTCUSDT", timeline)
            self.assertTrue(freeze_thread.is_alive())

            release_send["BTCUSDT"].set()
            freeze_thread.join(timeout=1.0)
            self.assertFalse(freeze_thread.is_alive())
            self.assertTrue(submit_threads[1].is_alive())
            with timeline_lock:
                self.assertEqual(timeline.count("cancel_all:BTCUSDT"), 2)
                self.assertNotIn("cancel_all:ETHUSDT", timeline)
                first_cancel = timeline.index("cancel_all:BTCUSDT")
                send_returned = timeline.index("send_returned:BTCUSDT")
                second_cancel = len(timeline) - 1 - timeline[::-1].index(
                    "cancel_all:BTCUSDT"
                )
                self.assertLess(first_cancel, send_returned)
                self.assertLess(send_returned, second_cancel)

            release_send["ETHUSDT"].set()
            for thread in submit_threads:
                thread.join(timeout=1.0)
                self.assertFalse(thread.is_alive())
        finally:
            for event in release_send.values():
                event.set()
            if freeze_thread is not None:
                freeze_thread.join(timeout=1.0)
            for thread in submit_threads:
                thread.join(timeout=1.0)
            oms.stop()

    def test_shutdown_verified_cancel_discovers_off_config_orders(self):
        gateway = DummyGateway()
        gateway.supports_emergency_query_priority = True
        emergency_queries = []
        gateway.open_orders = [
            {
                "symbol": "OLDUSDT",
                "orderId": 77,
                "clientOrderId": "legacy-order",
                "side": "BUY",
            }
        ]

        def cancel_and_remove(symbol):
            gateway.cancelled_symbols.append(symbol)
            gateway.open_orders = [
                order
                for order in gateway.open_orders
                if order.get("symbol") != symbol
            ]
            return DummyResponse(200, {})

        gateway.cancel_all_orders = cancel_and_remove
        original_get_open_orders = gateway.get_open_orders

        def get_open_orders(*, emergency=False):
            emergency_queries.append(bool(emergency))
            return original_get_open_orders()

        gateway.get_open_orders = get_open_orders
        oms = OMS(DummyEngine(), gateway, self.make_config())
        try:
            oms.state = LifecycleState.LIVE
            oms._sync_capability_mode("test_live")

            self.assertTrue(oms.begin_shutdown("test_shutdown"))
            self.assertTrue(
                oms.cancel_all_account_orders_verified(
                    gateway,
                    timeout_sec=1.0,
                    settle_interval_sec=0.01,
                )
            )

            self.assertIn("OLDUSDT", gateway.cancelled_symbols)
            self.assertTrue(
                oms.get_outbound_gate_snapshot()["shutdown_cancel_verified"]
            )
            self.assertEqual(gateway.open_orders, [])
            self.assertTrue(emergency_queries)
            self.assertTrue(all(emergency_queries))
        finally:
            oms.stop(clean_shutdown=True, reason="test_shutdown")

    def test_shutdown_requires_consecutive_empty_account_snapshots(self):
        gateway = DummyGateway()
        snapshots = iter([[], None, [], []])
        query_count = 0

        def get_open_orders():
            nonlocal query_count
            query_count += 1
            return next(snapshots)

        gateway.get_open_orders = get_open_orders
        oms = OMS(DummyEngine(), gateway, self.make_config())
        try:
            oms.state = LifecycleState.LIVE
            oms._sync_capability_mode("test_live")
            self.assertTrue(oms.begin_shutdown("test_snapshot_quorum"))

            verified = oms.cancel_all_account_orders_verified(
                gateway,
                timeout_sec=1.0,
                settle_interval_sec=0.01,
            )

            self.assertTrue(verified)
            self.assertEqual(query_count, 4)
        finally:
            oms.stop(clean_shutdown=True, reason="test_snapshot_quorum")

    def test_stale_venue_recovery_epoch_cannot_clear_new_fault(self):
        oms = OMS(DummyEngine(), DummyGateway(), self.make_config())
        try:
            oms.state = LifecycleState.LIVE
            oms._sync_capability_mode("test_live")
            oms.freeze_venue(
                "BINANCE",
                "system_health:WS_TRANSPORT_DROP:first",
                cancel_active_orders=False,
            )
            stale_epoch = oms.get_venue_freeze_epoch("BINANCE")
            oms.freeze_venue(
                "BINANCE",
                "system_health:WS_TRANSPORT_DROP:second",
                cancel_active_orders=False,
            )

            self.assertFalse(
                oms.clear_venue_freeze(
                    "BINANCE",
                    reason="stale_recovery",
                    expected_epoch=stale_epoch,
                )
            )
            self.assertEqual(
                oms.get_venue_freeze_reason("BINANCE"),
                "system_health:WS_TRANSPORT_DROP:second",
            )
        finally:
            oms.stop()

    def test_venue_recovery_reason_must_match_same_epoch_guard(self):
        oms = OMS(DummyEngine(), DummyGateway(), self.make_config())
        try:
            oms.state = LifecycleState.LIVE
            oms._sync_capability_mode("test_live")
            epoch = oms.freeze_venue(
                "BINANCE",
                "event_engine_backlog:market:first",
                cancel_active_orders=False,
            )

            self.assertFalse(
                oms.clear_venue_freeze(
                    "BINANCE",
                    reason="wrong owner recovery",
                    expected_epoch=epoch,
                    expected_reason="processing_lag:first",
                )
            )
            self.assertEqual(
                oms.get_venue_freeze_reason("BINANCE"),
                "event_engine_backlog:market:first",
            )
        finally:
            oms.stop()

    def test_old_recovery_context_cannot_verify_new_transport_epoch(self):
        oms = OMS(DummyEngine(), DummyGateway(), self.make_config())
        try:
            first_reason = "system_health:WS_TRANSPORT_DROP:first"
            first_epoch = oms.freeze_venue(
                "BINANCE",
                first_reason,
                cancel_active_orders=False,
            )
            oms.freeze_venue(
                "BINANCE",
                "system_health:WS_TRANSPORT_DROP:second",
                cancel_active_orders=False,
            )
            requests = []
            oms.trigger_reconcile = (
                lambda *args, **kwargs: requests.append((args, kwargs)) or True
            )

            self.assertFalse(
                oms.request_venue_recovery_verification(
                    "BINANCE",
                    expected_owner="system_health:transport",
                    expected_epoch=first_epoch,
                    expected_reason=first_reason,
                )
            )
            self.assertEqual(requests, [])
        finally:
            oms.stop()

    def test_transport_recovery_clears_only_exact_transport_owner(self):
        oms = OMS(DummyEngine(), DummyGateway(), self.make_config())
        try:
            lag_reason = "event_engine_backlog:market:first"
            oms.freeze_venue(
                "BINANCE",
                lag_reason,
                cancel_active_orders=False,
            )
            transport_reason = "system_health:WS_TRANSPORT_DROP:first"
            transport_epoch = oms.freeze_venue(
                "BINANCE",
                transport_reason,
                cancel_active_orders=False,
            )
            oms.state = LifecycleState.LIVE
            oms._sync_capability_mode("truth_verified")

            self.assertTrue(
                oms._complete_venue_recovery_verification(
                    "BINANCE",
                    transport_epoch,
                    "system_health:transport",
                    transport_reason,
                )
            )
            self.assertEqual(
                oms.get_venue_freeze_owners("BINANCE"),
                {
                    "event_engine_backlog": {
                        "reason": lag_reason,
                        "epoch": 1,
                    }
                },
            )
        finally:
            oms.stop()

    def test_paper_recovery_failure_shares_the_transport_owner(self):
        oms = OMS(DummyEngine(), DummyGateway(), self.make_config())
        try:
            oms.freeze_venue(
                "BINANCE",
                "system_health:WS_TRANSPORT_DROP:PUBLIC:lost",
                cancel_active_orders=False,
            )
            timeout_reason = "system_health:PUBLIC_STREAM_RECOVERY_TIMEOUT"
            timeout_epoch = oms.freeze_venue(
                "BINANCE",
                timeout_reason,
                cancel_active_orders=False,
            )
            oms.state = LifecycleState.LIVE
            oms._sync_capability_mode("truth_verified")

            self.assertEqual(
                oms.get_venue_freeze_owners("BINANCE"),
                {
                    "system_health:transport": {
                        "reason": timeout_reason,
                        "epoch": timeout_epoch,
                    }
                },
            )
            self.assertTrue(
                oms._complete_venue_recovery_verification(
                    "BINANCE",
                    timeout_epoch,
                    "system_health:transport",
                    timeout_reason,
                )
            )
            self.assertEqual(oms.get_venue_freeze_owners("BINANCE"), {})
        finally:
            oms.stop()

    def test_orderbook_recovery_token_cannot_clear_unrelated_symbol_guard(self):
        oms = OMS(DummyEngine(), DummyGateway(), self.make_config())
        try:
            oms.state = LifecycleState.LIVE
            oms._sync_capability_mode("test_live")
            oms.freeze_symbol(
                "BTCUSDT",
                "truth_plane:position_mismatch",
                cancel_active_orders=False,
            )

            self.assertFalse(
                oms.clear_orderbook_freeze(
                    "BTCUSDT",
                    "17",
                    reason="system_health:ORDERBOOK_RESYNCED:17",
                )
            )
            self.assertEqual(
                oms.get_symbol_freeze_reason("BTCUSDT"),
                "truth_plane:position_mismatch",
            )

            oms.freeze_symbol(
                "BTCUSDT",
                "system_health:FATAL_GAP:18",
                cancel_active_orders=False,
            )
            self.assertTrue(
                oms.clear_orderbook_freeze(
                    "BTCUSDT",
                    "18",
                    reason="system_health:ORDERBOOK_RESYNCED:18",
                )
            )
            self.assertEqual(
                oms.get_symbol_freeze_reason("BTCUSDT"),
                "truth_plane:position_mismatch",
            )
        finally:
            oms.stop()

    def test_bootstrap_dead_man_failure_halts_and_retries_mass_cancel(self):
        gateway = DummyGateway()
        gateway.dead_man_status_code = 500
        config = self.make_config()
        config["oms"]["venue_dead_man_switch"] = {
            "enabled": True,
            "countdown_time_ms": 1000,
            "renewal_interval_sec": 0.05,
            "max_renewal_age_sec": 0.10,
            "recovery_checks": 2,
        }
        oms = OMS(DummyEngine(), gateway, config)
        try:
            self.assertFalse(oms.bootstrap())
            self.assertEqual(oms.state, LifecycleState.HALTED)
            self.assertTrue(oms.manual_rearm_required)
            self.assertEqual(gateway.dead_man_requests, [("BTCUSDT", 1000)])
            self.assertIn("BTCUSDT", gateway.cancelled_symbols)

            gateway.cancelled_symbols.clear()
            oms.halt_system("dead_man_still_unavailable")
            self.assertEqual(gateway.cancelled_symbols, ["BTCUSDT"])
        finally:
            oms.stop()

    def test_message_budget_reserves_capacity_for_reduce_and_cancel(self):
        gateway = DummyGateway()
        gateway.cancel_response = DummyResponse(200, {})
        config = self.make_config()
        config["oms"]["outbound_message_budget"] = {
            "enabled": True,
            "window_sec": 1.0,
            "max_total_messages_per_window": 4,
            "max_new_orders_per_window": 10,
            "max_reduce_orders_per_window": 4,
            "max_cancel_messages_per_window": 4,
            "reserved_risk_messages_per_window": 2,
        }
        oms = OMS(DummyEngine(), gateway, config)
        try:
            oms.state = LifecycleState.LIVE
            oms.exposure.force_sync("BTCUSDT", 1.0, 100.0)
            oms.account.force_sync(1000.0, 0.0, available=1000.0)
            data_cache.update_mark_price(
                types.SimpleNamespace(
                    symbol="BTCUSDT",
                    mark_price=100.0,
                    datetime=None,
                )
            )

            first = oms.submit_order(
                OrderIntent("alpha", "BTCUSDT", Side.BUY, 100.0, 0.1)
            )
            second = oms.submit_order(
                OrderIntent("alpha", "BTCUSDT", Side.BUY, 101.0, 0.1)
            )
            blocked = oms.submit_order(
                OrderIntent("alpha", "BTCUSDT", Side.BUY, 102.0, 0.1)
            )

            self.assertTrue(first.accepted)
            self.assertTrue(second.accepted)
            self.assertFalse(blocked.accepted)
            self.assertTrue(
                blocked.reason.startswith(
                    "outbound_message_budget:risk_capacity_reserved:"
                )
            )

            reduction = oms.submit_order(
                OrderIntent(
                    "alpha",
                    "BTCUSDT",
                    Side.SELL,
                    100.0,
                    0.5,
                    order_type="MARKET",
                    time_in_force="IOC",
                    reduce_only=True,
                    policy=ExecutionPolicy.AGGRESSIVE,
                )
            )
            self.assertTrue(reduction.accepted)
            self.assertTrue(oms.cancel_order(first.client_oid))

            snapshot = oms.get_outbound_message_budget_snapshot()
            self.assertEqual(snapshot["counts"][OMS.OUTBOUND_NEW_ORDER], 2)
            self.assertEqual(snapshot["counts"][OMS.OUTBOUND_REDUCE_ORDER], 1)
            self.assertEqual(snapshot["counts"][OMS.OUTBOUND_CANCEL], 1)
            self.assertEqual(len(gateway.cancel_requests), 1)
        finally:
            oms.stop()
            with data_cache._lock:
                data_cache.mark_prices.pop("BTCUSDT", None)
                data_cache.mark_update_times.pop("BTCUSDT", None)

    def test_strategy_budget_reservation_is_atomic_across_concurrent_submits(self):
        gateway = DummyGateway()
        config = self.make_config()
        config["oms"]["duplicate_intent_window_sec"] = 0.0
        config["risk"]["strategy_risk_budgets"] = {
            "enabled": True,
            "require_explicit_strategy": True,
            "budgets": {
                "alpha": {
                    "max_gross_notional": 500.0,
                    "max_symbol_notional": 500.0,
                }
            },
        }
        oms = OMS(DummyEngine(), gateway, config)
        results = []
        result_lock = threading.Lock()
        try:
            oms.state = LifecycleState.LIVE
            oms.account.force_sync(1000.0, 0.0, available=1000.0)
            data_cache.update_mark_price(
                types.SimpleNamespace(
                    symbol="BTCUSDT",
                    mark_price=100.0,
                    datetime=None,
                )
            )

            def submit(index):
                result = oms.submit_order(
                    OrderIntent(
                        "alpha",
                        "BTCUSDT",
                        Side.BUY,
                        100.0 + index * 0.01,
                        1.0,
                    )
                )
                with result_lock:
                    results.append(result)

            workers = [
                threading.Thread(target=submit, args=(index,))
                for index in range(20)
            ]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join()

            accepted = [result for result in results if result.accepted]
            rejected = [result for result in results if not result.accepted]
            self.assertEqual(len(accepted), 5)
            self.assertEqual(len(rejected), 15)
            self.assertTrue(
                all(
                    result.reason.startswith("strategy_budget_limit:")
                    for result in rejected
                )
            )
            snapshot = oms.get_strategy_risk_budget_snapshot()
            self.assertEqual(
                snapshot["ledger"]["alpha"]["BTCUSDT"]["open_buy_qty"],
                5.0,
            )
        finally:
            oms.stop()
            with data_cache._lock:
                data_cache.mark_prices.pop("BTCUSDT", None)
                data_cache.mark_update_times.pop("BTCUSDT", None)

    def test_unconfigured_strategy_is_rejected_but_reduce_only_remains_allowed(self):
        gateway = DummyGateway()
        config = self.make_config()
        config["risk"]["strategy_risk_budgets"] = {
            "enabled": True,
            "require_explicit_strategy": True,
            "budgets": {
                "alpha": {
                    "max_gross_notional": 500.0,
                    "max_symbol_notional": 500.0,
                }
            },
        }
        oms = OMS(DummyEngine(), gateway, config)
        try:
            oms.state = LifecycleState.LIVE
            oms.exposure.force_sync("BTCUSDT", 1.0, 100.0)
            oms.exposure.on_strategy_fill(
                "alpha",
                "BTCUSDT",
                Side.BUY,
                1.0,
                100.0,
            )
            oms.account.force_sync(1000.0, 0.0, available=1000.0)
            data_cache.update_mark_price(
                types.SimpleNamespace(
                    symbol="BTCUSDT",
                    mark_price=100.0,
                    datetime=None,
                )
            )

            opening = oms.submit_order(
                OrderIntent("beta", "BTCUSDT", Side.BUY, 100.0, 0.1)
            )
            self.assertFalse(opening.accepted)
            self.assertEqual(opening.reason, "strategy_budget_unconfigured:beta")

            reduction = oms.submit_order(
                OrderIntent(
                    "beta",
                    "BTCUSDT",
                    Side.SELL,
                    100.0,
                    0.5,
                    order_type="MARKET",
                    time_in_force="IOC",
                    reduce_only=True,
                    policy=ExecutionPolicy.AGGRESSIVE,
                )
            )
            self.assertTrue(reduction.accepted)
        finally:
            oms.stop()
            with data_cache._lock:
                data_cache.mark_prices.pop("BTCUSDT", None)
                data_cache.mark_update_times.pop("BTCUSDT", None)

    def test_strategy_gross_budget_aggregates_across_symbols(self):
        gateway = DummyGateway()
        config = self.make_config()
        config["symbols"] = ["BTCUSDT", "ETHUSDT"]
        config["risk"]["strategy_risk_budgets"] = {
            "enabled": True,
            "require_explicit_strategy": True,
            "budgets": {
                "alpha": {
                    "max_gross_notional": 500.0,
                    "max_symbol_notional": 500.0,
                }
            },
        }
        oms = OMS(DummyEngine(), gateway, config)
        try:
            oms.state = LifecycleState.LIVE
            oms.account.force_sync(1000.0, 0.0, available=1000.0)
            for symbol in config["symbols"]:
                data_cache.update_mark_price(
                    types.SimpleNamespace(
                        symbol=symbol,
                        mark_price=100.0,
                        datetime=None,
                    )
                )

            btc = oms.submit_order(
                OrderIntent("alpha", "BTCUSDT", Side.BUY, 100.0, 3.0)
            )
            eth = oms.submit_order(
                OrderIntent("alpha", "ETHUSDT", Side.BUY, 100.0, 3.0)
            )

            self.assertTrue(btc.accepted)
            self.assertFalse(eth.accepted)
            self.assertIn("Strategy Gross Exposure", eth.reason)
        finally:
            oms.stop()
            with data_cache._lock:
                for symbol in config["symbols"]:
                    data_cache.mark_prices.pop(symbol, None)
                    data_cache.mark_update_times.pop(symbol, None)

    def test_strategy_fill_attribution_replays_from_durable_execution_log(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            journal_path = os.path.join(temp_dir, "oms_journal.jsonl")
            config = self.make_journaled_config(journal_path)
            config["risk"]["strategy_risk_budgets"] = {
                "enabled": True,
                "require_explicit_strategy": True,
                "budgets": {
                    "alpha": {
                        "max_gross_notional": 500.0,
                        "max_symbol_notional": 500.0,
                    }
                },
            }
            gateway = DummyGateway()
            oms = OMS(DummyEngine(), gateway, config)
            recovered = None
            try:
                oms.state = LifecycleState.LIVE
                oms.account.force_sync(1000.0, 0.0, available=1000.0)
                data_cache.update_mark_price(
                    types.SimpleNamespace(
                        symbol="BTCUSDT",
                        mark_price=100.0,
                        datetime=None,
                    )
                )
                submitted = oms.submit_order(
                    OrderIntent("alpha", "BTCUSDT", Side.BUY, 100.0, 1.0)
                )
                self.assertTrue(submitted.accepted)
                oms._apply_event(
                    Event(
                        EVENT_EXCHANGE_ORDER_UPDATE,
                        ExchangeOrderUpdate(
                            client_oid=submitted.client_oid,
                            exchange_oid="ex-order-1",
                            symbol="BTCUSDT",
                            status="FILLED",
                            filled_qty=1.0,
                            filled_price=100.0,
                            cum_filled_qty=1.0,
                            update_time=1000.0,
                            seq=1,
                            trade_id=901,
                        ),
                    )
                )
                self.assertEqual(
                    oms.exposure.strategy_net_positions[("alpha", "BTCUSDT")],
                    1.0,
                )
                oms.stop()

                recovered = OMS(DummyEngine(), DummyGateway(), config)
                self.assertEqual(
                    recovered.exposure.strategy_net_positions[
                        ("alpha", "BTCUSDT")
                    ],
                    1.0,
                )
                self.assertEqual(
                    recovered.exposure.strategy_avg_prices[
                        ("alpha", "BTCUSDT")
                    ],
                    100.0,
                )
            finally:
                if recovered is not None:
                    recovered.stop()
                elif getattr(oms, "_stopped", False) is False:
                    oms.stop()
                with data_cache._lock:
                    data_cache.mark_prices.pop("BTCUSDT", None)
                    data_cache.mark_update_times.pop("BTCUSDT", None)

    def test_journal_rebuild_bounds_terminal_state_and_compacts_cursor_ids(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            journal_path = os.path.join(temp_dir, "oms_journal.jsonl")
            config = self.make_journaled_config(journal_path)
            config["oms"]["tombstone_max"] = 5
            journal = OMSJournal(config)
            order_count = 40
            for index in range(order_count):
                side = Side.BUY if index % 2 == 0 else Side.SELL
                order = Order(
                    f"bounded-{index}",
                    OrderIntent("alpha", "BTCUSDT", side, 100.0, 1.0),
                )
                order.mark_submitting()
                order.mark_pending_ack(f"exchange-{index}")
                order.mark_new(f"exchange-{index}", update_time=float(index + 1))
                journal.append("order_snapshot", order.to_record())
                journal.append(
                    "execution_record",
                    {
                        "execution_id": f"BINANCE:BTCUSDT:{index}",
                        "venue": "BINANCE",
                        "client_oid": order.client_oid,
                        "exchange_oid": order.exchange_oid,
                        "strategy_id": "alpha",
                        "symbol": "BTCUSDT",
                        "side": side.value,
                        "fill_qty": 1.0,
                        "fill_price": 100.0,
                        "cum_filled_qty": 1.0,
                        "exchange_status": "FILLED",
                        "exchange_time": float(index + 1),
                        "trade_id": index,
                    },
                )
                order.add_fill(
                    1.0,
                    100.0,
                    update_time=float(index + 1),
                    seq=index + 1,
                    exchange_status="FILLED",
                )
                journal.append("order_snapshot", order.to_record())
                journal.append(
                    "trade_cursor_advanced",
                    {
                        "symbol": "BTCUSDT",
                        "trade_id": index,
                        "trade_time": float(index + 1),
                        "source": "rest_backfill",
                    },
                )

            recovered = OMS(DummyEngine(), DummyGateway(), config)
            try:
                self.assertEqual(
                    recovered.exposure.strategy_net_positions[
                        ("alpha", "BTCUSDT")
                    ],
                    0.0,
                )
                self.assertLessEqual(
                    recovered.rebuild_summary["recovered_orders"],
                    config["oms"]["tombstone_max"],
                )
                self.assertEqual(recovered.execution_ids, set())
                self.assertEqual(
                    recovered.rebuild_summary["compacted_execution_ids"],
                    order_count,
                )
                self.assertLessEqual(
                    len(recovered.terminated_oids),
                    config["oms"]["tombstone_max"],
                )
            finally:
                recovered.stop()

    def test_unattributed_position_residual_is_assigned_to_recovery_bucket(self):
        owner = OMS(DummyEngine(), DummyGateway(), self.make_config())
        exposure = owner.exposure
        try:
            exposure.on_strategy_fill(
                "alpha",
                "BTCUSDT",
                Side.BUY,
                1.0,
                100.0,
            )
            residual = exposure.reconcile_strategy_position(
                "BTCUSDT",
                account_position=2.0,
                price=101.0,
            )
            self.assertEqual(residual, 1.0)
            self.assertEqual(
                exposure.strategy_net_positions[("exchange_recovery", "BTCUSDT")],
                1.0,
            )

            residual = exposure.reconcile_strategy_position(
                "BTCUSDT",
                account_position=0.0,
                price=102.0,
            )
            self.assertEqual(residual, -1.0)
        finally:
            owner.stop()

    def test_execution_without_local_order_replays_into_recovery_strategy(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            journal_path = os.path.join(temp_dir, "oms_journal.jsonl")
            config = self.make_journaled_config(journal_path)
            journal = OMSJournal(config)
            journal.append(
                "execution_record",
                {
                    "execution_id": "BINANCE:BTCUSDT:external-1",
                    "venue": "BINANCE",
                    "client_oid": "",
                    "exchange_oid": "external-order",
                    "symbol": "BTCUSDT",
                    "side": "BUY",
                    "fill_qty": 0.25,
                    "fill_price": 100.0,
                    "cum_filled_qty": 0.25,
                    "exchange_status": "FILLED",
                    "exchange_time": 1000.0,
                    "trade_id": 902,
                },
            )

            recovered = OMS(DummyEngine(), DummyGateway(), config)
            try:
                self.assertEqual(
                    recovered.exposure.strategy_net_positions[
                        ("exchange_recovery", "BTCUSDT")
                    ],
                    0.25,
                )
                self.assertIn(
                    "BINANCE:BTCUSDT:external-1",
                    recovered.execution_ids,
                )
            finally:
                recovered.stop()

    def test_message_budget_is_atomic_under_concurrent_submits(self):
        gateway = DummyGateway()
        config = self.make_config()
        config["oms"]["duplicate_intent_window_ms"] = 0.0
        config["oms"]["outbound_message_budget"] = {
            "enabled": True,
            "window_sec": 1.0,
            "max_total_messages_per_window": 100,
            "max_new_orders_per_window": 5,
            "max_reduce_orders_per_window": 10,
            "max_cancel_messages_per_window": 20,
            "reserved_risk_messages_per_window": 1,
            "reserved_cancel_messages_per_window": 1,
        }
        oms = OMS(DummyEngine(), gateway, config)
        results = []
        barrier = threading.Barrier(20)
        try:
            oms.state = LifecycleState.LIVE
            oms.account.force_sync(1000.0, 0.0, available=1000.0)
            data_cache.update_mark_price(
                types.SimpleNamespace(
                    symbol="BTCUSDT",
                    mark_price=100.0,
                    datetime=None,
                )
            )

            def submit(index):
                barrier.wait()
                results.append(
                    oms.submit_order(
                        OrderIntent(
                            f"strategy-{index}",
                            "BTCUSDT",
                            Side.BUY,
                            100.0 + index * 0.01,
                            0.01,
                        )
                    )
                )

            workers = [
                threading.Thread(target=submit, args=(index,))
                for index in range(20)
            ]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(timeout=5.0)

            self.assertTrue(all(not worker.is_alive() for worker in workers))
            self.assertEqual(sum(result.accepted for result in results), 5)
            self.assertEqual(len(gateway.sent_orders), 5)
            self.assertEqual(
                oms.get_outbound_message_budget_snapshot()["counts"][
                    OMS.OUTBOUND_NEW_ORDER
                ],
                5,
            )
        finally:
            oms.stop()
            with data_cache._lock:
                data_cache.mark_prices.pop("BTCUSDT", None)
                data_cache.mark_update_times.pop("BTCUSDT", None)

    def test_cancel_capacity_is_reserved_when_order_budget_is_full(self):
        gateway = DummyGateway()
        gateway.cancel_response = DummyResponse(200, {})
        config = self.make_config()
        config["oms"]["outbound_message_budget"] = {
            "enabled": True,
            "window_sec": 0.05,
            "max_total_messages_per_window": 2,
            "max_new_orders_per_window": 1,
            "max_reduce_orders_per_window": 1,
            "max_cancel_messages_per_window": 1,
            "reserved_risk_messages_per_window": 1,
            "reserved_cancel_messages_per_window": 1,
        }
        oms = OMS(DummyEngine(), gateway, config)
        try:
            oms.state = LifecycleState.LIVE
            oms.account.force_sync(1000.0, 0.0, available=1000.0)
            data_cache.update_mark_price(
                types.SimpleNamespace(
                    symbol="BTCUSDT",
                    mark_price=100.0,
                    datetime=None,
                )
            )
            submitted = oms.submit_order(
                OrderIntent("alpha", "BTCUSDT", Side.BUY, 100.0, 0.1)
            )
            self.assertTrue(submitted.accepted)

            self.assertTrue(oms.cancel_order(submitted.client_oid))
            self.assertEqual(len(gateway.cancel_requests), 1)
            self.assertNotIn(
                submitted.client_oid,
                oms._deferred_cancel_oids,
            )
        finally:
            oms.stop()
            with data_cache._lock:
                data_cache.mark_prices.pop("BTCUSDT", None)
                data_cache.mark_update_times.pop("BTCUSDT", None)

    def test_local_stp_rejects_crossing_order_and_sets_exchange_guard(self):
        gateway = DummyGateway()
        config = self.make_config()
        config["oms"]["self_trade_prevention"] = {
            "enabled": True,
            "local_cross_check": True,
            "exchange_mode": "EXPIRE_MAKER",
        }
        oms = OMS(DummyEngine(), gateway, config)
        try:
            oms.state = LifecycleState.LIVE
            oms.account.force_sync(1000.0, 0.0, available=1000.0)
            data_cache.update_mark_price(
                types.SimpleNamespace(
                    symbol="BTCUSDT",
                    mark_price=100.0,
                    datetime=None,
                )
            )

            resting_bid = oms.submit_order(
                OrderIntent("maker", "BTCUSDT", Side.BUY, 100.0, 0.1)
            )
            crossing_ask = oms.submit_order(
                OrderIntent("taker", "BTCUSDT", Side.SELL, 99.0, 0.1)
            )
            non_crossing_ask = oms.submit_order(
                OrderIntent("maker-2", "BTCUSDT", Side.SELL, 101.0, 0.1)
            )

            self.assertTrue(resting_bid.accepted)
            self.assertFalse(crossing_ask.accepted)
            self.assertTrue(
                crossing_ask.reason.startswith(
                    "self_trade_prevention:crossing_active_order:"
                )
            )
            self.assertTrue(non_crossing_ask.accepted)
            self.assertEqual(len(gateway.sent_orders), 2)
            self.assertTrue(
                all(
                    request.self_trade_prevention_mode == "EXPIRE_MAKER"
                    for request, _client_oid in gateway.sent_orders
                )
            )
        finally:
            oms.stop()
            with data_cache._lock:
                data_cache.mark_prices.pop("BTCUSDT", None)
                data_cache.mark_update_times.pop("BTCUSDT", None)

    def test_invalid_exchange_stp_mode_fails_during_oms_construction(self):
        config = self.make_config()
        config["oms"]["self_trade_prevention"] = {
            "enabled": True,
            "exchange_mode": "NONE",
        }

        with self.assertRaisesRegex(ValueError, "Unsupported Binance STP mode"):
            OMS(DummyEngine(), DummyGateway(), config)

    def test_emergency_flatten_submits_reduce_only_market_order(self):
        gateway = DummyGateway()
        gateway.positions = [{"symbol": "BTCUSDT", "positionAmt": "1.5", "entryPrice": "100.0"}]
        oms = OMS(DummyEngine(), gateway, self.make_config())
        try:
            oms.exposure.force_sync("BTCUSDT", 1.5, 100.0)
            oms.halt_system("kill:test")

            submitted = oms.emergency_reduce_only_flatten("kill:test")

            self.assertEqual(submitted, 1)
            sent_req, client_oid = gateway.sent_orders[-1]
            self.assertTrue(client_oid.startswith("EMG_"))
            self.assertLessEqual(len(client_oid), 36)
            self.assertEqual(sent_req.order_type, "MARKET")
            self.assertTrue(sent_req.reduce_only)
            self.assertEqual(sent_req.side, "SELL")
            self.assertTrue(oms.orders[client_oid].intent.reduce_only)
        finally:
            oms.stop()

    def test_duplicate_active_intent_is_rejected(self):
        gateway = DummyGateway()
        config = self.make_config()
        config["oms"].update(
            {
                "duplicate_intent_window_ms": 1000,
                "max_total_active_orders": 100,
                "max_symbol_active_orders": 100,
                "max_strategy_active_orders": 100,
                "max_strategy_symbol_active_orders": 100,
            }
        )
        oms = OMS(DummyEngine(), gateway, config)
        try:
            oms.state = LifecycleState.LIVE
            oms.exposure.check_risk = lambda *args, **kwargs: (True, "")

            first = oms.submit_order(OrderIntent("alpha", "BTCUSDT", Side.BUY, 100.0, 1.0))
            second = oms.submit_order(OrderIntent("alpha", "BTCUSDT", Side.BUY, 100.0, 1.0))

            self.assertTrue(first.accepted)
            self.assertFalse(second.accepted)
            self.assertIn("duplicate_active_intent", second.reason)
        finally:
            oms.stop()

    def test_concurrent_symbol_rejection_logs_are_throttled(self):
        oms = OMS(DummyEngine(), DummyGateway(), self.make_config())
        try:
            component = oms.order_submission
            reasons = [
                "Concurrent Symbol Limit: active=2>=2 target=ETHUSDT",
                "Concurrent Symbol Limit: active=2>=2 target=SOLUSDT",
                "Concurrent Symbol Limit: active=2>=2 target=XAUUSDT",
            ]
            monotonic_values = iter([100.0, 101.0, 106.0])
            original_clock = oms.clock
            oms.clock = types.SimpleNamespace(
                monotonic=lambda: next(monotonic_values),
            )
            try:
                with patch("oms.order_submission.logger.warning") as warning:
                    for reason in reasons:
                        component._log_risk_rejection(reason)
            finally:
                oms.clock = original_clock

            self.assertEqual(warning.call_count, 2)
            self.assertIn(reasons[0], warning.call_args_list[0].args[0])
            self.assertIn(reasons[2], warning.call_args_list[1].args[0])
            self.assertIn(
                "suppressed 1 similar rejections",
                warning.call_args_list[1].args[0],
            )
        finally:
            oms.stop()

    def test_strategy_symbol_active_order_cap_rejects_runaway_submissions(self):
        gateway = DummyGateway()
        config = self.make_config()
        config["oms"].update(
            {
                "duplicate_intent_window_ms": 0,
                "max_total_active_orders": 100,
                "max_symbol_active_orders": 100,
                "max_strategy_active_orders": 100,
                "max_strategy_symbol_active_orders": 1,
            }
        )
        oms = OMS(DummyEngine(), gateway, config)
        try:
            oms.state = LifecycleState.LIVE
            oms.exposure.check_risk = lambda *args, **kwargs: (True, "")

            first = oms.submit_order(OrderIntent("alpha", "BTCUSDT", Side.BUY, 100.0, 1.0))
            second = oms.submit_order(OrderIntent("alpha", "BTCUSDT", Side.BUY, 100.1, 1.0))

            self.assertTrue(first.accepted)
            self.assertFalse(second.accepted)
            self.assertIn("active_order_limit:strategy_symbol", second.reason)
        finally:
            oms.stop()

    def test_restart_after_halt_requires_manual_rearm_before_bootstrap(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            journal_path = os.path.join(tmpdir, "oms_journal.jsonl")
            config = self.make_journaled_config(journal_path)

            oms = OMS(DummyEngine(), DummyGateway(), config)
            oms.halt_system("fatal:test")
            oms.stop()

            recovered = OMS(DummyEngine(), DummyGateway(), config)
            try:
                full_reset_calls = []
                recovered._perform_full_reset = lambda: full_reset_calls.append("reset")

                self.assertEqual(recovered.state, LifecycleState.HALTED)
                self.assertTrue(recovered.manual_rearm_required)
                self.assertFalse(recovered.bootstrap())
                self.assertEqual(full_reset_calls, [])

                recovered._perform_full_reset = lambda: setattr(recovered, "state", LifecycleState.LIVE)
                self.assertTrue(recovered.rearm_system("operator_ack"))
                self.assertFalse(recovered.manual_rearm_required)
            finally:
                recovered.stop()

    def test_bootstrap_blocked_halt_still_refreshes_account_snapshot(self):
        gateway = DummyGateway()
        gateway.account = {
            "totalWalletBalance": "4999.342098",
            "totalInitialMargin": "0",
            "availableBalance": "4999.342098",
            "assets": [
                {
                    "asset": "USDC",
                    "walletBalance": "4999.342098",
                    "availableBalance": "4999.342098",
                }
            ],
        }
        oms = OMS(DummyEngine(), gateway, self.make_config())
        try:
            oms.halt_system("processing_lag:test")

            self.assertFalse(oms.bootstrap())
            self.assertEqual(oms.state, LifecycleState.HALTED)
            self.assertAlmostEqual(oms.account.balance, 4999.342098)
            self.assertAlmostEqual(oms.account.balances["USDC"], 4999.342098)
            self.assertTrue(oms.account.exchange_balance_synced)
        finally:
            oms.stop()

    def test_restart_restores_scoped_guards_from_journal(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            journal_path = os.path.join(tmpdir, "oms_journal.jsonl")
            config = self.make_journaled_config(journal_path)

            oms = OMS(DummyEngine(), DummyGateway(), config)
            oms.freeze_symbol("BTCUSDT", "latency:test", cancel_active_orders=False)
            oms.freeze_venue("BINANCE", "system_health:WS_PARSE_ERROR", cancel_active_orders=False)
            oms.freeze_strategy("alpha", "manual:test", cancel_active_orders=False)
            oms.freeze_strategy("beta", "manual:symbol", symbol="BTCUSDT", cancel_active_orders=False)
            oms.stop()

            recovered = OMS(DummyEngine(), DummyGateway(), config)
            try:
                self.assertEqual(recovered.get_symbol_freeze_reason("BTCUSDT"), "latency:test")
                self.assertEqual(
                    recovered.get_venue_freeze_reason("BINANCE"),
                    "system_health:WS_PARSE_ERROR",
                )
                self.assertEqual(recovered.get_strategy_freeze_reason("alpha"), "manual:test")
                self.assertEqual(
                    recovered.get_strategy_freeze_reason("beta", "BTCUSDT"),
                    "manual:symbol",
                )
                self.assertEqual(recovered.state, LifecycleState.FROZEN)
                self.assertFalse(recovered.rebuild_summary["clean_shutdown"])
            finally:
                recovered.stop()

    def test_restart_preserves_only_active_venue_guard_owners(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            journal_path = os.path.join(tmpdir, "oms_journal.jsonl")
            config = self.make_journaled_config(journal_path)

            oms = OMS(DummyEngine(), DummyGateway(), config)
            lag_epoch = oms.freeze_venue(
                "BINANCE",
                "event_engine_backlog:market:first",
                cancel_active_orders=False,
            )
            transport_epoch = oms.freeze_venue(
                "BINANCE",
                "system_health:WS_TRANSPORT_DROP:first",
                cancel_active_orders=False,
            )
            self.assertTrue(
                oms.clear_venue_freeze(
                    "BINANCE",
                    reason="processing recovered",
                    expected_owner="event_engine_backlog",
                    expected_epoch=lag_epoch,
                    expected_reason="event_engine_backlog:market:first",
                )
            )
            self.assertEqual(
                set(oms.get_venue_freeze_owners("BINANCE")),
                {"system_health:transport"},
            )
            oms.stop()

            recovered = OMS(DummyEngine(), DummyGateway(), config)
            try:
                self.assertEqual(
                    recovered.get_venue_freeze_owners("BINANCE"),
                    {
                        "system_health:transport": {
                            "reason": "system_health:WS_TRANSPORT_DROP:first",
                            "epoch": transport_epoch,
                        }
                    },
                )
                self.assertEqual(
                    recovered.get_venue_freeze_reason("BINANCE"),
                    "system_health:WS_TRANSPORT_DROP:first",
                )
            finally:
                recovered.stop()

    def test_guard_replay_ignores_stale_freeze_and_clear_epochs(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            journal_path = os.path.join(tmpdir, "oms_journal.jsonl")
            config = self.make_journaled_config(journal_path)

            oms = OMS(DummyEngine(), DummyGateway(), config)
            oms._audit(
                "symbol_frozen",
                symbol="BTCUSDT",
                reason="latency:new",
                owner="latency",
                epoch=5,
            )
            oms._audit(
                "symbol_frozen",
                symbol="BTCUSDT",
                reason="latency:old",
                owner="latency",
                epoch=4,
            )
            oms._audit(
                "symbol_unfrozen",
                symbol="BTCUSDT",
                previous_reason="latency:old",
                owner="latency",
                epoch=4,
            )
            oms._audit(
                "venue_frozen",
                venue="BINANCE",
                reason="system_health:WS_TRANSPORT_DROP:new",
                owner="system_health:transport",
                epoch=9,
            )
            oms._audit(
                "venue_frozen",
                venue="BINANCE",
                reason="system_health:WS_TRANSPORT_DROP:old",
                owner="system_health:transport",
                epoch=8,
            )
            oms._audit(
                "venue_unfrozen",
                venue="BINANCE",
                previous_reason="system_health:WS_TRANSPORT_DROP:old",
                owner="system_health:transport",
                epoch=8,
            )
            oms.stop()

            recovered = OMS(DummyEngine(), DummyGateway(), config)
            try:
                self.assertEqual(
                    recovered.get_symbol_freeze_owners("BTCUSDT"),
                    {
                        "latency": {
                            "reason": "latency:new",
                            "epoch": 5,
                        }
                    },
                )
                self.assertEqual(
                    recovered.get_venue_freeze_owners("BINANCE"),
                    {
                        "system_health:transport": {
                            "reason": (
                                "system_health:WS_TRANSPORT_DROP:new"
                            ),
                            "epoch": 9,
                        }
                    },
                )
            finally:
                recovered.stop()

    def test_dirty_shutdown_boots_into_frozen_reconcile_mode(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            journal_path = os.path.join(tmpdir, "oms_journal.jsonl")
            config = self.make_journaled_config(journal_path)

            crashed = OMS(DummyEngine(), DummyGateway(), config)
            crashed.state = LifecycleState.LIVE
            crashed._audit("lifecycle", state=LifecycleState.LIVE.value, reason="simulated_live")
            crashed.order_monitor.stop()

            recovered = OMS(DummyEngine(), DummyGateway(), config)
            try:
                reconcile_calls = []
                recovered.trigger_reconcile = (
                    lambda reason, suspicious_oid=None: reconcile_calls.append((reason, suspicious_oid))
                )

                self.assertTrue(recovered.rebuild_summary["dirty_shutdown"])
                self.assertEqual(recovered.state, LifecycleState.FROZEN)
                self.assertEqual(recovered.last_freeze_reason, "Recovered unclean shutdown")
                self.assertTrue(recovered.bootstrap())
                self.assertEqual(reconcile_calls, [("Recovered guarded state", None)])
            finally:
                recovered.stop()

    def test_recovered_guards_are_cleared_after_successful_reconcile(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            journal_path = os.path.join(tmpdir, "oms_journal.jsonl")
            config = self.make_journaled_config(journal_path)

            oms = OMS(DummyEngine(), DummyGateway(), config)
            oms.freeze_strategy("alpha", "manual:test", cancel_active_orders=False)
            oms.stop()

            recovered = OMS(DummyEngine(), DummyGateway(), config)
            try:
                self.assertEqual(recovered.state, LifecycleState.FROZEN)
                self.assertEqual(recovered.get_strategy_freeze_reason("alpha"), "manual:test")
                self.assertFalse(recovered.can_submit_for_strategy("alpha", "BTCUSDT"))

                recovered.state = LifecycleState.RECONCILING
                recovered._sync_capability_mode("test_reconcile")
                recovered._execute_reconcile(None)

                self.assertEqual(recovered.state, LifecycleState.LIVE)
                self.assertEqual(recovered.get_strategy_freeze_reason("alpha"), "")
                self.assertTrue(recovered.can_submit_for_strategy("alpha", "BTCUSDT"))
            finally:
                recovered.stop()

    def test_symbol_guard_owner_registry_survives_journal_replay(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            journal_path = os.path.join(tmpdir, "oms_journal.jsonl")
            config = self.make_journaled_config(journal_path)

            oms = OMS(DummyEngine(), DummyGateway(), config)
            oms.freeze_symbol(
                "BTCUSDT",
                "system_health:FATAL_GAP:77",
                cancel_active_orders=False,
            )
            latency_epoch = oms.freeze_symbol(
                "BTCUSDT",
                "latency:300ms>100ms",
                cancel_active_orders=False,
            )
            oms.clear_symbol_freeze(
                "BTCUSDT",
                reason="latency recovered",
                expected_epoch=latency_epoch,
                expected_reason="latency:300ms>100ms",
            )
            oms.stop()

            recovered = OMS(DummyEngine(), DummyGateway(), config)
            try:
                owners = recovered.get_symbol_freeze_owners("BTCUSDT")
                self.assertEqual(
                    set(owners),
                    {"system_health:orderbook"},
                )
                self.assertEqual(
                    owners["system_health:orderbook"]["reason"],
                    "system_health:FATAL_GAP:77",
                )
                self.assertEqual(recovered.state, LifecycleState.FROZEN)
            finally:
                recovered.stop()


class DummyTruthProvider:
    gateway_name = "BINANCE"

    def __init__(self):
        self.account = {
            "totalWalletBalance": "1000",
            "totalInitialMargin": "0",
            "availableBalance": "1000",
        }
        self.positions = []
        self.open_orders = []
        self.incomes = []
        self.income_queries = []

    def get_account_info(self):
        return self.account

    def get_all_positions(self):
        return self.positions

    def get_open_orders(self):
        return self.open_orders

    def get_income_history(self, **kwargs):
        self.income_queries.append(dict(kwargs))
        return list(self.incomes)


class TruthMonitorTests(unittest.TestCase):
    def make_config(self):
        return {
            "symbols": ["BTCUSDT"],
            "system": {"market_data": {"environment": "production"}},
            "account": {
                "initial_balance_usdt": 1000.0,
                "leverage": 10,
            },
            "backtest": {
                "taker_fee": 0.0,
                "maker_fee": 0.0,
            },
            "oms": {
                "journal_enabled": False,
                "replay_journal_on_startup": False,
                "truth_monitor": {
                    "poll_interval_sec": 0.0,
                    "api_freeze_threshold": 2,
                    "api_halt_threshold": 3,
                    "clean_polls_to_clear": 2,
                },
            },
            "risk": {
                "limits": {
                    "max_pos_notional": 5000.0,
                }
            },
        }

    def test_truth_monitor_freezes_symbol_and_reconciles_on_remote_order_mismatch(self):
        oms = OMS(DummyEngine(), DummyGateway(), self.make_config())
        provider = DummyTruthProvider()
        provider.open_orders = [
            {
                "symbol": "BTCUSDT",
                "orderId": 999,
                "clientOrderId": "ghost-999",
                "side": "BUY",
            }
        ]
        monitor = TruthMonitor(oms, provider, self.make_config(), start_thread=False)
        try:
            oms.state = LifecycleState.LIVE
            called = []
            oms.trigger_reconcile = lambda reason, suspicious_oid=None: called.append((reason, suspicious_oid))

            # One poll can catch an order in flight; the same ghost order on
            # the next poll is a real mismatch.
            self.assertFalse(monitor.poll_once())
            self.assertFalse(oms.get_symbol_freeze_reason("BTCUSDT"))
            self.assertEqual(called, [])

            monitor.poll_once()

            self.assertTrue(oms.get_symbol_freeze_reason("BTCUSDT").startswith("truth_plane:open_order_mismatch"))
            self.assertEqual(called, [("Truth plane open order mismatch", None)])
        finally:
            oms.stop()

    def test_truth_monitor_ignores_open_order_difference_that_clears_next_poll(self):
        oms = OMS(DummyEngine(), DummyGateway(), self.make_config())
        provider = DummyTruthProvider()
        monitor = TruthMonitor(oms, provider, self.make_config(), start_thread=False)
        try:
            oms.state = LifecycleState.LIVE
            called = []
            oms.trigger_reconcile = lambda reason, suspicious_oid=None: called.append((reason, suspicious_oid))

            # A cancel acknowledged locally but still in the venue snapshot,
            # then a different in-flight order on the next poll.
            for order_id in (101, 102):
                provider.open_orders = [
                    {
                        "symbol": "BTCUSDT",
                        "orderId": order_id,
                        "clientOrderId": f"in-flight-{order_id}",
                        "side": "SELL",
                    }
                ]
                self.assertFalse(monitor.poll_once())
            provider.open_orders = []
            monitor.poll_once()

            self.assertFalse(oms.get_symbol_freeze_reason("BTCUSDT"))
            self.assertEqual(called, [])
            self.assertEqual(monitor.pending_open_order_mismatch, frozenset())
        finally:
            oms.stop()

    def test_truth_monitor_clears_transient_guards_after_clean_polls(self):
        oms = OMS(DummyEngine(), DummyGateway(), self.make_config())
        provider = DummyTruthProvider()
        monitor = TruthMonitor(oms, provider, self.make_config(), start_thread=False)
        try:
            oms.state = LifecycleState.LIVE
            oms.freeze_symbol("BTCUSDT", "truth_plane:position_mismatch", cancel_active_orders=False)

            monitor.poll_once()
            monitor.poll_once()

            self.assertEqual(oms.get_symbol_freeze_reason("BTCUSDT"), "")
        finally:
            oms.stop()

    def test_truth_monitor_freezes_venue_then_halts_on_api_blindness(self):
        oms = OMS(DummyEngine(), DummyGateway(), self.make_config())
        provider = DummyTruthProvider()
        provider.account = None
        provider.positions = None
        provider.open_orders = None
        monitor = TruthMonitor(oms, provider, self.make_config(), start_thread=False)
        try:
            oms.state = LifecycleState.LIVE

            monitor.poll_once()
            self.assertEqual(oms.get_venue_freeze_reason("BINANCE"), "")

            monitor.poll_once()
            self.assertTrue(oms.get_venue_freeze_reason("BINANCE").startswith("truth_plane:api_unreachable"))

            monitor.poll_once()
            self.assertEqual(oms.state, LifecycleState.HALTED)
        finally:
            oms.stop()

    def test_truth_monitor_api_recovery_requires_clean_poll_quorum(self):
        oms = OMS(DummyEngine(), DummyGateway(), self.make_config())
        provider = DummyTruthProvider()
        monitor = TruthMonitor(oms, provider, self.make_config(), start_thread=False)
        try:
            oms.state = LifecycleState.LIVE
            provider.account = None
            provider.positions = None
            provider.open_orders = None
            monitor.poll_once()
            monitor.poll_once()
            self.assertTrue(
                oms.get_venue_freeze_reason("BINANCE").startswith(
                    "truth_plane:api_unreachable"
                )
            )

            provider.account = {
                "totalWalletBalance": "1000",
                "totalInitialMargin": "0",
            }
            provider.positions = []
            provider.open_orders = []
            monitor.poll_once()
            self.assertTrue(oms.get_venue_freeze_reason("BINANCE"))

            monitor.poll_once()
            self.assertEqual(oms.get_venue_freeze_reason("BINANCE"), "")
        finally:
            oms.stop()

    def test_truth_monitor_syncs_exchange_maintenance_margin_truth(self):
        engine = DummyEngine()
        config = self.make_config()
        oms = OMS(engine, DummyGateway(), config)
        provider = DummyTruthProvider()
        provider.account.update(
            {
                "totalMaintMargin": "250.0",
                "totalMarginBalance": "500.0",
            }
        )
        monitor = TruthMonitor(oms, provider, config, start_thread=False)
        try:
            oms.state = LifecycleState.LIVE

            self.assertTrue(monitor.poll_once())

            self.assertTrue(oms.account.margin_snapshot_synced)
            self.assertAlmostEqual(oms.account.maintenance_margin, 250.0)
            self.assertAlmostEqual(oms.account.margin_balance, 500.0)
            self.assertAlmostEqual(oms.account.maintenance_margin_ratio, 0.5)
            account_events = [event for event in engine.events if event.type == EVENT_ACCOUNT_UPDATE]
            self.assertTrue(account_events)
            self.assertTrue(account_events[-1].data.margin_snapshot_synced)
        finally:
            oms.stop()

    def test_truth_monitor_syncs_external_cash_flow_through_independent_provider(self):
        engine = DummyEngine()
        config = self.make_config()
        config["risk"]["cash_flow_truth"] = {
            "enabled": True,
            "require_snapshot": True,
            "poll_interval_sec": 30.0,
            "external_income_types": ["TRANSFER"],
        }
        oms = OMS(engine, DummyGateway(), config)
        provider = DummyTruthProvider()
        provider.incomes = [
            {
                "incomeType": "TRANSFER",
                "tranId": "truth-plane-transfer-1",
                "asset": "USDT",
                "income": "125.0",
                "time": int(time.time() * 1000),
            }
        ]
        monitor = TruthMonitor(oms, provider, config, start_thread=False)
        try:
            oms.state = LifecycleState.LIVE

            self.assertTrue(monitor.poll_once())
            self.assertAlmostEqual(oms.account.external_cash_flow_total, 125.0)
            self.assertTrue(oms.account.cash_flow_snapshot_synced)
            self.assertEqual(len(provider.income_queries), 1)

            self.assertTrue(monitor.poll_once())
            self.assertEqual(len(provider.income_queries), 1)
        finally:
            oms.stop()

    def test_account_margin_health_rejects_non_finite_snapshot(self):
        oms = OMS(DummyEngine(), DummyGateway(), self.make_config())
        try:
            self.assertFalse(
                oms.account.sync_margin_health(float("nan"), 1000.0)
            )
            self.assertFalse(oms.account.margin_snapshot_synced)
        finally:
            oms.stop()

    def test_truth_monitor_requires_consecutive_balance_drift_before_reconcile(self):
        config = self.make_config()
        config["oms"]["truth_monitor"]["balance_drift_trigger_count"] = 2
        oms = OMS(DummyEngine(), DummyGateway(), config)
        provider = DummyTruthProvider()
        provider.account["totalWalletBalance"] = "1010"
        monitor = TruthMonitor(oms, provider, config, start_thread=False)
        reconcile_calls = []
        try:
            oms.state = LifecycleState.LIVE
            oms.account.force_sync(
                1000.0,
                0.0,
                available=1000.0,
                asset="USDT",
                balances={"USDT": {"wallet_balance": 1000.0, "available_balance": 1000.0}},
            )
            oms.trigger_reconcile = lambda reason, suspicious_oid=None: reconcile_calls.append((reason, suspicious_oid))

            monitor.poll_once()
            self.assertEqual(oms.get_venue_freeze_reason("BINANCE"), "")
            self.assertEqual(reconcile_calls, [])

            monitor.poll_once()
            self.assertTrue(oms.get_venue_freeze_reason("BINANCE").startswith("truth_plane:balance_drift"))
            self.assertEqual(reconcile_calls, [("Truth plane account balance drift", None)])
        finally:
            oms.stop()

    def test_truth_monitor_ignores_flat_balance_drift_on_testnet(self):
        config = self.make_config()
        config["system"]["market_data"]["environment"] = "testnet"
        oms = OMS(DummyEngine(), DummyGateway(), config)
        provider = DummyTruthProvider()
        provider.account["totalWalletBalance"] = "1007"
        monitor = TruthMonitor(oms, provider, config, start_thread=False)
        try:
            oms.state = LifecycleState.LIVE
            reconcile_calls = []
            oms.trigger_reconcile = lambda reason, suspicious_oid=None: reconcile_calls.append((reason, suspicious_oid))

            monitor.poll_once()

            self.assertEqual(oms.get_venue_freeze_reason("BINANCE"), "")
            self.assertEqual(reconcile_calls, [])
            self.assertEqual(monitor.consecutive_balance_drifts, 0)
        finally:
            oms.stop()

    def test_truth_monitor_prefers_tracked_asset_balance_over_total_wallet(self):
        config = self.make_config()
        config["symbols"] = ["SOLUSDC"]
        oms = OMS(DummyEngine(), DummyGateway(), config)
        provider = DummyTruthProvider()
        provider.account = {
            "totalWalletBalance": "1200",
            "totalInitialMargin": "0",
            "availableBalance": "1200",
            "assets": [
                {"asset": "USDC", "walletBalance": "1000", "availableBalance": "1000"},
                {"asset": "BNB", "walletBalance": "200", "availableBalance": "200"},
            ],
        }
        monitor = TruthMonitor(oms, provider, config, start_thread=False)
        try:
            oms.state = LifecycleState.LIVE
            oms.account.force_sync(
                1000.0,
                0.0,
                available=1000.0,
                asset="USDC",
                balances={"USDC": {"wallet_balance": 1000.0, "available_balance": 1000.0}},
            )

            monitor.poll_once()

            self.assertEqual(oms.get_venue_freeze_reason("BINANCE"), "")
            self.assertEqual(monitor.consecutive_balance_drifts, 0)
        finally:
            oms.stop()

    def test_truth_monitor_skips_balance_drift_when_local_asset_snapshot_is_unsynced(self):
        config = self.make_config()
        config["symbols"] = ["SOLUSDC"]
        config["account"]["initial_balance_usdt"] = 2000.0
        oms = OMS(DummyEngine(), DummyGateway(), config)
        provider = DummyTruthProvider()
        provider.account = {
            "totalWalletBalance": "4999.342098",
            "totalInitialMargin": "0",
            "availableBalance": "4999.342098",
            "assets": [
                {"asset": "USDC", "walletBalance": "4999.342098", "availableBalance": "4999.342098"},
            ],
        }
        monitor = TruthMonitor(oms, provider, config, start_thread=False)
        try:
            oms.state = LifecycleState.HALTED
            oms.manual_rearm_required = True

            monitor.poll_once()

            self.assertEqual(oms.get_venue_freeze_reason("BINANCE"), "")
            self.assertEqual(monitor.consecutive_balance_drifts, 0)
        finally:
            oms.stop()

    def test_account_margin_checks_use_trading_budget_not_full_wallet_balance(self):
        config = self.make_config()
        config["account"]["trading_budget_total"] = 2000.0
        config["account"]["trading_budget_by_asset"] = {"USDC": 2000.0}
        oms = OMS(DummyEngine(), DummyGateway(), config)
        try:
            oms.account.force_sync(
                4999.342098,
                0.0,
                available=4999.342098,
                balances={"USDC": {"wallet_balance": 4999.342098, "available_balance": 4999.342098}},
            )

            self.assertAlmostEqual(oms.account.budget_balance, 2000.0)
            self.assertAlmostEqual(oms.account.budget_available, 2000.0)
            self.assertTrue(oms.account.check_margin(19999.0))
            self.assertFalse(oms.account.check_margin(25000.0))
        finally:
            oms.stop()


class SystemHealthHandlerTests(unittest.TestCase):
    def test_non_halt_health_event_triggers_kill_switch(self):
        risk_controller = DummyRiskController()
        handle_system_health_event(Event("eSystemHealth", "FATAL_GAP"), risk_controller)
        self.assertEqual(risk_controller.reasons, ["SystemHealth: FATAL_GAP"])

    def test_unclassified_health_event_freezes_venue_without_kill(self):
        risk_controller = DummyRiskController()
        oms = DummyScopedOms()
        handle_system_health_event(
            Event("eSystemHealth", "FATAL_GAP"),
            risk_controller,
            oms,
        )
        self.assertEqual(risk_controller.reasons, [])
        self.assertEqual(
            oms.venue_freezes,
            [("BINANCE", "system_health:UNCLASSIFIED:FATAL_GAP", True)],
        )

    def test_paper_dms_expiry_does_not_trigger_kill_switch(self):
        risk_controller = DummyRiskController()
        handle_system_health_event(
            Event("eSystemHealth", "PAPER_DMS_TRIGGERED:BZUSDT"),
            risk_controller,
        )
        self.assertEqual(risk_controller.reasons, [])

    def test_halt_echo_does_not_retrigger_kill_switch(self):
        risk_controller = DummyRiskController()
        handle_system_health_event(Event("eSystemHealth", "HALT:already_halted"), risk_controller)
        self.assertEqual(risk_controller.reasons, [])

    def test_scoped_symbol_health_event_freezes_symbol_without_kill(self):
        risk_controller = DummyRiskController()
        oms = DummyScopedOms()
        handle_system_health_event(
            Event("eSystemHealth", "FREEZE_SYMBOL:BTCUSDT:FATAL_GAP"),
            risk_controller,
            oms,
        )
        self.assertEqual(risk_controller.reasons, [])
        self.assertEqual(oms.symbol_freezes, [("BTCUSDT", "system_health:FATAL_GAP", True)])

    def test_orderbook_clear_event_uses_recovery_token(self):
        risk_controller = DummyRiskController()
        oms = DummyScopedOms()
        handle_system_health_event(
            Event(
                "eSystemHealth",
                "CLEAR_SYMBOL:BTCUSDT:ORDERBOOK_RESYNCED:42",
            ),
            risk_controller,
            oms,
        )
        self.assertEqual(oms.cleared_symbols, [])
        self.assertEqual(
            oms.orderbook_clears,
            [
                (
                    "BTCUSDT",
                    "42",
                    "system_health:ORDERBOOK_RESYNCED:42",
                )
            ],
        )

    def test_scoped_venue_health_event_freezes_venue_without_kill(self):
        risk_controller = DummyRiskController()
        oms = DummyScopedOms()
        handle_system_health_event(
            Event("eSystemHealth", "FREEZE_VENUE:BINANCE:WS_PARSE_ERROR"),
            risk_controller,
            oms,
        )
        self.assertEqual(risk_controller.reasons, [])
        self.assertEqual(oms.venue_freezes, [("BINANCE", "system_health:WS_PARSE_ERROR", True)])

    def test_transport_recovery_requests_truth_verification_without_clearing(self):
        risk_controller = DummyRiskController()
        oms = DummyScopedOms()
        handle_system_health_event(
            Event("eSystemHealth", "VERIFY_VENUE:BINANCE:WS_RECOVERED"),
            risk_controller,
            oms,
        )
        self.assertEqual(risk_controller.reasons, [])
        self.assertEqual(oms.cleared_venues, [])
        self.assertEqual(
            oms.venue_verifications,
            [("BINANCE", "system_health:WS_RECOVERED")],
        )

    def test_generic_stale_market_data_freezes_venue_without_kill(self):
        risk_controller = DummyRiskController()
        oms = DummyScopedOms()
        handle_system_health_event(
            Event("eSystemHealth", "MARKET_DATA_STALE:last=10.0 now=80.0"),
            risk_controller,
            oms,
        )
        self.assertEqual(risk_controller.reasons, [])
        self.assertEqual(
            oms.venue_freezes,
            [("BINANCE", "system_health:MARKET_DATA_STALE:last=10.0 now=80.0", True)],
        )

    def test_keep_alive_failure_freezes_venue_without_kill(self):
        risk_controller = DummyRiskController()
        oms = DummyScopedOms()
        handle_system_health_event(
            Event(
                "eSystemHealth",
                "USER_STREAM_KEEPALIVE_FAILED: status=503",
            ),
            risk_controller,
            oms,
        )
        self.assertEqual(risk_controller.reasons, [])
        self.assertEqual(
            oms.venue_freezes,
            [
                (
                    "BINANCE",
                    "system_health:USER_STREAM_KEEPALIVE_FAILED: status=503",
                    True,
                )
            ],
        )


if __name__ == "__main__":
    unittest.main()
