"""Permit activation and send-reservation handlers for RPI journal replay."""

from __future__ import annotations

import math
from collections.abc import Mapping
from decimal import ROUND_CEILING
from typing import Any

from governance.calibration_artifact_parsing import (
    _decimal_text,
    _exact_payload,
    _journal_decimal,
    _journal_int,
    _usdt_to_microu,
    _utc_timestamp_to_ns,
    _validated_sha256,
)
from governance.calibration_artifact_types import (
    CALIBRATION_ACTIVATION_KIND,
    CALIBRATION_JOURNAL_SCHEMA,
    CALIBRATION_RESERVATION_KIND,
    EXPECTED_MODEL,
    EXPECTED_STRATEGY,
    EXPECTED_VENUE,
    NANOSECONDS_PER_SECOND,
    USDT_MICRO_SCALE,
    CalibrationArtifactError,
    _CALIBRATION_ACTIVATION_KEYS,
    _CALIBRATION_RESERVATION_KEYS,
    _CLIENT_OID_RE,
    _CalibrationActivation,
    _CalibrationReservation,
)


def handle_permit_activation(
    replay: Any,
    raw_payload: Mapping[str, Any],
    *,
    seq: int,
    line_number: int,
) -> None:
    payload = _exact_payload(
        raw_payload,
        _CALIBRATION_ACTIVATION_KEYS,
        CALIBRATION_ACTIVATION_KIND,
        line_number,
    )
    if payload.get("schema") != CALIBRATION_JOURNAL_SCHEMA:
        raise CalibrationArtifactError(
            f"invalid calibration activation schema at line {line_number}"
        )
    permit_id = str(payload.get("permit_id", "") or "").strip()
    if not permit_id or len(permit_id) > 128:
        raise CalibrationArtifactError(
            f"invalid calibration permit_id at line {line_number}"
        )
    permit_sha256 = _validated_sha256(
        payload.get("permit_sha256"),
        "calibration permit_sha256",
        line_number,
    )
    if (
        permit_id in replay.activations
        or permit_id in replay.expired_permits
        or permit_sha256
        in {item.permit_sha256 for item in replay.activations.values()}
    ):
        raise CalibrationArtifactError(
            f"duplicate calibration permit activation at line {line_number}"
        )
    if replay.open_permit_id:
        raise CalibrationArtifactError(
            "calibration permit activation overlaps an unexpired permit "
            f"at line {line_number}"
        )

    activated_at_ns = _journal_int(
        payload,
        "activated_at_exchange_ns",
        line_number,
        minimum=1,
    )
    not_before_ns = _journal_int(
        payload,
        "not_before_exchange_ns",
        line_number,
        minimum=1,
    )
    expires_at_ns = _journal_int(
        payload,
        "expires_at_exchange_ns",
        line_number,
        minimum=1,
    )
    if not not_before_ns <= activated_at_ns < expires_at_ns:
        raise CalibrationArtifactError(
            f"permit activation is outside its window at line {line_number}"
        )
    if activated_at_ns < replay.last_expired_exchange_ns:
        raise CalibrationArtifactError(
            f"permit activation time moved backwards at line {line_number}"
        )

    signed_permit = payload.get("signed_permit")
    permit = replay._validate_signed_permit(
        signed_permit,
        permit_sha256,
        validation_ns=activated_at_ns,
        line_number=line_number,
    )
    identity = {
        "permit_id": permit_id,
        "deployment_id": replay.deployment_id,
        "stage": "rpi_calibration_canary",
        "venue": EXPECTED_VENUE,
        "symbol": replay.symbol,
        "model": EXPECTED_MODEL,
        "calibration_config_sha256": (
            replay.calibration_config_sha256
        ),
        "target_deployment_config_sha256": (
            replay.target_deployment_config_sha256
        ),
        "strategy_policy_sha256": replay.strategy_policy_sha256,
        "implementation_sha256": replay.implementation_sha256,
    }
    if any(
        payload.get(field) != expected
        or permit.get(field) != expected
        for field, expected in identity.items()
    ):
        raise CalibrationArtifactError(
            f"calibration activation identity mismatch at line {line_number}"
        )
    if (
        _utc_timestamp_to_ns(
            permit.get("not_before_utc"),
            "permit.not_before_utc",
            line_number,
        )
        != not_before_ns
        or _utc_timestamp_to_ns(
            permit.get("expires_at_utc"),
            "permit.expires_at_utc",
            line_number,
        )
        != expires_at_ns
    ):
        raise CalibrationArtifactError(
            f"calibration permit timestamps mismatch at line {line_number}"
        )
    replay._register_signed_window(
        permit_id=permit_id,
        permit_sha256=permit_sha256,
        not_before_ns=not_before_ns,
        expires_at_ns=expires_at_ns,
        line_number=line_number,
    )

    policy = permit["policy"]
    signed_depths = tuple(
        _decimal_text(
            _journal_decimal(
                value,
                "permit.policy.fixed_depths_bps",
                line_number,
            )
        )
        for value in policy["fixed_depths_bps"]
    )
    raw_depths = payload.get("fixed_depths_bps")
    if not isinstance(raw_depths, list):
        raise CalibrationArtifactError(
            f"fixed_depths_bps must be a list at line {line_number}"
        )
    journal_depths = tuple(
        _decimal_text(
            _journal_decimal(
                value,
                "activation.fixed_depths_bps",
                line_number,
            )
        )
        for value in raw_depths
    )
    if journal_depths != signed_depths:
        raise CalibrationArtifactError(
            f"activation depth schedule mismatch at line {line_number}"
        )

    expected_limits = {
        "order_ttl_ns": int(
            (
                _journal_decimal(
                    policy["order_ttl_sec"],
                    "permit.policy.order_ttl_sec",
                    line_number,
                )
                * NANOSECONDS_PER_SECOND
            ).to_integral_value(rounding=ROUND_CEILING)
        ),
        "min_order_interval_ns": int(
            (
                _journal_decimal(
                    policy["min_order_interval_sec"],
                    "permit.policy.min_order_interval_sec",
                    line_number,
                )
                * NANOSECONDS_PER_SECOND
            ).to_integral_value(rounding=ROUND_CEILING)
        ),
        "max_active_orders": policy["max_active_orders"],
        "max_order_count": policy["max_order_count"],
        "min_order_notional_microu": _usdt_to_microu(
            _journal_decimal(
                policy["min_order_notional_usdt"],
                "permit.policy.min_order_notional_usdt",
                line_number,
            ),
            upper_bound=False,
        ),
        "max_order_notional_microu": _usdt_to_microu(
            _journal_decimal(
                policy["max_order_notional_usdt"],
                "permit.policy.max_order_notional_usdt",
                line_number,
            ),
            upper_bound=True,
        ),
        "max_cumulative_submitted_notional_microu": _usdt_to_microu(
            _journal_decimal(
                policy["max_cumulative_submitted_notional_usdt"],
                "permit.policy.max_cumulative_submitted_notional_usdt",
                line_number,
            ),
            upper_bound=True,
        ),
        "max_calibration_loss_microu": _usdt_to_microu(
            _journal_decimal(
                policy["max_calibration_loss_usdt"],
                "permit.policy.max_calibration_loss_usdt",
                line_number,
            ),
            upper_bound=True,
        ),
    }
    limits = {
        field: _journal_int(
            payload,
            field,
            line_number,
            minimum=1,
        )
        for field in expected_limits
    }
    if limits != expected_limits:
        raise CalibrationArtifactError(
            f"activation limits differ from signed policy at line {line_number}"
        )

    starting_count = _journal_int(
        payload,
        "starting_reserved_order_count",
        line_number,
    )
    starting_cumulative = _journal_int(
        payload,
        "starting_cumulative_submitted_notional_microu",
        line_number,
    )
    if (
        starting_count != replay.reserved_order_count
        or starting_cumulative != replay.cumulative_notional_microu
    ):
        raise CalibrationArtifactError(
            f"calibration deployment quota reset at line {line_number}"
        )
    start_equity = _journal_int(
        payload,
        "deployment_start_equity_microu",
        line_number,
        minimum=1,
    )
    start_cash_flow = _journal_int(
        payload,
        "deployment_start_external_cash_flow_microu",
        line_number,
        minimum=None,
    )
    peak_observed_loss = _journal_int(
        payload,
        "peak_observed_loss_microu",
        line_number,
    )
    effective_loss_cap = _journal_int(
        payload,
        "effective_deployment_loss_cap_microu",
        line_number,
        minimum=1,
    )
    expected_loss_cap = min(
        (
            replay.effective_loss_cap_microu
            or limits["max_calibration_loss_microu"]
        ),
        limits["max_calibration_loss_microu"],
    )
    if effective_loss_cap != expected_loss_cap:
        raise CalibrationArtifactError(
            f"calibration loss cap widened at line {line_number}"
        )
    if replay.deployment_start_equity_microu and (
        start_equity != replay.deployment_start_equity_microu
        or start_cash_flow
        != replay.deployment_start_external_cash_flow_microu
    ):
        raise CalibrationArtifactError(
            f"calibration loss baseline reset at line {line_number}"
        )
    if (
        peak_observed_loss < replay.peak_observed_loss_microu
        or peak_observed_loss >= effective_loss_cap
    ):
        raise CalibrationArtifactError(
            "calibration peak loss regressed or a breached permit was "
            f"activated at line {line_number}"
        )

    activation = _CalibrationActivation(
        seq=seq,
        line_number=line_number,
        permit_id=permit_id,
        permit_sha256=permit_sha256,
        deployment_id=replay.deployment_id,
        symbol=replay.symbol,
        calibration_config_sha256=replay.calibration_config_sha256,
        target_deployment_config_sha256=(
            replay.target_deployment_config_sha256
        ),
        strategy_policy_sha256=replay.strategy_policy_sha256,
        implementation_sha256=replay.implementation_sha256,
        activated_at_exchange_ns=activated_at_ns,
        not_before_exchange_ns=not_before_ns,
        expires_at_exchange_ns=expires_at_ns,
        fixed_depths_bps=journal_depths,
        order_ttl_ns=limits["order_ttl_ns"],
        min_order_interval_ns=limits["min_order_interval_ns"],
        max_active_orders=limits["max_active_orders"],
        max_order_count=limits["max_order_count"],
        min_order_notional_microu=limits[
            "min_order_notional_microu"
        ],
        max_order_notional_microu=limits[
            "max_order_notional_microu"
        ],
        max_cumulative_submitted_notional_microu=limits[
            "max_cumulative_submitted_notional_microu"
        ],
        max_calibration_loss_microu=limits[
            "max_calibration_loss_microu"
        ],
        effective_deployment_loss_cap_microu=effective_loss_cap,
        deployment_start_equity_microu=start_equity,
        deployment_start_external_cash_flow_microu=start_cash_flow,
        peak_observed_loss_microu=peak_observed_loss,
        starting_reserved_order_count=starting_count,
        starting_cumulative_submitted_notional_microu=(
            starting_cumulative
        ),
    )
    replay.activations[permit_id] = activation
    replay.permit_identities[permit_id] = (
        permit_sha256,
        replay.deployment_id,
    )
    replay.open_permit_id = permit_id
    replay.latest_signed_window_end_ns = expires_at_ns
    replay.deployment_start_equity_microu = start_equity
    replay.deployment_start_external_cash_flow_microu = start_cash_flow
    replay.effective_loss_cap_microu = effective_loss_cap
    replay.peak_observed_loss_microu = peak_observed_loss


def handle_send_reservation(
    replay: Any,
    raw_payload: Mapping[str, Any],
    *,
    seq: int,
    line_number: int,
) -> None:
    payload = _exact_payload(
        raw_payload,
        _CALIBRATION_RESERVATION_KEYS,
        CALIBRATION_RESERVATION_KIND,
        line_number,
    )
    if payload.get("schema") != CALIBRATION_JOURNAL_SCHEMA:
        raise CalibrationArtifactError(
            f"invalid calibration reservation schema at line {line_number}"
        )
    permit_id = str(payload.get("permit_id", "") or "").strip()
    activation = replay.activations.get(permit_id)
    if (
        activation is None
        or permit_id != replay.open_permit_id
        or permit_id in replay.expired_permits
    ):
        raise CalibrationArtifactError(
            "calibration reservation lacks a unique active permit at "
            f"line {line_number}"
        )
    identity = {
        "permit_sha256": activation.permit_sha256,
        "deployment_id": replay.deployment_id,
        "calibration_config_sha256": replay.calibration_config_sha256,
        "target_deployment_config_sha256": (
            replay.target_deployment_config_sha256
        ),
        "strategy_policy_sha256": replay.strategy_policy_sha256,
        "implementation_sha256": replay.implementation_sha256,
    }
    if any(payload.get(field) != value for field, value in identity.items()):
        raise CalibrationArtifactError(
            f"calibration reservation identity mismatch at line {line_number}"
        )

    reservation_id = str(payload.get("reservation_id", "") or "")
    client_oid = str(payload.get("client_oid", "") or "")
    if (
        not _CLIENT_OID_RE.fullmatch(client_oid)
        or reservation_id != client_oid
        or client_oid in replay.send_ids
    ):
        raise CalibrationArtifactError(
            f"invalid or duplicate reservation identity at line {line_number}"
        )
    expected_contract = {
        "symbol": replay.symbol,
        "strategy_id": EXPECTED_STRATEGY,
        "order_type": "LIMIT",
        "time_in_force": "RPI",
        "post_only": True,
    }
    if any(
        payload.get(field) != value
        for field, value in expected_contract.items()
    ) or not isinstance(payload.get("reduce_only"), bool):
        raise CalibrationArtifactError(
            f"calibration reservation order contract mismatch at line "
            f"{line_number}"
        )

    reservation_seq = _journal_int(
        payload,
        "reservation_seq",
        line_number,
        minimum=1,
    )
    if reservation_seq != replay.reserved_order_count + 1:
        raise CalibrationArtifactError(
            f"non-contiguous reservation sequence at line {line_number}"
        )
    reserved_at_ns = _journal_int(
        payload,
        "reserved_at_exchange_ns",
        line_number,
        minimum=1,
    )
    if not (
        activation.activated_at_exchange_ns
        <= reserved_at_ns
        < activation.expires_at_exchange_ns
    ):
        raise CalibrationArtifactError(
            f"reservation is outside its active permit at line {line_number}"
        )
    if (
        replay.last_reserved_exchange_ns
        and reserved_at_ns - replay.last_reserved_exchange_ns
        < activation.min_order_interval_ns
    ):
        raise CalibrationArtifactError(
            f"reservation violates minimum interval at line {line_number}"
        )

    depth = _journal_decimal(
        payload.get("declared_depth_bps"),
        "declared_depth_bps",
        line_number,
    )
    if _decimal_text(depth) not in activation.fixed_depths_bps:
        raise CalibrationArtifactError(
            f"reservation depth is not permitted at line {line_number}"
        )
    price = _journal_decimal(payload.get("price"), "price", line_number)
    quantity = _journal_decimal(
        payload.get("quantity"),
        "quantity",
        line_number,
    )
    reference_mid = _journal_decimal(
        payload.get("calibration_reference_mid"),
        "calibration_reference_mid",
        line_number,
    )
    side = payload.get("side")
    if (
        side not in {"BUY", "SELL"}
        or (side == "BUY" and price >= reference_mid)
        or (side == "SELL" and price <= reference_mid)
    ):
        raise CalibrationArtifactError(
            f"reservation side/reference is invalid at line {line_number}"
        )
    effective_depth = abs(
        math.log(float(price / reference_mid)) * 10_000.0
    )
    if not math.isfinite(effective_depth) or effective_depth + 1e-9 < float(
        depth
    ):
        raise CalibrationArtifactError(
            f"reservation price is inside its declared depth at line "
            f"{line_number}"
        )

    submitted_notional = _journal_int(
        payload,
        "submitted_notional_microu",
        line_number,
        minimum=1,
    )
    calculated_notional = int(
        (price * quantity * USDT_MICRO_SCALE).to_integral_value(
            rounding=ROUND_CEILING
        )
    )
    if submitted_notional != calculated_notional or not (
        activation.min_order_notional_microu
        <= submitted_notional
        <= activation.max_order_notional_microu
    ):
        raise CalibrationArtifactError(
            f"reservation notional is invalid at line {line_number}"
        )
    cumulative = _journal_int(
        payload,
        "cumulative_submitted_notional_microu",
        line_number,
        minimum=1,
    )
    if cumulative != replay.cumulative_notional_microu + submitted_notional:
        raise CalibrationArtifactError(
            f"reservation cumulative notional mismatch at line {line_number}"
        )
    permit_order_count = (
        reservation_seq - activation.starting_reserved_order_count
    )
    permit_cumulative = (
        cumulative
        - activation.starting_cumulative_submitted_notional_microu
    )
    if (
        _journal_int(
            payload,
            "permit_reservation_seq",
            line_number,
            minimum=1,
        )
        != permit_order_count
        or _journal_int(
            payload,
            "permit_cumulative_submitted_notional_microu",
            line_number,
            minimum=1,
        )
        != permit_cumulative
        or permit_order_count > activation.max_order_count
        or permit_cumulative
        > activation.max_cumulative_submitted_notional_microu
    ):
        raise CalibrationArtifactError(
            f"reservation exceeds signed permit quota at line {line_number}"
        )
    effective_loss_cap = _journal_int(
        payload,
        "effective_deployment_loss_cap_microu",
        line_number,
        minimum=1,
    )
    loss_before_send = _journal_int(
        payload,
        "loss_before_send_microu",
        line_number,
    )
    if (
        effective_loss_cap != replay.effective_loss_cap_microu
        or loss_before_send >= effective_loss_cap
    ):
        raise CalibrationArtifactError(
            f"reservation loss evidence is invalid at line {line_number}"
        )

    reservation = _CalibrationReservation(
        seq=seq,
        line_number=line_number,
        reservation_seq=reservation_seq,
        permit_reservation_seq=permit_order_count,
        client_oid=client_oid,
        permit_id=permit_id,
        permit_sha256=activation.permit_sha256,
        deployment_id=replay.deployment_id,
        calibration_config_sha256=replay.calibration_config_sha256,
        target_deployment_config_sha256=(
            replay.target_deployment_config_sha256
        ),
        strategy_policy_sha256=replay.strategy_policy_sha256,
        implementation_sha256=replay.implementation_sha256,
        reserved_at_exchange_ns=reserved_at_ns,
        symbol=replay.symbol,
        side=side,
        price=price,
        quantity=quantity,
        declared_depth_bps=depth,
        calibration_reference_mid=reference_mid,
        reduce_only=payload["reduce_only"],
        submitted_notional_microu=submitted_notional,
        cumulative_submitted_notional_microu=cumulative,
        permit_cumulative_submitted_notional_microu=(
            permit_cumulative
        ),
    )
    replay.reservations[client_oid] = reservation
    replay.send_ids.add(client_oid)
    replay.reserved_order_count = reservation_seq
    replay.cumulative_notional_microu = cumulative
    replay.last_reserved_exchange_ns = reserved_at_ns
