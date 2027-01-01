"""Pure-maker single-symbol microstructure alpha market-making mixin.

Replaces symmetric two-sided passive quoting with alpha-driven maker execution:
- Neutral alpha regime: stay flat (``bid=0, ask=0``) when inventory is near
  target, or passively unwind only the excess-inventory side.
- Directional alpha regime: quote strictly one-sided on the alpha-favored
  side (joining or improving the touch within post-only bounds), while pulling
  the opposite losing side to avoid being swept.
- Alpha-conditioned target inventory ``q*(alpha)``: hold directional inventory
  while alpha persists and unwind passively as soon as alpha decays or flips.
- Instant toxic-side cancel: on every book and trade update, cancel any resting
  quote exposed to an adverse alpha flip without waiting for the quote cycle.
- 100% pure maker: every emitted order is post-only (RPI/GTX), never MARKET/IOC.

Contains zero wall-clock calls; all timing uses the strategy's injected clock.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Any

from alpha.microstructure_alpha import (
    MicrostructureAlphaConfig,
    MicrostructureAlphaEngine,
    MicrostructureAlphaSignal,
)
from event.type import (
    EVENT_STRATEGY_UPDATE,
    AggTradeData,
    Event,
    OrderBook,
    Side,
    StrategyData,
)

_EPS = 1e-12


def _finite_float(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be finite")
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be finite") from exc
    if not math.isfinite(parsed):
        raise ValueError(f"{name} must be finite")
    return parsed


def _nonnegative_float(value: Any, name: str) -> float:
    parsed = _finite_float(value, name)
    if parsed < 0.0:
        raise ValueError(f"{name} must be nonnegative")
    return parsed


def _nonnegative_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a nonnegative integer")
    return int(value)


def _round_to_tick(price: float, tick: float, *, up: bool) -> float:
    px_d = Decimal(str(price))
    tick_d = Decimal(str(tick))
    rounding = ROUND_CEILING if up else ROUND_FLOOR
    ticks = (px_d / tick_d).to_integral_value(rounding=rounding)
    return float(ticks * tick_d)


def _spread_ticks(best_bid: float, best_ask: float, tick: float) -> int:
    bid_d = Decimal(str(best_bid))
    ask_d = Decimal(str(best_ask))
    tick_d = Decimal(str(tick))
    return int(((ask_d - bid_d) / tick_d).to_integral_value(rounding=ROUND_FLOOR))


def _clamp_bid_post_only(price: float, best_ask: float, tick: float) -> float:
    max_bid = float(Decimal(str(best_ask)) - Decimal(str(tick)))
    return min(_round_to_tick(price, tick, up=False), _round_to_tick(max_bid, tick, up=False))


def _clamp_ask_post_only(price: float, best_bid: float, tick: float) -> float:
    min_ask = float(Decimal(str(best_bid)) + Decimal(str(tick)))
    return max(_round_to_tick(price, tick, up=True), _round_to_tick(min_ask, tick, up=True))


@dataclass(frozen=True, slots=True)
class AlphaMakerPolicy:
    enabled: bool = False
    flat_when_neutral: bool = True
    entry_alpha_bps: float = 1.5
    improve_alpha_bps: float = 3.0
    cancel_adverse_alpha_bps: float = 1.2
    min_maker_edge_bps: float = 0.2
    improve_touch_ticks: int = 1
    unwind_step_back_ticks: int = 1
    target_inventory_lots_per_bps: float = 0.4
    max_target_inventory_ratio: float = 0.75
    inventory_unwind_deadband_lots: float = 0.1
    min_requote_interval_ms: float = 50.0
    neutral_skew_bps_per_lot: float = 1.0
    signal_config: MicrostructureAlphaConfig = field(
        default_factory=MicrostructureAlphaConfig
    )

    def __post_init__(self) -> None:
        for name in (
            "entry_alpha_bps",
            "improve_alpha_bps",
            "cancel_adverse_alpha_bps",
            "min_maker_edge_bps",
            "target_inventory_lots_per_bps",
            "inventory_unwind_deadband_lots",
            "min_requote_interval_ms",
            "neutral_skew_bps_per_lot",
        ):
            object.__setattr__(self, name, _nonnegative_float(getattr(self, name), name))
        object.__setattr__(
            self,
            "improve_touch_ticks",
            _nonnegative_int(self.improve_touch_ticks, "improve_touch_ticks"),
        )
        object.__setattr__(
            self,
            "unwind_step_back_ticks",
            _nonnegative_int(self.unwind_step_back_ticks, "unwind_step_back_ticks"),
        )
        ratio = _finite_float(self.max_target_inventory_ratio, "max_target_inventory_ratio")
        if not 0.0 <= ratio <= 1.0:
            raise ValueError("max_target_inventory_ratio must be in [0, 1]")
        object.__setattr__(self, "max_target_inventory_ratio", ratio)

    @classmethod
    def from_config(
        cls,
        alpha_config: Mapping[str, Any] | None,
        *,
        live_mode: bool,
    ) -> AlphaMakerPolicy:
        alpha_map = alpha_config if isinstance(alpha_config, Mapping) else {}
        section = alpha_map.get("alpha_maker", {})
        if not isinstance(section, Mapping):
            raise ValueError("strategy.glft.alpha.alpha_maker must be an object")
        enabled = bool(section.get("enabled", False))
        if live_mode and enabled:
            raise ValueError(
                "Live alpha_maker mode is Paper-only until it has its own approved evidence"
            )
        defaults = cls()
        signal_cfg = MicrostructureAlphaConfig.from_mapping(section.get("signal"))
        return cls(
            enabled=enabled,
            flat_when_neutral=bool(
                section.get("flat_when_neutral", defaults.flat_when_neutral)
            ),
            entry_alpha_bps=_nonnegative_float(
                section.get("entry_alpha_bps", defaults.entry_alpha_bps),
                "alpha_maker.entry_alpha_bps",
            ),
            improve_alpha_bps=_nonnegative_float(
                section.get("improve_alpha_bps", defaults.improve_alpha_bps),
                "alpha_maker.improve_alpha_bps",
            ),
            cancel_adverse_alpha_bps=_nonnegative_float(
                section.get("cancel_adverse_alpha_bps", defaults.cancel_adverse_alpha_bps),
                "alpha_maker.cancel_adverse_alpha_bps",
            ),
            min_maker_edge_bps=_nonnegative_float(
                section.get("min_maker_edge_bps", defaults.min_maker_edge_bps),
                "alpha_maker.min_maker_edge_bps",
            ),
            improve_touch_ticks=_nonnegative_int(
                section.get("improve_touch_ticks", defaults.improve_touch_ticks),
                "alpha_maker.improve_touch_ticks",
            ),
            unwind_step_back_ticks=_nonnegative_int(
                section.get("unwind_step_back_ticks", defaults.unwind_step_back_ticks),
                "alpha_maker.unwind_step_back_ticks",
            ),
            target_inventory_lots_per_bps=_nonnegative_float(
                section.get(
                    "target_inventory_lots_per_bps",
                    defaults.target_inventory_lots_per_bps,
                ),
                "alpha_maker.target_inventory_lots_per_bps",
            ),
            max_target_inventory_ratio=_finite_float(
                section.get(
                    "max_target_inventory_ratio",
                    defaults.max_target_inventory_ratio,
                ),
                "alpha_maker.max_target_inventory_ratio",
            ),
            inventory_unwind_deadband_lots=_nonnegative_float(
                section.get(
                    "inventory_unwind_deadband_lots",
                    defaults.inventory_unwind_deadband_lots,
                ),
                "alpha_maker.inventory_unwind_deadband_lots",
            ),
            min_requote_interval_ms=_nonnegative_float(
                section.get(
                    "min_requote_interval_ms",
                    defaults.min_requote_interval_ms,
                ),
                "alpha_maker.min_requote_interval_ms",
            ),
            neutral_skew_bps_per_lot=_nonnegative_float(
                section.get(
                    "neutral_skew_bps_per_lot",
                    defaults.neutral_skew_bps_per_lot,
                ),
                "alpha_maker.neutral_skew_bps_per_lot",
            ),
            signal_config=signal_cfg,
        )


@dataclass(frozen=True, slots=True)
class AlphaMakerInput:
    policy: AlphaMakerPolicy
    best_bid: float
    best_ask: float
    tick_size: float
    fair_price: float
    effective_alpha_bps: float
    current_pos_lots: float
    max_pos_lots: float
    passive_fee_bps: float = 0.0
    bid_adverse_cost_bps: float = 0.0
    ask_adverse_cost_bps: float = 0.0


@dataclass(frozen=True, slots=True)
class AlphaMakerDecision:
    regime: str
    bid_active: bool
    ask_active: bool
    target_bid: float
    target_ask: float
    bid_size_multiplier: float
    ask_size_multiplier: float
    target_inventory_lots: float
    inventory_excess_lots: float
    buy_edge_bps: float
    sell_edge_bps: float
    fair_price: float
    effective_alpha_bps: float


def _buy_edge_bps(fair_price: float, bid_px: float, fee_bps: float, adverse_bps: float) -> float:
    if bid_px <= 0.0:
        return float("-inf")
    return (fair_price - bid_px) / bid_px * 10_000.0 - fee_bps - adverse_bps


def _sell_edge_bps(fair_price: float, ask_px: float, fee_bps: float, adverse_bps: float) -> float:
    if ask_px <= 0.0:
        return float("-inf")
    return (ask_px - fair_price) / ask_px * 10_000.0 - fee_bps - adverse_bps


def _step_bid_for_edge(
    start_bid: float,
    best_ask: float,
    tick: float,
    fair_price: float,
    fee_bps: float,
    adverse_bps: float,
    min_edge_bps: float,
) -> tuple[bool, float, float]:
    bid = _clamp_bid_post_only(start_bid, best_ask, tick)
    tick_d = Decimal(str(tick))
    for step in range(6):
        candidate = float(Decimal(str(bid)) - step * tick_d)
        if candidate <= 0.0:
            return False, 0.0, float("-inf")
        edge = _buy_edge_bps(fair_price, candidate, fee_bps, adverse_bps)
        if edge >= min_edge_bps - _EPS:
            return True, candidate, edge
    return False, bid, _buy_edge_bps(fair_price, bid, fee_bps, adverse_bps)


def _step_ask_for_edge(
    start_ask: float,
    best_bid: float,
    tick: float,
    fair_price: float,
    fee_bps: float,
    adverse_bps: float,
    min_edge_bps: float,
) -> tuple[bool, float, float]:
    ask = _clamp_ask_post_only(start_ask, best_bid, tick)
    tick_d = Decimal(str(tick))
    for step in range(6):
        candidate = float(Decimal(str(ask)) + step * tick_d)
        edge = _sell_edge_bps(fair_price, candidate, fee_bps, adverse_bps)
        if edge >= min_edge_bps - _EPS:
            return True, candidate, edge
    return False, ask, _sell_edge_bps(fair_price, ask, fee_bps, adverse_bps)


def decide_pure_maker_quotes(inputs: AlphaMakerInput) -> AlphaMakerDecision:
    """Compute pure-maker one-sided, unwind, flat, or skewed-neutral quotes."""
    policy = inputs.policy
    best_bid = float(inputs.best_bid)
    best_ask = float(inputs.best_ask)
    tick = float(inputs.tick_size)
    fair = float(inputs.fair_price)
    alpha = float(inputs.effective_alpha_bps)
    pos_lots = float(inputs.current_pos_lots)
    max_lots = max(0.0, float(inputs.max_pos_lots))

    q_cap = policy.max_target_inventory_ratio * max_lots
    target_inv = max(-q_cap, min(q_cap, policy.target_inventory_lots_per_bps * alpha))
    excess = pos_lots - target_inv
    need_unwind_long = excess > policy.inventory_unwind_deadband_lots
    need_unwind_short = excess < -policy.inventory_unwind_deadband_lots

    spread_n = _spread_ticks(best_bid, best_ask, tick)
    tick_d = Decimal(str(tick))
    default_bid = _clamp_bid_post_only(best_bid, best_ask, tick)
    default_ask = _clamp_ask_post_only(best_ask, best_bid, tick)
    bid_active = False
    ask_active = False
    target_bid = default_bid
    target_ask = default_ask
    bid_mult = 0.0
    ask_mult = 0.0
    buy_edge = _buy_edge_bps(fair, default_bid, inputs.passive_fee_bps, inputs.bid_adverse_cost_bps)
    sell_edge = _sell_edge_bps(fair, default_ask, inputs.passive_fee_bps, inputs.ask_adverse_cost_bps)

    entry_bps = policy.entry_alpha_bps
    strength_mult = min(1.0, max(0.35, abs(alpha) / max(entry_bps, 0.5)))

    if alpha >= entry_bps and entry_bps > 0.0:
        can_buy = max_lots <= 0.0 or pos_lots < max_lots - 1e-9
        if can_buy:
            if spread_n >= 2 and policy.improve_touch_ticks >= 1 and alpha >= policy.improve_alpha_bps:
                raw_bid = float(Decimal(str(best_bid)) + policy.improve_touch_ticks * tick_d)
            else:
                raw_bid = best_bid
            bid_active, target_bid, buy_edge = _step_bid_for_edge(
                raw_bid,
                best_ask,
                tick,
                fair,
                inputs.passive_fee_bps,
                inputs.bid_adverse_cost_bps,
                policy.min_maker_edge_bps,
            )
            bid_mult = strength_mult if bid_active else 0.0

        heavy_long = need_unwind_long and max_lots > 0.0 and pos_lots > max(q_cap, 0.5 * max_lots)
        if heavy_long:
            ask_raw = float(Decimal(str(best_ask)) + policy.unwind_step_back_ticks * tick_d)
            target_ask = _clamp_ask_post_only(ask_raw, best_bid, tick)
            ask_active = True
            ask_mult = 1.0
            sell_edge = _sell_edge_bps(
                fair, target_ask, inputs.passive_fee_bps, inputs.ask_adverse_cost_bps
            )
            regime = "ALPHA_LONG_UNWIND"
        else:
            regime = "ALPHA_LONG_ONLY" if bid_active else "FLAT_NO_ALPHA"
    elif alpha <= -entry_bps and entry_bps > 0.0:
        can_sell = max_lots <= 0.0 or pos_lots > -max_lots + 1e-9
        if can_sell:
            if spread_n >= 2 and policy.improve_touch_ticks >= 1 and -alpha >= policy.improve_alpha_bps:
                raw_ask = float(Decimal(str(best_ask)) - policy.improve_touch_ticks * tick_d)
            else:
                raw_ask = best_ask
            ask_active, target_ask, sell_edge = _step_ask_for_edge(
                raw_ask,
                best_bid,
                tick,
                fair,
                inputs.passive_fee_bps,
                inputs.ask_adverse_cost_bps,
                policy.min_maker_edge_bps,
            )
            ask_mult = strength_mult if ask_active else 0.0

        heavy_short = need_unwind_short and max_lots > 0.0 and pos_lots < -max(q_cap, 0.5 * max_lots)
        if heavy_short:
            bid_raw = float(Decimal(str(best_bid)) - policy.unwind_step_back_ticks * tick_d)
            target_bid = _clamp_bid_post_only(bid_raw, best_ask, tick)
            bid_active = True
            bid_mult = 1.0
            buy_edge = _buy_edge_bps(
                fair, target_bid, inputs.passive_fee_bps, inputs.bid_adverse_cost_bps
            )
            regime = "ALPHA_SHORT_UNWIND"
        else:
            regime = "ALPHA_SHORT_ONLY" if ask_active else "FLAT_NO_ALPHA"
    elif policy.flat_when_neutral:
        if need_unwind_long:
            ask_raw = (
                float(Decimal(str(best_ask)) - tick_d)
                if spread_n >= 2 and excess >= 1.0
                else best_ask
            )
            target_ask = _clamp_ask_post_only(ask_raw, best_bid, tick)
            ask_active = True
            ask_mult = min(1.0, max(0.35, excess))
            sell_edge = _sell_edge_bps(
                fair, target_ask, inputs.passive_fee_bps, inputs.ask_adverse_cost_bps
            )
            regime = "UNWIND_LONG"
        elif need_unwind_short:
            bid_raw = (
                float(Decimal(str(best_bid)) + tick_d)
                if spread_n >= 2 and -excess >= 1.0
                else best_bid
            )
            target_bid = _clamp_bid_post_only(bid_raw, best_ask, tick)
            bid_active = True
            bid_mult = min(1.0, max(0.35, -excess))
            buy_edge = _buy_edge_bps(
                fair, target_bid, inputs.passive_fee_bps, inputs.bid_adverse_cost_bps
            )
            regime = "UNWIND_SHORT"
        else:
            regime = "FLAT_NO_ALPHA"
    else:
        skewed_fair = fair * math.exp(-policy.neutral_skew_bps_per_lot * excess / 10_000.0)
        can_buy = max_lots <= 0.0 or pos_lots < max_lots - 1e-9
        can_sell = max_lots <= 0.0 or pos_lots > -max_lots + 1e-9
        if can_buy:
            bid_active, target_bid, buy_edge = _step_bid_for_edge(
                best_bid,
                best_ask,
                tick,
                skewed_fair,
                inputs.passive_fee_bps,
                inputs.bid_adverse_cost_bps,
                policy.min_maker_edge_bps,
            )
            bid_mult = 1.0 if bid_active else 0.0
        if can_sell:
            ask_active, target_ask, sell_edge = _step_ask_for_edge(
                best_ask,
                best_bid,
                tick,
                skewed_fair,
                inputs.passive_fee_bps,
                inputs.ask_adverse_cost_bps,
                policy.min_maker_edge_bps,
            )
            ask_mult = 1.0 if ask_active else 0.0
        if bid_active and ask_active:
            regime = "SKEWED_TWO_SIDED"
        elif bid_active:
            regime = "ALPHA_LONG_ONLY"
        elif ask_active:
            regime = "ALPHA_SHORT_ONLY"
        else:
            regime = "FLAT_NO_ALPHA"

    return AlphaMakerDecision(
        regime=regime,
        bid_active=bid_active,
        ask_active=ask_active,
        target_bid=target_bid,
        target_ask=target_ask,
        bid_size_multiplier=bid_mult,
        ask_size_multiplier=ask_mult,
        target_inventory_lots=target_inv,
        inventory_excess_lots=excess,
        buy_edge_bps=buy_edge,
        sell_edge_bps=sell_edge,
        fair_price=fair,
        effective_alpha_bps=alpha,
    )


class AlphaMakerMixin:
    """Event-driven pure-maker microstructure alpha execution for GLFTStrategy."""

    def init_alpha_maker(
        self,
        alpha_config: Mapping[str, Any] | None,
        *,
        live_mode: bool,
    ) -> None:
        self._alpha_maker_policy = AlphaMakerPolicy.from_config(
            alpha_config,
            live_mode=live_mode,
        )
        self._micro_alpha_engine = MicrostructureAlphaEngine(
            self._alpha_maker_policy.signal_config
        )
        self._alpha_maker_state: dict[str, dict[str, Any]] = defaultdict(
            lambda: {
                "last_run": float("-inf"),
                "refill": False,
                "toxic_cancels": 0,
                "last_regime": "FLAT_NO_ALPHA",
            }
        )

    @property
    def alpha_maker_enabled(self) -> bool:
        return bool(getattr(self, "_alpha_maker_policy", AlphaMakerPolicy()).enabled)

    def _maybe_cancel_toxic_resting_side(
        self,
        symbol: str,
        sig: MicrostructureAlphaSignal,
    ) -> bool:
        policy = self._alpha_maker_policy
        if policy.cancel_adverse_alpha_bps <= 0.0:
            return False
        quotes = self.quote_state[symbol]
        cancelling = self.orders_cancelling
        state = self._alpha_maker_state[symbol]
        pulled = False
        bid_oid = quotes.get("bid_oid")
        if (
            bid_oid
            and bid_oid not in cancelling
            and sig.effective_alpha_bps <= -policy.cancel_adverse_alpha_bps
        ):
            self.cancel_order(bid_oid)
            state["toxic_cancels"] += 1
            pulled = True
        ask_oid = quotes.get("ask_oid")
        if (
            ask_oid
            and ask_oid not in cancelling
            and sig.effective_alpha_bps >= policy.cancel_adverse_alpha_bps
        ):
            self.cancel_order(ask_oid)
            state["toxic_cancels"] += 1
            pulled = True
        if pulled:
            state["refill"] = True
        return pulled

    def observe_alpha_book(
        self,
        symbol: str,
        ob: OrderBook,
        now_monotonic: float,
    ) -> None:
        if not self.alpha_maker_enabled:
            return
        sig = self._micro_alpha_engine.on_orderbook(ob, now_monotonic)
        if sig is not None:
            self._maybe_cancel_toxic_resting_side(symbol, sig)

    def observe_alpha_trade(
        self,
        trade: AggTradeData,
        now_monotonic: float,
    ) -> None:
        if not self.alpha_maker_enabled:
            return
        sig = self._micro_alpha_engine.on_trade(trade, now_monotonic)
        if sig is not None:
            self._maybe_cancel_toxic_resting_side(trade.symbol, sig)

    def quote_cycle_due(self, symbol: str, mid: float, now: float) -> bool:
        if not self.alpha_maker_enabled:
            return super().quote_cycle_due(symbol, mid, now)
        policy = self._alpha_maker_policy
        state = self._alpha_maker_state[symbol]
        elapsed_ms = (now - state["last_run"]) * 1_000.0
        if elapsed_ms >= policy.min_requote_interval_ms:
            sig = self._micro_alpha_engine.current_signal(symbol, now)
            quotes = self.quote_state[symbol]
            trigger = False
            if state["refill"] and not (
                quotes.get("bid_oid") in self.orders_cancelling
                or quotes.get("ask_oid") in self.orders_cancelling
            ):
                state["refill"] = False
                trigger = True
            elif sig is not None:
                alpha = sig.effective_alpha_bps
                if alpha >= policy.entry_alpha_bps and not quotes.get("bid_oid"):
                    trigger = True
                elif alpha <= -policy.entry_alpha_bps and not quotes.get("ask_oid"):
                    trigger = True
            if trigger:
                state["last_run"] = now
                self.last_run_times[symbol] = now
                fast_state = getattr(self, "fast_requote_state", None)
                if fast_state is not None:
                    fast_state[symbol]["reference_mid"] = mid
                return True
        due = super().quote_cycle_due(symbol, mid, now)
        if due:
            state["last_run"] = now
        return due

    def run_alpha_maker_cycle(
        self,
        symbol: str,
        mid: float,
        best_bid: float,
        best_ask: float,
        current_pos: float,
        now: float,
        calibrator: Any,
        adaptive_context: Mapping[str, float] | None,
        feature_engine: Any,
    ) -> None:
        try:
            self._alpha_maker_cycle(
                symbol,
                mid,
                best_bid,
                best_ask,
                current_pos,
                now,
                calibrator,
                adaptive_context,
            )
        finally:
            feature_engine.reset_interval(symbol)

    def _alpha_maker_cycle(
        self,
        symbol: str,
        mid: float,
        best_bid: float,
        best_ask: float,
        current_pos: float,
        now: float,
        calibrator: Any,
        adaptive_context: Mapping[str, float] | None,
    ) -> None:
        del calibrator
        sig = self._micro_alpha_engine.current_signal(symbol, now)
        if sig is None:
            return
        info = self.reference_data.get_info(symbol)
        if info is None:
            return
        tick = float(info.tick_size or 0.0)
        if not math.isfinite(tick) or tick <= 0.0:
            return
        base_vol = self._calculate_safe_vol(
            symbol,
            mid,
            current_position=current_pos,
            reference_price=mid,
        )
        if base_vol <= 0.0:
            return
        lot_notional = (
            base_vol * mid
            if self.fixed_order_quantity > 0.0
            else self.inventory_lot_notional_usdt or base_vol * mid
        )
        if lot_notional <= 0.0:
            return
        current_pos_lots = (current_pos * mid) / lot_notional
        max_pos_lots = (
            self.max_pos_usdt / lot_notional if self.max_pos_usdt > 0.0 else 1.0
        )

        passive_tif = self.resolve_passive_time_in_force(
            symbol,
            use_rpi=self.use_rpi,
            fallback_to_gtx=self.rpi_fallback_to_gtx,
            route="glft_quote",
        )
        passive_fee_bps = self.passive_round_trip_fee_bps(symbol, passive_tif)
        bid_adv = float(adaptive_context.get("bid_adverse_cost_bps", 0.0)) if adaptive_context else 0.0
        ask_adv = float(adaptive_context.get("ask_adverse_cost_bps", 0.0)) if adaptive_context else 0.0

        decision = decide_pure_maker_quotes(
            AlphaMakerInput(
                policy=self._alpha_maker_policy,
                best_bid=best_bid,
                best_ask=best_ask,
                tick_size=tick,
                fair_price=sig.fair_price,
                effective_alpha_bps=sig.effective_alpha_bps,
                current_pos_lots=current_pos_lots,
                max_pos_lots=max_pos_lots,
                passive_fee_bps=passive_fee_bps,
                bid_adverse_cost_bps=bid_adv,
                ask_adverse_cost_bps=ask_adv,
            )
        )

        bid_vol = (
            self._scale_safe_volume(
                symbol,
                self._calculate_safe_vol(
                    symbol,
                    decision.target_bid,
                    side=Side.BUY,
                    current_position=current_pos,
                    reference_price=mid,
                ),
                decision.bid_size_multiplier,
                decision.target_bid,
            )
            if decision.bid_active
            else 0.0
        )
        ask_vol = (
            self._scale_safe_volume(
                symbol,
                self._calculate_safe_vol(
                    symbol,
                    decision.target_ask,
                    side=Side.SELL,
                    current_position=current_pos,
                    reference_price=mid,
                ),
                decision.ask_size_multiplier,
                decision.target_ask,
            )
            if decision.ask_active
            else 0.0
        )

        self._update_quotes(
            symbol,
            decision.target_bid,
            decision.target_ask,
            base_vol,
            time_in_force=passive_tif,
            bid_volume=bid_vol,
            ask_volume=ask_vol,
        )

        state = self._alpha_maker_state[symbol]
        state["last_regime"] = decision.regime
        quote_spread_bps = (
            (decision.target_ask - decision.target_bid) / mid * 10_000.0
            if (bid_vol > 0.0 and ask_vol > 0.0 and mid > 0.0)
            else 0.0
        )
        params = {
            "schema": "alpha_maker.v1",
            "strategy": self.name,
            "state": decision.regime,
            "mode": passive_tif,
            "time_in_force": passive_tif,
            "use_rpi": self.use_rpi,
            "mid_price": mid,
            "best_bid": best_bid,
            "best_ask": best_ask,
            "fair_value": decision.fair_price,
            "alpha_bps": decision.effective_alpha_bps,
            "prior_alpha_bps": sig.prior_alpha_bps,
            "learned_alpha_bps": sig.learned_alpha_bps,
            "alpha_confidence": sig.confidence,
            "alpha_components": dict(sig.components),
            "regime": decision.regime,
            "bid_active": bid_vol > 0.0,
            "ask_active": ask_vol > 0.0,
            "target_bid": decision.target_bid if bid_vol > 0.0 else None,
            "target_ask": decision.target_ask if ask_vol > 0.0 else None,
            "market_spread_bps": sig.spread_bps,
            "quote_spread_bps": quote_spread_bps,
            "bid_quote_qty": bid_vol,
            "ask_quote_qty": ask_vol,
            "position_qty": current_pos,
            "position_notional": current_pos * mid,
            "target_inventory_lots": decision.target_inventory_lots,
            "inventory_excess_lots": decision.inventory_excess_lots,
            "buy_edge_bps": decision.buy_edge_bps,
            "sell_edge_bps": decision.sell_edge_bps,
            "oos_ready": sig.oos_ready,
            "oos_r2": sig.oos_r2,
            "oos_ic": sig.oos_ic,
            "oos_samples": sig.oos_samples,
            "toxic_cancels": state["toxic_cancels"],
            "State": decision.regime,
            "Mode": f"ALPHA_MAKER:{passive_tif}",
            "Size": f"{max(bid_vol, ask_vol):.8g}",
        }
        self.engine.put(
            Event(
                EVENT_STRATEGY_UPDATE,
                StrategyData(
                    symbol=symbol,
                    fair_value=decision.fair_price,
                    alpha_bps=decision.effective_alpha_bps,
                    params=params,
                ),
            )
        )


__all__ = [
    "AlphaMakerDecision",
    "AlphaMakerInput",
    "AlphaMakerMixin",
    "AlphaMakerPolicy",
    "decide_pure_maker_quotes",
]
