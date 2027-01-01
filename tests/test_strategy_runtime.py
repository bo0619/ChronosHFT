import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from strategy.contracts import StrategyRuntimeContract
from strategy.runtime import StrategyRuntime


class DummyStrategy:
    def __init__(self):
        self.name = "DummyStrategy"
        self.orderbooks = []
        self.market_trades = []
        self.orders = []
        self.accounts = []
        self.health = []

    def on_orderbook(self, orderbook):
        self.orderbooks.append(orderbook.sequence)

    def on_market_trade(self, trade):
        self.market_trades.append(trade.trade_id)

    def on_order(self, snapshot):
        self.orders.append(snapshot.order_id)

    def on_account_update(self, account):
        self.accounts.append(account.balance)

    def on_system_health(self, message):
        self.health.append(message)


class StrategyRuntimeTests(unittest.TestCase):
    def _wait_for(self, predicate, *, timeout_sec=1.0):
        deadline = time.perf_counter() + timeout_sec
        while time.perf_counter() < deadline:
            if predicate():
                return
            time.sleep(0.01)
        self.fail("strategy runtime did not complete work before timeout")

    def test_complete_strategy_satisfies_explicit_runtime_contract(self):
        class CompleteStrategy(DummyStrategy):
            def on_trade(self, _trade):
                return None

            def on_position(self, _position):
                return None

        self.assertIsInstance(CompleteStrategy(), StrategyRuntimeContract)

    def test_orderbook_updates_coalesce_by_symbol(self):
        strategy = DummyStrategy()
        runtime = StrategyRuntime(strategy, start_thread=False)

        runtime.on_orderbook(SimpleNamespace(symbol="BTCUSDT", sequence=1))
        runtime.on_orderbook(SimpleNamespace(symbol="BTCUSDT", sequence=2))

        try:
            runtime.start()
            self._wait_for(lambda: strategy.orderbooks == [2])
            metrics = runtime.get_metrics_snapshot()
            self.assertEqual(metrics["coalesced_market_events"], 1)
        finally:
            runtime.stop()

    def test_control_events_are_not_coalesced(self):
        strategy = DummyStrategy()
        runtime = StrategyRuntime(strategy, start_thread=False)

        runtime.on_order(SimpleNamespace(order_id="oid-1"))
        runtime.on_account_update(SimpleNamespace(balance=1000.0))
        runtime.on_system_health("FROZEN:test")
        try:
            runtime.start()
            self._wait_for(
                lambda: (
                    strategy.orders == ["oid-1"]
                    and strategy.accounts == [1000.0]
                    and strategy.health == ["FROZEN:test"]
                )
            )
        finally:
            runtime.stop()

    def test_control_queue_overflow_is_bounded_and_fails_closed(self):
        strategy = DummyStrategy()
        failures = []
        runtime = StrategyRuntime(
            strategy,
            {"control_queue_capacity": 2},
            start_thread=False,
            failure_callback=failures.append,
        )

        self.assertTrue(runtime._submit_control("order", SimpleNamespace(order_id="oid-1")))
        self.assertTrue(runtime._submit_control("order", SimpleNamespace(order_id="oid-2")))
        self.assertFalse(runtime._submit_control("order", SimpleNamespace(order_id="oid-3")))
        self.assertFalse(runtime._submit_control("order", SimpleNamespace(order_id="oid-4")))

        metrics = runtime.get_metrics_snapshot()
        self.assertEqual(metrics["control_depth"], 2)
        self.assertEqual(metrics["max_control_depth"], 2)
        self.assertEqual(metrics["control_queue_capacity"], 2)
        self.assertEqual(metrics["control_queue_overflow_count"], 2)
        self.assertTrue(metrics["control_queue_overflow_latched"])
        self.assertEqual(metrics["handler_error_count"], 0)
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0]["phase"], "enqueue")
        self.assertEqual(failures[0]["kind"], "order")

        try:
            runtime.start()
            self._wait_for(lambda: strategy.orders == ["oid-1", "oid-2"])
        finally:
            runtime.stop()

    def test_control_queue_capacity_must_be_positive(self):
        with self.assertRaisesRegex(ValueError, "control_queue_capacity"):
            StrategyRuntime(
                DummyStrategy(),
                {"control_queue_capacity": 0},
                start_thread=False,
            )

    def test_start_rebases_prestart_state_without_reporting_false_backlog(self):
        strategy = DummyStrategy()
        runtime = StrategyRuntime(strategy, start_thread=False)
        runtime.on_order(SimpleNamespace(order_id="oid-1"))
        runtime.on_orderbook(SimpleNamespace(symbol="BTCUSDT", sequence=1))
        worker = MagicMock()
        worker.is_alive.return_value = False

        with patch("strategy.runtime.time.perf_counter", return_value=50.0), patch(
            "strategy.runtime.Thread",
            return_value=worker,
        ):
            runtime.start()

        self.assertEqual(runtime._control_queue[0][1], 50.0)
        self.assertEqual(
            runtime._pending_market[("orderbook", "BTCUSDT")][0],
            50.0,
        )
        self.assertEqual(runtime.get_metrics_snapshot()["max_wait_ms"], 0.0)
        worker.start.assert_called_once_with()

    def test_async_runtime_does_not_execute_inline(self):
        strategy = DummyStrategy()
        runtime = StrategyRuntime(strategy, start_thread=True)
        try:
            runtime.on_orderbook(SimpleNamespace(symbol="ETHUSDT", sequence=7))
            self.assertEqual(strategy.orderbooks, [])
            deadline = time.time() + 0.5
            while time.time() < deadline and not strategy.orderbooks:
                time.sleep(0.01)
            self.assertEqual(strategy.orderbooks, [7])
        finally:
            runtime.stop()

    def test_handler_exception_invokes_fail_closed_callback(self):
        class FailedStrategy(DummyStrategy):
            def on_order(self, _snapshot):
                raise ValueError("forced strategy failure")

        failures = []
        runtime = StrategyRuntime(
            FailedStrategy(),
            start_thread=False,
            failure_callback=failures.append,
        )
        runtime.on_order(SimpleNamespace(order_id="oid-failed"))

        try:
            runtime.start()
            self._wait_for(lambda: len(failures) == 1)
            self.assertEqual(failures[0]["phase"], "handler")
            self.assertEqual(failures[0]["kind"], "order")
            self.assertIn("ValueError:forced strategy failure", failures[0]["message"])
            metrics = runtime.get_metrics_snapshot()
            self.assertEqual(metrics["handler_error_count"], 1)
            self.assertEqual(metrics["processed"], 0)
            self.assertEqual(metrics["last_error_kind"], "order")
        finally:
            runtime.stop()

    def test_market_trades_are_preserved_in_fifo_order(self):
        strategy = DummyStrategy()
        runtime = StrategyRuntime(strategy, start_thread=False)

        runtime.on_market_trade(SimpleNamespace(symbol="BTCUSDT", trade_id=1))
        runtime.on_market_trade(SimpleNamespace(symbol="BTCUSDT", trade_id=2))
        runtime.on_market_trade(SimpleNamespace(symbol="BTCUSDT", trade_id=3))

        try:
            runtime.start()
            self._wait_for(lambda: strategy.market_trades == [1, 2, 3])
            metrics = runtime.get_metrics_snapshot()
            self.assertEqual(metrics["coalesced_market_events"], 0)
            self.assertEqual(metrics["dropped_market_trades"], 0)
            self.assertEqual(metrics["max_market_trade_depth"], 3)
        finally:
            runtime.stop()

    def test_interleaved_trades_and_orderbooks_keep_causal_order_and_coalesce_books(self):
        events = []

        class RecordingStrategy(DummyStrategy):
            def on_orderbook(self, orderbook):
                events.append(("book", orderbook.sequence))

            def on_market_trade(self, trade):
                events.append(("trade", trade.trade_id))

        runtime = StrategyRuntime(RecordingStrategy(), start_thread=False)
        with patch(
            "strategy.runtime.time.perf_counter",
            side_effect=[1.0, 2.0, 3.0, 4.0, 10.0, 10.0, 10.0, 10.0, 10.0, 10.0],
        ):
            runtime.on_market_trade(SimpleNamespace(symbol="BTCUSDT", trade_id=1))
            runtime.on_orderbook(SimpleNamespace(symbol="BTCUSDT", sequence=10))
            runtime.on_market_trade(SimpleNamespace(symbol="BTCUSDT", trade_id=2))
            runtime.on_orderbook(SimpleNamespace(symbol="BTCUSDT", sequence=11))

        try:
            runtime.start()
            self._wait_for(lambda: len(events) == 3)
            # trade 1 (t=1), trade 2 (t=3), coalesced book 11 (t=4)
            self.assertEqual(events, [("trade", 1), ("trade", 2), ("book", 11)])
            self.assertEqual(
                runtime.get_metrics_snapshot()["coalesced_market_events"],
                1,
            )
        finally:
            runtime.stop()

    def test_market_trade_queue_overflow_drops_oldest_without_fail_closed(self):
        strategy = DummyStrategy()
        failures = []
        runtime = StrategyRuntime(
            strategy,
            {"market_trade_queue_capacity": 2},
            start_thread=False,
            failure_callback=failures.append,
        )

        runtime.on_market_trade(SimpleNamespace(symbol="BTCUSDT", trade_id=1))
        runtime.on_market_trade(SimpleNamespace(symbol="BTCUSDT", trade_id=2))
        runtime.on_market_trade(SimpleNamespace(symbol="BTCUSDT", trade_id=3))

        metrics = runtime.get_metrics_snapshot()
        self.assertEqual(metrics["market_trade_depth"], 2)
        self.assertEqual(metrics["market_trade_queue_capacity"], 2)
        self.assertEqual(metrics["dropped_market_trades"], 1)
        self.assertFalse(metrics["control_queue_overflow_latched"])
        self.assertEqual(failures, [])

        try:
            runtime.start()
            self._wait_for(lambda: strategy.market_trades == [2, 3])
        finally:
            runtime.stop()

    def test_start_rebases_trade_queue_timestamps(self):
        strategy = DummyStrategy()
        runtime = StrategyRuntime(strategy, start_thread=False)
        runtime.on_market_trade(SimpleNamespace(symbol="BTCUSDT", trade_id=9))
        worker = MagicMock()
        worker.is_alive.return_value = False

        with patch("strategy.runtime.time.perf_counter", return_value=75.0), patch(
            "strategy.runtime.Thread",
            return_value=worker,
        ):
            runtime.start()

        self.assertEqual(runtime._trade_queue[0][0], 75.0)
        self.assertEqual(runtime.get_metrics_snapshot()["max_wait_ms"], 0.0)


if __name__ == "__main__":
    unittest.main()
