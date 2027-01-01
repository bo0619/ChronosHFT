"""Event-driven single-symbol microstructure alpha engine.

Combines continuous-time decayed L1..L5 order-flow imbalance (Cont-Kukanov-
Stoikov OFI), depth-normalized signed trade-flow imbalance (TFI), multi-level
microprice deviation, L1 touch depletion velocity, and decayed mid momentum.

Predictions anchor to bounded prior bps weights so the strategy responds from
the first tick, and optionally blend in an online Recursive Least Squares
(RLS) model once its strictly prequential (out-of-sample, zero-lookahead) R^2
clears ``min_oos_r2`` over ``min_oos_samples`` matured observations.

Contains zero wall-clock calls; all decay and horizon clocks come from the
caller's ``now_monotonic`` timestamp.
"""

from __future__ import annotations

import math
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from alpha.signal import OnlineRidgePredictor, PrequentialScore
from event.type import AggTradeData, OrderBook

_EPS = 1e-12
_NUM_FEATURES = 8


def _finite_float(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a finite number")
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite number") from exc
    if not math.isfinite(parsed):
        raise ValueError(f"{name} must be finite")
    return parsed


def _positive_float(value: Any, name: str) -> float:
    parsed = _finite_float(value, name)
    if parsed <= 0.0:
        raise ValueError(f"{name} must be positive")
    return parsed


def _nonnegative_float(value: Any, name: str) -> float:
    parsed = _finite_float(value, name)
    if parsed < 0.0:
        raise ValueError(f"{name} must be nonnegative")
    return parsed


def _positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return int(value)


def _decay(dt_s: float, half_life_s: float) -> float:
    if dt_s <= 0.0:
        return 1.0
    if half_life_s <= 0.0:
        return 0.0
    return 0.5 ** (dt_s / half_life_s)


def _clip(value: float, limit: float) -> float:
    if value > limit:
        return limit
    if value < -limit:
        return -limit
    return value


@dataclass(frozen=True, slots=True)
class MicrostructureAlphaConfig:
    ofi_fast_half_life_s: float = 0.25
    ofi_slow_half_life_s: float = 1.5
    tfi_fast_half_life_s: float = 0.25
    tfi_slow_half_life_s: float = 1.5
    depletion_half_life_s: float = 0.35
    momentum_half_life_s: float = 0.5
    level_decay: float = 0.5
    levels: int = 5
    microprice_weight: float = 1.0
    ofi_fast_bps: float = 1.5
    ofi_slow_bps: float = 1.0
    tfi_fast_bps: float = 2.0
    tfi_slow_bps: float = 1.2
    depletion_bps: float = 1.0
    max_alpha_bps: float = 15.0
    use_prior: bool = True
    use_online_rls: bool = True
    learned_blend_weight: float = 0.7
    prediction_horizon_s: float = 1.0
    rls_sample_interval_s: float = 0.2
    rls_forgetting_factor: float = 0.998
    rls_ridge_lambda: float = 5.0
    oos_half_life: float = 500.0
    min_oos_samples: int = 100
    min_oos_r2: float = 0.0

    def __post_init__(self) -> None:
        for name in (
            "ofi_fast_half_life_s",
            "ofi_slow_half_life_s",
            "tfi_fast_half_life_s",
            "tfi_slow_half_life_s",
            "depletion_half_life_s",
            "momentum_half_life_s",
            "prediction_horizon_s",
            "rls_sample_interval_s",
            "rls_ridge_lambda",
            "oos_half_life",
        ):
            object.__setattr__(self, name, _positive_float(getattr(self, name), name))
        for name in (
            "level_decay",
            "microprice_weight",
            "ofi_fast_bps",
            "ofi_slow_bps",
            "tfi_fast_bps",
            "tfi_slow_bps",
            "depletion_bps",
            "max_alpha_bps",
        ):
            object.__setattr__(self, name, _nonnegative_float(getattr(self, name), name))
        object.__setattr__(self, "levels", _positive_int(self.levels, "levels"))
        object.__setattr__(
            self,
            "min_oos_samples",
            _positive_int(self.min_oos_samples, "min_oos_samples"),
        )
        blend = _finite_float(self.learned_blend_weight, "learned_blend_weight")
        if not 0.0 <= blend <= 1.0:
            raise ValueError("learned_blend_weight must be in [0, 1]")
        object.__setattr__(self, "learned_blend_weight", blend)
        ff = _finite_float(self.rls_forgetting_factor, "rls_forgetting_factor")
        if not 0.0 < ff <= 1.0:
            raise ValueError("rls_forgetting_factor must be in (0, 1]")
        object.__setattr__(self, "rls_forgetting_factor", ff)
        min_r2 = _finite_float(self.min_oos_r2, "min_oos_r2")
        if not -1.0 < min_r2 < 1.0:
            raise ValueError("min_oos_r2 must be in (-1, 1)")
        object.__setattr__(self, "min_oos_r2", min_r2)

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None) -> MicrostructureAlphaConfig:
        if not isinstance(raw, Mapping):
            return cls()
        defaults = cls()
        kwargs: dict[str, Any] = {}
        for field_name in (
            "ofi_fast_half_life_s",
            "ofi_slow_half_life_s",
            "tfi_fast_half_life_s",
            "tfi_slow_half_life_s",
            "depletion_half_life_s",
            "momentum_half_life_s",
            "level_decay",
            "levels",
            "microprice_weight",
            "ofi_fast_bps",
            "ofi_slow_bps",
            "tfi_fast_bps",
            "tfi_slow_bps",
            "depletion_bps",
            "max_alpha_bps",
            "use_prior",
            "use_online_rls",
            "learned_blend_weight",
            "prediction_horizon_s",
            "rls_sample_interval_s",
            "rls_forgetting_factor",
            "rls_ridge_lambda",
            "oos_half_life",
            "min_oos_samples",
            "min_oos_r2",
        ):
            if field_name in raw:
                val = raw[field_name]
                if field_name in {"use_prior", "use_online_rls"}:
                    if not isinstance(val, bool):
                        raise ValueError(f"{field_name} must be a boolean")
                    kwargs[field_name] = val
                elif field_name in {"levels", "min_oos_samples"}:
                    kwargs[field_name] = _positive_int(val, field_name)
                else:
                    kwargs[field_name] = val
            else:
                kwargs[field_name] = getattr(defaults, field_name)
        return cls(**kwargs)


@dataclass(frozen=True, slots=True)
class MicrostructureAlphaSignal:
    symbol: str
    timestamp: float
    mid: float
    best_bid: float
    best_ask: float
    spread_bps: float
    alpha_bps: float
    prior_alpha_bps: float
    learned_alpha_bps: float
    confidence: float
    effective_alpha_bps: float
    fair_price: float
    oos_ready: bool
    oos_r2: float
    oos_ic: float
    oos_samples: int
    components: dict[str, float]


@dataclass(slots=True)
class _SymbolAlphaState:
    cfg: MicrostructureAlphaConfig
    last_book_t: float | None = None
    last_trade_t: float | None = None
    last_rls_sample_t: float = float("-inf")
    prev_mid: float = 0.0
    best_bid: float = 0.0
    best_ask: float = 0.0
    best_bid_vol: float = 0.0
    best_ask_vol: float = 0.0
    prev_bids: tuple[tuple[float, float], ...] = ()
    prev_asks: tuple[tuple[float, float], ...] = ()
    depth_ref: float = 1.0
    ofi_fast_signed: float = 0.0
    ofi_fast_abs: float = 0.0
    ofi_slow_signed: float = 0.0
    ofi_slow_abs: float = 0.0
    tfi_fast_signed: float = 0.0
    tfi_fast_abs: float = 0.0
    tfi_slow_signed: float = 0.0
    tfi_slow_abs: float = 0.0
    depletion_signed: float = 0.0
    depletion_abs: float = 0.0
    microprice_bps: float = 0.0
    l1_imbalance: float = 0.0
    mid_momentum_bps: float = 0.0
    last_signal: MicrostructureAlphaSignal | None = None
    rls: OnlineRidgePredictor = field(init=False)
    score: PrequentialScore = field(init=False)
    pending_samples: deque[tuple[float, float, list[float], float]] = field(
        default_factory=lambda: deque(maxlen=2048)
    )

    def __post_init__(self) -> None:
        self.rls = OnlineRidgePredictor(
            num_features=_NUM_FEATURES + 1,
            lambda_reg=self.cfg.rls_ridge_lambda,
            forgetting_factor=self.cfg.rls_forgetting_factor,
            prediction_clip_bps=max(1.0, self.cfg.max_alpha_bps),
        )
        self.score = PrequentialScore(half_life=self.cfg.oos_half_life)


def _extract_levels(
    ob: OrderBook,
    levels: int,
    *,
    is_bid: bool,
) -> tuple[tuple[float, float], ...]:
    getter = ob.get_top_bids if is_bid else ob.get_top_asks
    raw = getter(levels) if callable(getter) else ()
    out: list[tuple[float, float]] = []
    for item in raw or ():
        if len(item) < 2:
            continue
        p = float(item[0])
        q = float(item[1])
        if math.isfinite(p) and math.isfinite(q) and p > 0.0 and q >= 0.0:
            out.append((p, q))
    if not out:
        p, q = ob.get_best_bid() if is_bid else ob.get_best_ask()
        if math.isfinite(p) and math.isfinite(q) and p > 0.0 and q >= 0.0:
            out.append((float(p), float(q)))
    return tuple(out[:levels])


def _ofi_level_delta(
    curr_bids: tuple[tuple[float, float], ...],
    prev_bids: tuple[tuple[float, float], ...],
    curr_asks: tuple[tuple[float, float], ...],
    prev_asks: tuple[tuple[float, float], ...],
    level_decay: float,
) -> float:
    if not prev_bids or not prev_asks:
        return 0.0
    n = min(len(curr_bids), len(prev_bids), len(curr_asks), len(prev_asks))
    total = 0.0
    for idx in range(n):
        weight = math.exp(-level_decay * idx)
        bp, bq = curr_bids[idx]
        pbp, pbq = prev_bids[idx]
        if bp > pbp + _EPS:
            e_bid = bq
        elif abs(bp - pbp) <= _EPS:
            e_bid = bq - pbq
        else:
            e_bid = -pbq

        ap, aq = curr_asks[idx]
        pap, paq = prev_asks[idx]
        if ap < pap - _EPS:
            e_ask = aq
        elif abs(ap - pap) <= _EPS:
            e_ask = aq - paq
        else:
            e_ask = -paq

        total += weight * (e_bid - e_ask)
    return total


def _multi_level_microprice_bps(
    bids: tuple[tuple[float, float], ...],
    asks: tuple[tuple[float, float], ...],
    mid: float,
    level_decay: float,
    max_alpha_bps: float,
) -> float:
    if not bids or not asks or mid <= 0.0:
        return 0.0
    n = min(len(bids), len(asks))
    w_bid_px = 0.0
    w_ask_px = 0.0
    w_bid_q = 0.0
    w_ask_q = 0.0
    for idx in range(n):
        w = math.exp(-level_decay * idx)
        bp, bq = bids[idx]
        ap, aq = asks[idx]
        w_bid_px += w * bp * bq
        w_bid_q += w * bq
        w_ask_px += w * ap * aq
        w_ask_q += w * aq
    total_q = w_bid_q + w_ask_q
    if total_q <= _EPS or w_bid_q <= _EPS or w_ask_q <= _EPS:
        return 0.0
    bid_vwap = w_bid_px / w_bid_q
    ask_vwap = w_ask_px / w_ask_q
    micro = (bid_vwap * w_ask_q + ask_vwap * w_bid_q) / total_q
    return _clip(math.log(micro / mid) * 10_000.0, max_alpha_bps)


def _norm_ratio(signed: float, abs_acc: float, floor: float) -> float:
    denom = abs_acc + max(floor, _EPS)
    return _clip(signed / denom, 1.0)


def _pillar_confidence(
    microprice_bps: float,
    ofi_fast: float,
    tfi_fast: float,
) -> float:
    signs: list[int] = []
    if abs(microprice_bps) > 0.15:
        signs.append(1 if microprice_bps > 0.0 else -1)
    if abs(ofi_fast) > 0.12:
        signs.append(1 if ofi_fast > 0.0 else -1)
    if abs(tfi_fast) > 0.12:
        signs.append(1 if tfi_fast > 0.0 else -1)
    if not signs:
        return 1.0
    if len(signs) == 1:
        return 0.85
    if all(s == signs[0] for s in signs):
        return 1.0
    return 0.55


class MicrostructureAlphaEngine:
    """Continuous-time single-symbol microstructure alpha estimator."""

    def __init__(self, config: MicrostructureAlphaConfig | None = None) -> None:
        self.config = config or MicrostructureAlphaConfig()
        self._states: dict[str, _SymbolAlphaState] = {}

    def _state(self, symbol: str) -> _SymbolAlphaState:
        key = str(symbol or "").upper()
        state = self._states.get(key)
        if state is None:
            state = _SymbolAlphaState(cfg=self.config)
            self._states[key] = state
        return state

    def _decay_tfi(self, state: _SymbolAlphaState, now_monotonic: float) -> None:
        if state.last_trade_t is None:
            state.last_trade_t = now_monotonic
            return
        dt = max(0.0, now_monotonic - state.last_trade_t)
        if dt <= 0.0:
            return
        d_fast = _decay(dt, self.config.tfi_fast_half_life_s)
        d_slow = _decay(dt, self.config.tfi_slow_half_life_s)
        state.tfi_fast_signed *= d_fast
        state.tfi_fast_abs *= d_fast
        state.tfi_slow_signed *= d_slow
        state.tfi_slow_abs *= d_slow
        state.last_trade_t = now_monotonic

    def _decay_book_flows(self, state: _SymbolAlphaState, now_monotonic: float) -> float:
        if state.last_book_t is None:
            return 0.0
        dt = max(0.0, now_monotonic - state.last_book_t)
        if dt <= 0.0:
            return 0.0
        d_ofi_f = _decay(dt, self.config.ofi_fast_half_life_s)
        d_ofi_s = _decay(dt, self.config.ofi_slow_half_life_s)
        d_dep = _decay(dt, self.config.depletion_half_life_s)
        d_mom = _decay(dt, self.config.momentum_half_life_s)
        state.ofi_fast_signed *= d_ofi_f
        state.ofi_fast_abs *= d_ofi_f
        state.ofi_slow_signed *= d_ofi_s
        state.ofi_slow_abs *= d_ofi_s
        state.depletion_signed *= d_dep
        state.depletion_abs *= d_dep
        state.mid_momentum_bps *= d_mom
        return dt

    def _build_signal(
        self,
        symbol: str,
        state: _SymbolAlphaState,
        now_monotonic: float,
        *,
        ofi_scale: float = 1.0,
        tfi_scale: float = 1.0,
        dep_scale: float = 1.0,
        mom_scale: float = 1.0,
    ) -> MicrostructureAlphaSignal:
        cfg = self.config
        mid = state.prev_mid
        best_bid = state.best_bid
        best_ask = state.best_ask
        spread_bps = (best_ask - best_bid) / mid * 10_000.0 if mid > 0.0 else 0.0
        floor = 0.25 * max(state.depth_ref, 1e-9)

        ofi_fast = _norm_ratio(state.ofi_fast_signed * ofi_scale, state.ofi_fast_abs * ofi_scale, floor)
        ofi_slow = _norm_ratio(state.ofi_slow_signed * ofi_scale, state.ofi_slow_abs * ofi_scale, floor)
        tfi_fast = _norm_ratio(state.tfi_fast_signed * tfi_scale, state.tfi_fast_abs * tfi_scale, floor)
        tfi_slow = _norm_ratio(state.tfi_slow_signed * tfi_scale, state.tfi_slow_abs * tfi_scale, floor)
        depletion = _norm_ratio(state.depletion_signed * dep_scale, state.depletion_abs * dep_scale, floor)
        momentum = _clip(state.mid_momentum_bps * mom_scale, cfg.max_alpha_bps)

        prior_raw = (
            cfg.microprice_weight * state.microprice_bps
            + cfg.ofi_fast_bps * ofi_fast
            + cfg.ofi_slow_bps * ofi_slow
            + cfg.tfi_fast_bps * tfi_fast
            + cfg.tfi_slow_bps * tfi_slow
            + cfg.depletion_bps * depletion
        )
        prior_alpha = _clip(prior_raw, cfg.max_alpha_bps) if cfg.use_prior else 0.0

        features = [
            1.0,
            state.microprice_bps,
            state.l1_imbalance,
            ofi_fast,
            ofi_slow,
            tfi_fast,
            tfi_slow,
            depletion,
            momentum,
        ]
        learned_alpha = (
            _clip(state.rls.predict(features), cfg.max_alpha_bps)
            if cfg.use_online_rls
            else 0.0
        )
        oos_ready = bool(
            cfg.use_online_rls
            and state.score.count >= cfg.min_oos_samples
            and state.score.r2 > cfg.min_oos_r2
        )

        if cfg.use_prior and oos_ready:
            raw_alpha = (
                (1.0 - cfg.learned_blend_weight) * prior_alpha
                + cfg.learned_blend_weight * learned_alpha
            )
        elif oos_ready:
            raw_alpha = learned_alpha
        elif cfg.use_prior:
            raw_alpha = prior_alpha
        else:
            raw_alpha = 0.0

        alpha_bps = _clip(raw_alpha, cfg.max_alpha_bps)
        confidence = _pillar_confidence(state.microprice_bps, ofi_fast, tfi_fast)
        effective_alpha = _clip(alpha_bps * confidence, cfg.max_alpha_bps)
        fair_price = mid * math.exp(effective_alpha / 10_000.0) if mid > 0.0 else 0.0

        components = {
            "microprice_bps": state.microprice_bps,
            "l1_imbalance": state.l1_imbalance,
            "ofi_fast": ofi_fast,
            "ofi_slow": ofi_slow,
            "tfi_fast": tfi_fast,
            "tfi_slow": tfi_slow,
            "depletion_imbalance": depletion,
            "mid_momentum_bps": momentum,
        }
        return MicrostructureAlphaSignal(
            symbol=symbol,
            timestamp=now_monotonic,
            mid=mid,
            best_bid=best_bid,
            best_ask=best_ask,
            spread_bps=spread_bps,
            alpha_bps=alpha_bps,
            prior_alpha_bps=prior_alpha,
            learned_alpha_bps=learned_alpha,
            confidence=confidence,
            effective_alpha_bps=effective_alpha,
            fair_price=fair_price,
            oos_ready=oos_ready,
            oos_r2=float(state.score.r2),
            oos_ic=float(state.score.ic),
            oos_samples=int(state.score.count),
            components=components,
        )

    def _update_rls(
        self,
        state: _SymbolAlphaState,
        now_monotonic: float,
        mid: float,
        sig: MicrostructureAlphaSignal,
    ) -> None:
        cfg = self.config
        if not cfg.use_online_rls or mid <= 0.0:
            return
        while (
            state.pending_samples
            and now_monotonic - state.pending_samples[0][0] >= cfg.prediction_horizon_s
        ):
            _sample_t, sample_mid, sample_feat, sample_pred = state.pending_samples.popleft()
            if sample_mid > 0.0:
                y_bps = _clip(math.log(mid / sample_mid) * 10_000.0, 2.0 * max(1.0, cfg.max_alpha_bps))
                # Score prequentially BEFORE fitting on the matured return.
                state.score.update(sample_pred, y_bps)
                state.rls.update(sample_feat, y_bps)

        if now_monotonic - state.last_rls_sample_t >= cfg.rls_sample_interval_s:
            comp = sig.components
            feat = [
                1.0,
                comp["microprice_bps"],
                comp["l1_imbalance"],
                comp["ofi_fast"],
                comp["ofi_slow"],
                comp["tfi_fast"],
                comp["tfi_slow"],
                comp["depletion_imbalance"],
                comp["mid_momentum_bps"],
            ]
            pred = _clip(state.rls.predict(feat), cfg.max_alpha_bps)
            state.pending_samples.append((now_monotonic, mid, feat, pred))
            state.last_rls_sample_t = now_monotonic

    def on_orderbook(
        self,
        ob: OrderBook,
        now_monotonic: float,
    ) -> MicrostructureAlphaSignal | None:
        best_bid, bid_vol = ob.get_best_bid()
        best_ask, ask_vol = ob.get_best_ask()
        if (
            not math.isfinite(best_bid)
            or not math.isfinite(best_ask)
            or best_bid <= 0.0
            or best_ask <= best_bid
        ):
            return None
        symbol = str(ob.symbol or "").upper()
        state = self._state(symbol)
        mid = (best_bid + best_ask) / 2.0

        self._decay_book_flows(state, now_monotonic)
        self._decay_tfi(state, now_monotonic)

        curr_bids = _extract_levels(ob, self.config.levels, is_bid=True)
        curr_asks = _extract_levels(ob, self.config.levels, is_bid=False)

        ofi_delta = _ofi_level_delta(
            curr_bids, state.prev_bids, curr_asks, state.prev_asks, self.config.level_decay
        )
        abs_ofi = abs(ofi_delta)
        state.ofi_fast_signed += ofi_delta
        state.ofi_fast_abs += abs_ofi
        state.ofi_slow_signed += ofi_delta
        state.ofi_slow_abs += abs_ofi

        if state.last_book_t is not None:
            bid_drain = (
                max(0.0, state.best_bid_vol - bid_vol)
                if abs(best_bid - state.best_bid) <= _EPS
                else 0.0
            )
            ask_drain = (
                max(0.0, state.best_ask_vol - ask_vol)
                if abs(best_ask - state.best_ask) <= _EPS
                else 0.0
            )
            dep_delta = ask_drain - bid_drain
            state.depletion_signed += dep_delta
            state.depletion_abs += abs(dep_delta)

        if state.prev_mid > 0.0:
            state.mid_momentum_bps = _clip(
                state.mid_momentum_bps + math.log(mid / state.prev_mid) * 10_000.0,
                self.config.max_alpha_bps,
            )

        bid_v = max(0.0, float(bid_vol))
        ask_v = max(0.0, float(ask_vol))
        state.depth_ref = 0.9 * state.depth_ref + 0.1 * max(1e-6, 0.5 * (bid_v + ask_v))
        state.l1_imbalance = (bid_v - ask_v) / (bid_v + ask_v) if (bid_v + ask_v) > _EPS else 0.0
        state.microprice_bps = _multi_level_microprice_bps(
            curr_bids, curr_asks, mid, self.config.level_decay, self.config.max_alpha_bps
        )
        state.prev_mid = mid
        state.best_bid = float(best_bid)
        state.best_ask = float(best_ask)
        state.best_bid_vol = bid_v
        state.best_ask_vol = ask_v
        state.prev_bids = curr_bids
        state.prev_asks = curr_asks
        state.last_book_t = now_monotonic

        sig = self._build_signal(symbol, state, now_monotonic)
        self._update_rls(state, now_monotonic, mid, sig)
        state.last_signal = sig
        return sig

    def on_trade(
        self,
        trade: AggTradeData,
        now_monotonic: float,
    ) -> MicrostructureAlphaSignal | None:
        symbol = str(trade.symbol or "").upper()
        state = self._state(symbol)
        self._decay_tfi(state, now_monotonic)
        qty = max(0.0, float(trade.quantity))
        if qty > 0.0:
            sign = -1.0 if trade.maker_is_buyer else 1.0
            state.tfi_fast_signed += sign * qty
            state.tfi_fast_abs += qty
            state.tfi_slow_signed += sign * qty
            state.tfi_slow_abs += qty
        if state.last_book_t is None or state.prev_mid <= 0.0:
            return None
        dt_book = max(0.0, now_monotonic - state.last_book_t)
        sig = self._build_signal(
            symbol,
            state,
            now_monotonic,
            ofi_scale=_decay(dt_book, self.config.ofi_fast_half_life_s),
            dep_scale=_decay(dt_book, self.config.depletion_half_life_s),
            mom_scale=_decay(dt_book, self.config.momentum_half_life_s),
        )
        state.last_signal = sig
        return sig

    def current_signal(
        self,
        symbol: str,
        now_monotonic: float,
    ) -> MicrostructureAlphaSignal | None:
        state = self._states.get(str(symbol or "").upper())
        if state is None or state.last_book_t is None or state.prev_mid <= 0.0:
            return None
        dt_book = max(0.0, now_monotonic - state.last_book_t)
        dt_trade = (
            max(0.0, now_monotonic - state.last_trade_t)
            if state.last_trade_t is not None
            else 0.0
        )
        return self._build_signal(
            str(symbol).upper(),
            state,
            now_monotonic,
            ofi_scale=_decay(dt_book, self.config.ofi_fast_half_life_s),
            tfi_scale=_decay(dt_trade, self.config.tfi_fast_half_life_s),
            dep_scale=_decay(dt_book, self.config.depletion_half_life_s),
            mom_scale=_decay(dt_book, self.config.momentum_half_life_s),
        )


__all__ = [
    "MicrostructureAlphaConfig",
    "MicrostructureAlphaEngine",
    "MicrostructureAlphaSignal",
]
