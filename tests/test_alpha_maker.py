"""Tests for event-driven single-symbol microstructure alpha pure-maker quoting."""

from __future__ import annotations

import copy
import json
import subprocess
import sys
import time
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from alpha.microstructure_alpha import (
    MicrostructureAlphaConfig,
    MicrostructureAlphaEngine,
)
from event.type import AggTradeData, OrderBook
from infrastructure.config_schema import validate_fragment_document
from simulator import ProductionReplayEngine, RecordedSymbolData, ReplayConfig
from strategy.alpha_maker import (
    AlphaMakerInput,
    AlphaMakerMixin,
    AlphaMakerPolicy,
    decide_pure_maker_quotes,
)
from tests.test_production_replay_simulator import (
    BASE_TS,
    _base_config,
    _contract,
)

ROOT = Path(__file__).resolve().parents[1]


def _book(
    symbol: str,
    bid: float,
    bid_v: float,
    ask: float,
    ask_v: float,
    t: float,
    *,
    extra_bids: tuple[tuple[float, float], ...] = (),
    extra_asks: tuple[tuple[float, float], ...] = (),
) -> OrderBook:
    top_bids = ((bid, bid_v), *extra_bids)
    top_asks = ((ask, ask_v), *extra_asks)
    return OrderBook(
        symbol=symbol,
        exchange="BINANCE",
        datetime=datetime.fromtimestamp(t, tz=timezone.utc),
        bids=dict(top_bids),
        asks=dict(top_asks),
        top_bids=top_bids,
        top_asks=top_asks,
        best_bid_price=bid,
        best_bid_volume=bid_v,
        best_ask_price=ask,
        best_ask_volume=ask_v,
        depth_levels=max(len(top_bids), len(top_asks)),
        exchange_timestamp=t,
        received_timestamp=t,
        received_monotonic=t,
    )


def _trade(symbol: str, price: float, qty: float, maker_is_buyer: bool, t: float, tid: int = 1) -> AggTradeData:
    return AggTradeData(
        symbol=symbol,
        trade_id=tid,
        price=price,
        quantity=qty,
        maker_is_buyer=maker_is_buyer,
        datetime=datetime.fromtimestamp(t, tz=timezone.utc),
        exchange_timestamp=t,
        received_timestamp=t,
        received_monotonic=t,
    )


def _directional_recording(symbol: str = "TESTUSDT") -> RecordedSymbolData:
    """Create alternating bullish and bearish microstructure regimes with passive sweeps."""
    depth_rows = []
    ticker_rows = []
    trade_rows = []
    trade_id = 1
    mid = 100.0
    for i in range(60):
        t = BASE_TS + i * 0.5
        bullish = (i // 10) % 2 == 0
        # Strong persistent book imbalance & depth tilt alternating every 10 ticks.
        if bullish:
            bid_v, ask_v = 12.0, 1.5
            mid = round(mid + 0.01, 2)
        else:
            bid_v, ask_v = 1.5, 12.0
            mid = round(mid - 0.01, 2)
        bid = round(mid - 0.03, 2)
        ask = round(mid + 0.03, 2)
        depth_rows.append(
            {
                "exchange_ts": t,
                "received_ts": t + 0.004,
                "bid1_p": bid,
                "bid1_v": bid_v,
                "ask1_p": ask,
                "ask1_v": ask_v,
                "bid2_p": round(bid - 0.01, 2),
                "bid2_v": bid_v * 1.5,
                "ask2_p": round(ask + 0.01, 2),
                "ask2_v": ask_v * 1.5,
                "bid3_p": 0.0,
                "bid3_v": 0.0,
                "ask3_p": 0.0,
                "ask3_v": 0.0,
                "bid4_p": 0.0,
                "bid4_v": 0.0,
                "ask4_p": 0.0,
                "ask4_v": 0.0,
                "bid5_p": 0.0,
                "bid5_v": 0.0,
                "ask5_p": 0.0,
                "ask5_v": 0.0,
            }
        )
        ticker_rows.append(
            {
                "exchange_ts": t,
                "received_ts": t + 0.003,
                "update_id": i + 1,
                "bid_p": bid,
                "bid_v": bid_v,
                "ask_p": ask,
                "ask_v": ask_v,
            }
        )
        if i >= 6:
            # Aggressive flow aligned with book pressure + sweeps through touch quotes.
            maker_is_buyer = not bullish
            px = round(bid - 0.02, 2) if maker_is_buyer else round(ask + 0.02, 2)
            trade_rows.append(
                {
                    "exchange_ts": t + 0.05,
                    "received_ts": t + 0.08,
                    "trade_id": trade_id,
                    "price": px,
                    "qty": 20.0,
                    "maker_is_buyer": maker_is_buyer,
                }
            )
            trade_id += 1
            # Opposite-side touch hit shortly after to test resting fills.
            opp_mib = bullish
            opp_px = round(bid - 0.02, 2) if opp_mib else round(ask + 0.02, 2)
            trade_rows.append(
                {
                    "exchange_ts": t + 0.12,
                    "received_ts": t + 0.15,
                    "trade_id": trade_id,
                    "price": opp_px,
                    "qty": 20.0,
                    "maker_is_buyer": opp_mib,
                }
            )
            trade_id += 1
    return RecordedSymbolData(
        symbol=symbol,
        depth=pd.DataFrame(depth_rows),
        trades=pd.DataFrame(trade_rows),
        ticker=pd.DataFrame(ticker_rows),
    )


def test_microstructure_alpha_engine_signals_and_zero_wall_clock():
    import alpha.microstructure_alpha as mod

    assert not hasattr(mod, "time")
    engine = MicrostructureAlphaEngine(
        MicrostructureAlphaConfig(
            ofi_fast_half_life_s=0.5,
            tfi_fast_half_life_s=0.5,
            max_alpha_bps=12.0,
        )
    )
    # Initial balanced book -> neutral alpha.
    s0 = engine.on_orderbook(_book("BTCUSDT", 100.0, 5.0, 100.1, 5.0, 10.0), 10.0)
    assert s0 is not None
    assert abs(s0.effective_alpha_bps) < 0.05

    # Bullish book pressure + ask depletion + aggressive buy sweep.
    s1 = engine.on_orderbook(_book("BTCUSDT", 100.0, 20.0, 100.1, 1.0, 10.1), 10.1)
    assert s1 is not None
    assert s1.components["ofi_fast"] > 0.0
    assert s1.components["depletion_imbalance"] > 0.0
    assert s1.components["microprice_bps"] > 0.0
    assert s1.effective_alpha_bps > 1.5
    assert s1.fair_price > s1.mid

    s2 = engine.on_trade(_trade("BTCUSDT", 100.1, 15.0, False, 10.15, tid=1), 10.15)
    assert s2 is not None
    assert s2.components["tfi_fast"] > 0.0
    assert s2.effective_alpha_bps > s1.effective_alpha_bps
    assert s2.confidence == pytest.approx(1.0)

    # Strong reversal with aggressive sell sweep flips alpha negative.
    engine.on_orderbook(_book("BTCUSDT", 99.9, 1.0, 100.0, 25.0, 10.2), 10.2)
    s3 = engine.on_trade(_trade("BTCUSDT", 99.9, 40.0, True, 10.25, tid=2), 10.25)
    assert s3 is not None
    assert s3.effective_alpha_bps < -1.5

    # Stale flows decay cleanly toward microprice-only over time.
    s4 = engine.current_signal("BTCUSDT", 20.0)
    assert s4 is not None
    assert abs(s4.components["ofi_fast"]) < 0.01
    assert abs(s4.components["tfi_fast"]) < 0.01


def test_online_rls_prequential_gates_real_signal_and_rejects_noise():
    rng = np.random.default_rng(7)
    cfg = MicrostructureAlphaConfig(
        use_prior=False,
        use_online_rls=True,
        prediction_horizon_s=0.4,
        rls_sample_interval_s=0.2,
        min_oos_samples=40,
        min_oos_r2=0.05,
    )
    eng_real = MicrostructureAlphaEngine(cfg)
    eng_noise = MicrostructureAlphaEngine(cfg)

    t = 100.0
    mid_real = 100.0
    mid_noise = 100.0
    pending_drift = 0.0
    last_real = None
    last_noise = None
    for i in range(180):
        t += 0.2
        imb = 1.0 if (i % 4) < 2 else -1.0
        mid_real = mid_real * (1.0 + pending_drift)
        pending_drift = 0.0005 * imb
        mid_noise = mid_noise * (1.0 + float(rng.normal(0.0, 0.0004)))
        if imb > 0:
            bv, av = 15.0, 2.0
        else:
            bv, av = 2.0, 15.0
        last_real = eng_real.on_orderbook(
            _book("R", mid_real - 0.01, bv, mid_real + 0.01, av, t), t
        )
        last_noise = eng_noise.on_orderbook(
            _book("N", mid_noise - 0.01, bv, mid_noise + 0.01, av, t), t
        )

    assert last_real is not None and last_noise is not None
    assert last_real.oos_samples >= 40
    assert last_real.oos_r2 > 0.05
    assert last_real.oos_ready is True
    assert last_noise.oos_samples >= 40
    assert last_noise.oos_ready is False
    assert last_noise.effective_alpha_bps == pytest.approx(0.0)


def test_pure_maker_decision_one_sided_neutral_flat_and_alpha_inventory():
    policy = AlphaMakerPolicy(
        enabled=True,
        flat_when_neutral=True,
        entry_alpha_bps=1.5,
        improve_alpha_bps=3.0,
        min_maker_edge_bps=0.2,
        improve_touch_ticks=1,
        unwind_step_back_ticks=1,
        target_inventory_lots_per_bps=0.4,
        max_target_inventory_ratio=0.75,
        inventory_unwind_deadband_lots=0.1,
    )
    # 1. Neutral alpha & flat inventory -> stay flat (zero dumb quotes).
    d_flat = decide_pure_maker_quotes(
        AlphaMakerInput(
            policy=policy,
            best_bid=100.00,
            best_ask=100.04,
            tick_size=0.01,
            fair_price=100.02,
            effective_alpha_bps=0.2,
            current_pos_lots=0.0,
            max_pos_lots=3.0,
        )
    )
    assert d_flat.regime == "FLAT_NO_ALPHA"
    assert d_flat.bid_active is False and d_flat.ask_active is False

    # 2. Strong bullish alpha on 4-tick spread -> BUY ONLY, improved +1 tick, post-only, SELL pulled.
    d_bull = decide_pure_maker_quotes(
        AlphaMakerInput(
            policy=policy,
            best_bid=100.00,
            best_ask=100.04,
            tick_size=0.01,
            fair_price=100.06,
            effective_alpha_bps=4.0,
            current_pos_lots=0.0,
            max_pos_lots=3.0,
        )
    )
    assert d_bull.regime == "ALPHA_LONG_ONLY"
    assert d_bull.bid_active is True and d_bull.ask_active is False
    assert d_bull.target_bid == pytest.approx(100.01)
    assert d_bull.target_bid < 100.04
    assert d_bull.target_inventory_lots == pytest.approx(1.6)

    # 3. Bearish alpha -> SELL ONLY, improved -1 tick, BUY pulled.
    d_bear = decide_pure_maker_quotes(
        AlphaMakerInput(
            policy=policy,
            best_bid=100.00,
            best_ask=100.04,
            tick_size=0.01,
            fair_price=99.98,
            effective_alpha_bps=-4.0,
            current_pos_lots=0.0,
            max_pos_lots=3.0,
        )
    )
    assert d_bear.regime == "ALPHA_SHORT_ONLY"
    assert d_bear.ask_active is True and d_bear.bid_active is False
    assert d_bear.target_ask == pytest.approx(100.03)
    assert d_bear.target_ask > 100.00

    # 4. Neutral alpha while holding excess long -> passive unwind ASK ONLY.
    d_unwind = decide_pure_maker_quotes(
        AlphaMakerInput(
            policy=policy,
            best_bid=100.00,
            best_ask=100.04,
            tick_size=0.01,
            fair_price=100.02,
            effective_alpha_bps=0.0,
            current_pos_lots=1.5,
            max_pos_lots=3.0,
        )
    )
    assert d_unwind.regime == "UNWIND_LONG"
    assert d_unwind.bid_active is False and d_unwind.ask_active is True
    assert d_unwind.target_ask == pytest.approx(100.03)

    # 5. Bullish alpha while heavily over-long -> defensive passive ask added behind touch.
    d_heavy = decide_pure_maker_quotes(
        AlphaMakerInput(
            policy=policy,
            best_bid=100.00,
            best_ask=100.04,
            tick_size=0.01,
            fair_price=100.05,
            effective_alpha_bps=3.0,
            current_pos_lots=2.5,
            max_pos_lots=3.0,
        )
    )
    assert d_heavy.regime == "ALPHA_LONG_UNWIND"
    assert d_heavy.ask_active is True
    assert d_heavy.target_ask == pytest.approx(100.05)

    # 6. Skewed two-sided neutral mode.
    two_sided = AlphaMakerPolicy(enabled=True, flat_when_neutral=False, entry_alpha_bps=2.0)
    d_skew = decide_pure_maker_quotes(
        AlphaMakerInput(
            policy=two_sided,
            best_bid=100.00,
            best_ask=100.04,
            tick_size=0.01,
            fair_price=100.02,
            effective_alpha_bps=0.0,
            current_pos_lots=0.0,
            max_pos_lots=3.0,
        )
    )
    assert d_skew.regime == "SKEWED_TWO_SIDED"
    assert d_skew.bid_active is True and d_skew.ask_active is True


def test_instant_toxic_side_cancel_on_trade_sweep_and_book_flip():
    class DummyStrat(AlphaMakerMixin):
        def __init__(self):
            self.quote_state = {"BTCUSDT": {"bid_oid": "b1", "ask_oid": "a1"}}
            self.orders_cancelling = set()
            self.cancelled = []
            self.init_alpha_maker(
                {"alpha_maker": {"enabled": True, "cancel_adverse_alpha_bps": 1.0}},
                live_mode=False,
            )

        def cancel_order(self, oid):
            self.cancelled.append(oid)
            self.orders_cancelling.add(oid)

    strat = DummyStrat()
    strat.observe_alpha_book("BTCUSDT", _book("BTCUSDT", 100.0, 5.0, 100.1, 5.0, 1.0), 1.0)
    assert strat.cancelled == []

    # Aggressive sell sweep flips alpha negative -> cancels resting bid immediately.
    strat.observe_alpha_trade(_trade("BTCUSDT", 100.0, 25.0, True, 1.05, tid=1), 1.05)
    assert strat.cancelled == ["b1"]

    # Strong bullish book flip cancels resting ask immediately.
    strat.observe_alpha_book("BTCUSDT", _book("BTCUSDT", 100.1, 30.0, 100.2, 0.5, 1.1), 1.1)
    assert "a1" in strat.cancelled


def test_alpha_maker_live_mode_guard_and_config_schema_validation():
    with pytest.raises(ValueError, match="Paper-only"):
        AlphaMakerPolicy.from_config({"alpha_maker": {"enabled": True}}, live_mode=True)

    glft_doc = json.loads((ROOT / "config" / "strategy" / "glft.json").read_text(encoding="utf-8"))
    # Existing unmodified fragment remains valid.
    validate_fragment_document(
        glft_doc,
        expected_fragment="strategy.glft",
        expected_version=1,
        source="config/strategy/glft.json",
    )

    # Fragment with alpha_maker block validates cleanly.
    with_am = copy.deepcopy(glft_doc)
    with_am["strategy"]["glft"]["alpha"]["alpha_maker"] = {
        "enabled": True,
        "flat_when_neutral": True,
        "entry_alpha_bps": 1.5,
        "improve_alpha_bps": 3.0,
        "cancel_adverse_alpha_bps": 1.0,
        "signal": {"ofi_fast_half_life_s": 0.25, "levels": 5, "use_online_rls": True},
    }
    validate_fragment_document(
        with_am,
        expected_fragment="strategy.glft",
        expected_version=1,
        source="config/strategy/glft.json",
    )

    # Unknown key inside alpha_maker is rejected by strict schema.
    bad = copy.deepcopy(with_am)
    bad["strategy"]["glft"]["alpha"]["alpha_maker"]["bogus_key"] = 1
    with pytest.raises(ValueError):
        validate_fragment_document(
            bad,
            expected_fragment="strategy.glft",
            expected_version=1,
            source="config/strategy/glft.json",
        )


def test_alpha_maker_production_replay_zero_clock_determinism_and_pure_maker():
    data = _directional_recording("TESTUSDT")
    config = _base_config()
    config["strategy"]["glft"].setdefault("alpha", {})["alpha_maker"] = {
        "enabled": True,
        "flat_when_neutral": True,
        "entry_alpha_bps": 1.0,
        "improve_alpha_bps": 2.0,
        "cancel_adverse_alpha_bps": 1.0,
        "min_maker_edge_bps": 0.0,
        "min_requote_interval_ms": 50.0,
        "signal": {"use_prior": True, "use_online_rls": True},
    }
    engine = ProductionReplayEngine(
        config,
        ReplayConfig(
            symbols=("TESTUSDT",),
            react_on="depth",
            order_latency_ms=3.0,
            cancel_latency_ms=3.0,
            return_latency_ms=2.0,
            enable_risk_manager=True,
            markout_horizons_ms=(100, 500, 1000),
        ),
        contracts={"TESTUSDT": _contract()},
    )

    def forbid(*_args, **_kwargs):
        raise AssertionError("alpha_maker called system clock during replay")

    import strategy.alpha_maker as am_mod

    assert not hasattr(am_mod, "time")
    real_perf_counter = time.perf_counter
    with ExitStack() as stack:
        stack.enter_context(
            patch(
                "oms.background_tasks.time",
                SimpleNamespace(
                    time=forbid,
                    monotonic=forbid,
                    perf_counter=real_perf_counter,
                    perf_counter_ns=forbid,
                    sleep=forbid,
                ),
            )
        )
        for mod in (
            "alpha.factors.time",
            "oms.order.time",
            "oms.order_manager.time",
            "oms.outbound_budget.time",
            "oms.outbound_gate.time",
            "oms.cancellation_manager.time",
            "gateway.binance.paper_matching.time",
            "gateway.binance.paper_ledger.time",
            "risk.manager.time",
            "risk.market_risk.time",
            "risk.account_risk.time",
            "risk.funding_controller.time",
        ):
            for fn in ("time", "monotonic", "perf_counter", "perf_counter_ns", "sleep"):
                stack.enter_context(patch(f"{mod}.{fn}", side_effect=forbid))
        first = engine.run({"TESTUSDT": data})

    second = engine.run({"TESTUSDT": data})
    assert first.digest == second.digest
    assert first.summary["total"]["order_count"] > 0
    assert first.summary["total"]["fill_count"] > 0
    assert all(o["post_only"] for o in first.orders)
    assert all(o["order_type"] == "LIMIT" for o in first.orders)
    assert first.summary["total"]["maker_fills"] == first.summary["total"]["fill_count"]
    sc = first.to_scorecard(label="alpha_maker")
    assert sc.total["fill_rate"]["maker_fill_ratio"] == pytest.approx(1.0)
    # Confirm one-sided directional regimes are emitted (not solely two-sided).
    assert any(o["side"] == "BUY" for o in first.orders)
    assert any(o["side"] == "SELL" for o in first.orders)


def test_cli_replay_production_engine_alpha_maker_flag(tmp_path):
    rec_dir = tmp_path / "rec"
    rec_dir.mkdir()
    data = _directional_recording("KORUUSDT")
    # Extend timestamps so warmup (50 volatility samples) finishes cleanly.
    depth_rows = []
    ticker_rows = []
    trade_rows = []
    trade_id = 1
    mid = 100.0
    for i in range(150):
        t = BASE_TS + i * 1.0
        bullish = (i // 10) % 2 == 0
        mid = round(mid + (0.05 if bullish else -0.05), 2)
        bid = round(mid - 0.05, 2)
        ask = round(mid + 0.05, 2)
        bv, av = (12.0, 1.5) if bullish else (1.5, 12.0)
        depth_rows.append(
            {
                "exchange_ts": t,
                "received_ts": t + 0.004,
                "bid1_p": bid,
                "bid1_v": bv,
                "ask1_p": ask,
                "ask1_v": av,
                "bid2_p": round(bid - 0.05, 2),
                "bid2_v": bv * 1.5,
                "ask2_p": round(ask + 0.05, 2),
                "ask2_v": av * 1.5,
                "bid3_p": 0.0,
                "bid3_v": 0.0,
                "ask3_p": 0.0,
                "ask3_v": 0.0,
                "bid4_p": 0.0,
                "bid4_v": 0.0,
                "ask4_p": 0.0,
                "ask4_v": 0.0,
                "bid5_p": 0.0,
                "bid5_v": 0.0,
                "ask5_p": 0.0,
                "ask5_v": 0.0,
            }
        )
        ticker_rows.append(
            {
                "exchange_ts": t,
                "received_ts": t + 0.003,
                "update_id": i + 1,
                "bid_p": bid,
                "bid_v": bv,
                "ask_p": ask,
                "ask_v": av,
            }
        )
        if i >= 80:
            mib = not bullish
            px = round(bid - 0.05, 2) if mib else round(ask + 0.05, 2)
            trade_rows.append(
                {
                    "exchange_ts": t + 0.1,
                    "received_ts": t + 0.15,
                    "trade_id": trade_id,
                    "price": px,
                    "qty": 20.0,
                    "maker_is_buyer": mib,
                }
            )
            trade_id += 1
    del data
    pd.DataFrame(depth_rows).to_hdf(
        rec_dir / "KORUUSDT_depth_20261014_v2.h5", key="depth", mode="w", format="table"
    )
    pd.DataFrame(ticker_rows).to_hdf(
        rec_dir / "KORUUSDT_ticker_20261014_v2.h5", key="ticker", mode="w", format="table"
    )
    pd.DataFrame(trade_rows).to_hdf(
        rec_dir / "KORUUSDT_trade_20261014_v2.h5", key="trade", mode="w", format="table"
    )

    sc_out = tmp_path / "alpha_sc.json"
    proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "replay_production_engine.py"),
            "--dir",
            str(rec_dir),
            "--symbols",
            "KORUUSDT",
            "--alpha-maker",
            "--alpha-entry-bps",
            "1.0",
            "--alpha-cancel-bps",
            "1.0",
            "--verify-determinism",
            "--scorecard",
            "--scorecard-out",
            str(sc_out),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "Trading Desk Scorecard" in proc.stdout
    doc = json.loads(sc_out.read_text(encoding="utf-8"))
    assert doc["total"]["fill_rate"]["maker_fill_ratio"] == pytest.approx(1.0)
    assert doc["total"]["fill_rate"]["submitted_orders"] > 0
