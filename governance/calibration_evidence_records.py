"""Validation of RPI exposure, order-snapshot, and execution journal records."""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

from alpha.rpi_intensity import RPIExposureBin
from governance.calibration_artifact_parsing import (
    _fill_count,
    _finite_number,
    _nonnegative_int,
    _numbers_match,
    _optional_finite_number,
    _positive_int,
    _validated_sha256,
    _validated_symbol,
)
from governance.calibration_artifact_types import (
    EXPECTED_DATA_SOURCE,
    EXPECTED_FORMULA_VERSION,
    EXPECTED_STRATEGY,
    EXPECTED_UNITS_VERSION,
    MAX_SAMPLE_APPEND_LAG_SECONDS,
    SAMPLE_SCHEMA,
    CalibrationArtifactError,
    _CALIBRATION_INTENT_KEYS,
    _CLIENT_OID_RE,
    _EXECUTION_KEYS,
    _EXECUTION_STATUSES,
    _LEGACY_INTENT_KEYS,
    _ORDER_SNAPSHOT_REQUIRED_KEYS,
    _SAMPLE_KEYS,
    _TERMINAL_STATUSES,
    _EvidenceRecord,
    _ExecutionEvidence,
    _OrderSnapshotEvidence,
    _ValidatedSample,
)


def _validated_sample(
    record: Mapping[str, Any],
    *,
    seq: int,
    line_number: int,
    record_at_utc: str,
    record_at_epoch: float,
    seen_client_oids: set[str],
) -> _ValidatedSample:
    payload = record["payload"]
    if not isinstance(payload, dict) or set(payload) != _SAMPLE_KEYS:
        raise CalibrationArtifactError(
            f"RPI exposure payload keys are invalid at line {line_number}"
        )

    expected_fields = {
        "schema": SAMPLE_SCHEMA,
        "strategy": EXPECTED_STRATEGY,
        "data_source": EXPECTED_DATA_SOURCE,
        "units_version": EXPECTED_UNITS_VERSION,
        "formula_version": EXPECTED_FORMULA_VERSION,
    }
    for field, expected in expected_fields.items():
        if payload.get(field) != expected:
            raise CalibrationArtifactError(
                f"RPI exposure {field} must exactly equal "
                f"{expected!r} at line {line_number}"
            )
    sample_symbol = _validated_symbol(payload.get("symbol"))

    client_oid = payload.get("client_oid")
    if not isinstance(client_oid, str) or not _CLIENT_OID_RE.fullmatch(
        client_oid
    ):
        raise CalibrationArtifactError(
            f"invalid client_oid at line {line_number}"
        )
    if client_oid in seen_client_oids:
        raise CalibrationArtifactError(
            f"duplicate client_oid {client_oid!r} at line {line_number}"
        )
    seen_client_oids.add(client_oid)
    exchange_oid = payload.get("exchange_oid")
    if (
        not isinstance(exchange_oid, str)
        or not exchange_oid
        or len(exchange_oid) > 128
    ):
        raise CalibrationArtifactError(
            f"invalid exchange_oid at line {line_number}"
        )

    terminal_status = payload.get("terminal_status")
    if terminal_status not in _TERMINAL_STATUSES:
        raise CalibrationArtifactError(
            f"invalid terminal_status at line {line_number}"
        )

    side = payload.get("side")
    if side not in {"BUY", "SELL"}:
        raise CalibrationArtifactError(
            f"invalid RPI exposure side at line {line_number}"
        )
    price = _finite_number(
        payload.get("price"),
        "price",
        line_number,
        positive=True,
    )
    quantity = _finite_number(
        payload.get("quantity"),
        "quantity",
        line_number,
        positive=True,
    )
    ack_time = _finite_number(
        payload.get("ack_time"),
        "ack_time",
        line_number,
    )
    ack_monotonic = _finite_number(
        payload.get("ack_monotonic"),
        "ack_monotonic",
        line_number,
    )
    terminal_time = _finite_number(
        payload.get("terminal_time"),
        "terminal_time",
        line_number,
    )
    terminal_monotonic = _finite_number(
        payload.get("terminal_monotonic"),
        "terminal_monotonic",
        line_number,
    )
    deployment_id = payload.get("deployment_id")
    if (
        not isinstance(deployment_id, str)
        or not deployment_id.strip()
        or len(deployment_id) > 128
    ):
        raise CalibrationArtifactError(
            f"deployment_id is invalid at line {line_number}"
        )
    strategy_policy_sha256 = _validated_sha256(
        payload.get("strategy_policy_sha256"),
        "strategy_policy_sha256",
        line_number,
    )
    implementation_sha256 = _validated_sha256(
        payload.get("implementation_sha256"),
        "implementation_sha256",
        line_number,
    )
    fill_count = _fill_count(payload.get("fill_count"), line_number)
    censored = payload.get("censored")
    if not isinstance(censored, bool):
        raise CalibrationArtifactError(
            f"censored must be a boolean at line {line_number}"
        )
    censor_reason = payload.get("censor_reason")
    if not isinstance(censor_reason, str):
        raise CalibrationArtifactError(
            f"censor_reason must be a string at line {line_number}"
        )
    if censored != bool(censor_reason.strip()):
        raise CalibrationArtifactError(
            f"censored and censor_reason disagree at line {line_number}"
        )

    raw_bins = payload.get("exposure_bins")
    if not isinstance(raw_bins, list):
        raise CalibrationArtifactError(
            f"exposure_bins must be a list at line {line_number}"
        )
    exposure_bins = []
    for raw_bin in raw_bins:
        if not isinstance(raw_bin, dict) or set(raw_bin) != {
            "depth_bps",
            "exposure_seconds",
            "fill_count",
            "sample_count",
        }:
            raise CalibrationArtifactError(
                f"exposure_bins entry is invalid at line {line_number}"
            )
        exposure_bins.append(
            RPIExposureBin(
                depth_bps=_finite_number(
                    raw_bin.get("depth_bps"),
                    "exposure_bins.depth_bps",
                    line_number,
                ),
                exposure_seconds=_finite_number(
                    raw_bin.get("exposure_seconds"),
                    "exposure_bins.exposure_seconds",
                    line_number,
                    positive=True,
                ),
                fill_count=_fill_count(
                    raw_bin.get("fill_count"),
                    line_number,
                ),
                sample_count=_positive_int(
                    raw_bin.get("sample_count"),
                    "exposure_bins.sample_count",
                    line_number,
                ),
            )
        )

    if censored:
        if exposure_bins:
            raise CalibrationArtifactError(
                f"censored sample must not publish exposure_bins at line "
                f"{line_number}"
            )
    else:
        if not exposure_bins:
            raise CalibrationArtifactError(
                f"uncensored sample requires exposure_bins at line "
                f"{line_number}"
            )
        if min(
            ack_time,
            ack_monotonic,
            terminal_time,
            terminal_monotonic,
        ) <= 0.0:
            raise CalibrationArtifactError(
                f"uncensored sample times must be positive at line "
                f"{line_number}"
            )
        if terminal_monotonic <= ack_monotonic:
            raise CalibrationArtifactError(
                f"terminal_monotonic must follow ack_monotonic at line "
                f"{line_number}"
            )
        if terminal_time < ack_time:
            raise CalibrationArtifactError(
                f"terminal_time must not precede ack_time at line "
                f"{line_number}"
            )
        append_lag = record_at_epoch - terminal_time
        if (
            append_lag < -0.01
            or append_lag > MAX_SAMPLE_APPEND_LAG_SECONDS
        ):
            raise CalibrationArtifactError(
                "RPI sample journal timestamp is not contemporaneous with "
                f"terminal_time at line {line_number}"
            )
        if sum(item.fill_count for item in exposure_bins) != fill_count:
            raise CalibrationArtifactError(
                f"exposure_bins fill_count mismatch at line {line_number}"
            )
        try:
            exposure_duration = math.fsum(
                item.exposure_seconds for item in exposure_bins
            )
        except (OverflowError, ValueError) as exc:
            raise CalibrationArtifactError(
                f"exposure duration is invalid at line {line_number}"
            ) from exc
        if not _numbers_match(
            exposure_duration,
            terminal_monotonic - ack_monotonic,
        ):
            raise CalibrationArtifactError(
                "exposure_bins duration does not match the acknowledged "
                f"lifetime at line {line_number}"
            )

    return _ValidatedSample(
        seq=seq,
        line_number=line_number,
        record_at_utc=record_at_utc,
        symbol=sample_symbol,
        client_oid=client_oid,
        exchange_oid=exchange_oid,
        terminal_status=terminal_status,
        side=side,
        price=price,
        quantity=quantity,
        ack_time=ack_time,
        ack_monotonic=ack_monotonic,
        terminal_time=terminal_time,
        terminal_monotonic=terminal_monotonic,
        deployment_id=deployment_id.strip(),
        strategy_policy_sha256=strategy_policy_sha256,
        implementation_sha256=implementation_sha256,
        reported_fill_count=fill_count,
        censored=censored,
        censor_reason=censor_reason.strip(),
        exposure_bins=tuple(exposure_bins),
    )


def _validated_order_snapshot(
    record: _EvidenceRecord,
    *,
    client_oid: str,
    symbol: str,
) -> _OrderSnapshotEvidence:
    payload = record.payload
    payload_keys = set(payload)
    if (
        not _ORDER_SNAPSHOT_REQUIRED_KEYS.issubset(payload_keys)
        or payload_keys - _ORDER_SNAPSHOT_REQUIRED_KEYS - {"extra"}
    ):
        raise CalibrationArtifactError(
            "order_snapshot payload keys are invalid for "
            f"{client_oid!r} at line {record.line_number}"
        )
    if payload.get("client_oid") != client_oid:
        raise CalibrationArtifactError(
            f"order_snapshot client_oid mismatch at line {record.line_number}"
        )

    intent = payload.get("intent")
    intent_keys = (
        frozenset(intent) if isinstance(intent, dict) else frozenset()
    )
    if not isinstance(intent, dict) or intent_keys not in {
        _LEGACY_INTENT_KEYS,
        _LEGACY_INTENT_KEYS | _CALIBRATION_INTENT_KEYS,
    }:
        raise CalibrationArtifactError(
            f"order_snapshot intent is invalid for {client_oid!r} at line "
            f"{record.line_number}"
        )
    expected_identity = {
        "strategy_id": EXPECTED_STRATEGY,
        "symbol": symbol,
        "order_type": "LIMIT",
        "time_in_force": "RPI",
        "is_post_only": True,
        "policy": "PASSIVE",
    }
    for field, expected in expected_identity.items():
        if intent.get(field) != expected:
            raise CalibrationArtifactError(
                f"order_snapshot {field} must exactly equal {expected!r} "
                f"for {client_oid!r} at line {record.line_number}"
            )

    side = intent.get("side")
    if side not in {"BUY", "SELL"}:
        raise CalibrationArtifactError(
            f"order_snapshot side is invalid for {client_oid!r} at line "
            f"{record.line_number}"
        )
    intent_price = _finite_number(
        intent.get("price"),
        "order_snapshot intent.price",
        record.line_number,
        positive=True,
    )
    intent_volume = _finite_number(
        intent.get("volume"),
        "order_snapshot intent.volume",
        record.line_number,
        positive=True,
    )
    reduce_only = intent.get("reduce_only")
    if not isinstance(reduce_only, bool):
        raise CalibrationArtifactError(
            f"order_snapshot reduce_only must be boolean at line "
            f"{record.line_number}"
        )
    tag = intent.get("tag")
    if not isinstance(tag, str):
        raise CalibrationArtifactError(
            f"order_snapshot tag must be a string at line "
            f"{record.line_number}"
        )
    calibration_permit_id = intent.get("calibration_permit_id", "")
    if (
        not isinstance(calibration_permit_id, str)
        or len(calibration_permit_id) > 128
    ):
        raise CalibrationArtifactError(
            "order_snapshot calibration_permit_id must be a string no longer "
            f"than 128 characters at line {record.line_number}"
        )
    calibration_depth_bps = _optional_finite_number(
        intent.get("calibration_depth_bps"),
        "order_snapshot intent.calibration_depth_bps",
        record.line_number,
    )
    calibration_reference_mid = _optional_finite_number(
        intent.get("calibration_reference_mid"),
        "order_snapshot intent.calibration_reference_mid",
        record.line_number,
    )
    if (
        calibration_depth_bps is not None
        and calibration_depth_bps <= 0.0
    ):
        raise CalibrationArtifactError(
            "order_snapshot intent.calibration_depth_bps must be positive at "
            f"line {record.line_number}"
        )
    if (
        calibration_reference_mid is not None
        and calibration_reference_mid <= 0.0
    ):
        raise CalibrationArtifactError(
            "order_snapshot intent.calibration_reference_mid must be positive "
            f"at line {record.line_number}"
        )

    status = payload.get("status")
    if not isinstance(status, str) or not status:
        raise CalibrationArtifactError(
            f"order_snapshot status is invalid for {client_oid!r} at line "
            f"{record.line_number}"
        )
    source = payload.get("source")
    if not isinstance(source, str) or not source:
        raise CalibrationArtifactError(
            f"order_snapshot source is invalid for {client_oid!r} at line "
            f"{record.line_number}"
        )
    exchange_oid = payload.get("exchange_oid")
    if not isinstance(exchange_oid, str):
        raise CalibrationArtifactError(
            f"order_snapshot exchange_oid must be a string at line "
            f"{record.line_number}"
        )
    filled_volume = _finite_number(
        payload.get("filled_volume"),
        "order_snapshot filled_volume",
        record.line_number,
    )
    avg_price = _finite_number(
        payload.get("avg_price"),
        "order_snapshot avg_price",
        record.line_number,
    )
    cumulative_cost = _finite_number(
        payload.get("cumulative_cost"),
        "order_snapshot cumulative_cost",
        record.line_number,
    )
    created_at = _finite_number(
        payload.get("created_at"),
        "order_snapshot created_at",
        record.line_number,
    )
    updated_at = _finite_number(
        payload.get("updated_at"),
        "order_snapshot updated_at",
        record.line_number,
    )
    created_monotonic = _finite_number(
        payload.get("created_monotonic"),
        "order_snapshot created_monotonic",
        record.line_number,
    )
    updated_monotonic = _finite_number(
        payload.get("updated_monotonic"),
        "order_snapshot updated_monotonic",
        record.line_number,
    )
    recovered_from_journal = payload.get("recovered_from_journal")
    if not isinstance(recovered_from_journal, bool):
        raise CalibrationArtifactError(
            "order_snapshot recovered_from_journal must be boolean at line "
            f"{record.line_number}"
        )
    if created_monotonic <= 0.0 or updated_monotonic < created_monotonic:
        raise CalibrationArtifactError(
            f"order_snapshot monotonic times are invalid at line "
            f"{record.line_number}"
        )
    _nonnegative_int(
        payload.get("last_update_seq"),
        "order_snapshot last_update_seq",
        record.line_number,
    )
    if not isinstance(payload.get("error_msg"), str):
        raise CalibrationArtifactError(
            f"order_snapshot error_msg must be a string at line "
            f"{record.line_number}"
        )
    last_exchange_status = payload.get("last_exchange_status")
    if not isinstance(last_exchange_status, str):
        raise CalibrationArtifactError(
            f"order_snapshot last_exchange_status must be a string at line "
            f"{record.line_number}"
        )
    last_exchange_update_time = _finite_number(
        payload.get("last_exchange_update_time"),
        "order_snapshot last_exchange_update_time",
        record.line_number,
    )
    if filled_volume > intent_volume and not _numbers_match(
        filled_volume,
        intent_volume,
    ):
        raise CalibrationArtifactError(
            f"order_snapshot filled_volume exceeds intent volume for "
            f"{client_oid!r} at line {record.line_number}"
        )

    if source == "exchange_update":
        extra = payload.get("extra")
        if not isinstance(extra, dict):
            raise CalibrationArtifactError(
                f"exchange order_snapshot lacks extra exchange evidence for "
                f"{client_oid!r} at line {record.line_number}"
            )
        exchange_status = extra.get("exchange_status")
        if not isinstance(exchange_status, str) or not exchange_status:
            raise CalibrationArtifactError(
                f"exchange order_snapshot status evidence is invalid for "
                f"{client_oid!r} at line {record.line_number}"
            )
        reported_cumulative = _finite_number(
            extra.get("cum_filled_qty"),
            "order_snapshot extra.cum_filled_qty",
            record.line_number,
        )
        _nonnegative_int(
            extra.get("seq"),
            "order_snapshot extra.seq",
            record.line_number,
        )
        if last_exchange_status != exchange_status:
            raise CalibrationArtifactError(
                f"order_snapshot exchange status mismatch for "
                f"{client_oid!r} at line {record.line_number}"
            )
        if not _numbers_match(reported_cumulative, filled_volume):
            raise CalibrationArtifactError(
                f"order_snapshot cumulative fill mismatch for "
                f"{client_oid!r} at line {record.line_number}"
            )
        if not exchange_oid or last_exchange_update_time <= 0.0:
            raise CalibrationArtifactError(
                f"exchange order_snapshot lacks true exchange identity/time "
                f"for {client_oid!r} at line {record.line_number}"
            )

    return _OrderSnapshotEvidence(
        seq=record.seq,
        line_number=record.line_number,
        status=status,
        source=source,
        exchange_oid=exchange_oid,
        price=intent_price,
        filled_volume=filled_volume,
        avg_price=avg_price,
        cumulative_cost=cumulative_cost,
        intent_volume=intent_volume,
        side=side,
        reduce_only=reduce_only,
        tag=tag,
        created_at=created_at,
        updated_at=updated_at,
        created_monotonic=created_monotonic,
        updated_monotonic=updated_monotonic,
        recovered_from_journal=recovered_from_journal,
        last_exchange_status=last_exchange_status,
        last_exchange_update_time=last_exchange_update_time,
        calibration_permit_id=calibration_permit_id,
        calibration_depth_bps=calibration_depth_bps,
        calibration_reference_mid=calibration_reference_mid,
    )


def _validated_execution(
    record: _EvidenceRecord,
    *,
    client_oid: str,
    symbol: str,
) -> _ExecutionEvidence:
    payload = record.payload
    if set(payload) != _EXECUTION_KEYS:
        raise CalibrationArtifactError(
            f"execution_record payload keys are invalid for {client_oid!r} "
            f"at line {record.line_number}"
        )
    expected_identity = {
        "client_oid": client_oid,
        "strategy_id": EXPECTED_STRATEGY,
        "symbol": symbol,
        "venue": "BINANCE",
    }
    for field, expected in expected_identity.items():
        if payload.get(field) != expected:
            raise CalibrationArtifactError(
                f"execution_record {field} must exactly equal {expected!r} "
                f"for {client_oid!r} at line {record.line_number}"
            )

    exchange_oid = payload.get("exchange_oid")
    if not isinstance(exchange_oid, str) or not exchange_oid:
        raise CalibrationArtifactError(
            f"execution_record exchange_oid is invalid for {client_oid!r} "
            f"at line {record.line_number}"
        )
    side = payload.get("side")
    if side not in {"BUY", "SELL"}:
        raise CalibrationArtifactError(
            f"execution_record side is invalid for {client_oid!r} at line "
            f"{record.line_number}"
        )
    fill_qty = _finite_number(
        payload.get("fill_qty"),
        "execution_record fill_qty",
        record.line_number,
        positive=True,
    )
    fill_price = _finite_number(
        payload.get("fill_price"),
        "execution_record fill_price",
        record.line_number,
        positive=True,
    )
    cumulative_qty = _finite_number(
        payload.get("cum_filled_qty"),
        "execution_record cum_filled_qty",
        record.line_number,
        positive=True,
    )
    exchange_time = _finite_number(
        payload.get("exchange_time"),
        "execution_record exchange_time",
        record.line_number,
        positive=True,
    )
    exchange_status = payload.get("exchange_status")
    if exchange_status not in _EXECUTION_STATUSES:
        raise CalibrationArtifactError(
            f"execution_record exchange_status is invalid for "
            f"{client_oid!r} at line {record.line_number}"
        )
    trade_id = _nonnegative_int(
        payload.get("trade_id"),
        "execution_record trade_id",
        record.line_number,
    )
    execution_id = payload.get("execution_id")
    expected_execution_id = f"BINANCE:{symbol}:{trade_id}"
    if execution_id != expected_execution_id:
        raise CalibrationArtifactError(
            f"execution_record execution_id must exactly equal "
            f"{expected_execution_id!r} at line {record.line_number}"
        )
    if payload.get("is_maker") is not True:
        raise CalibrationArtifactError(
            f"RPI execution_record must be maker=true for {client_oid!r} "
            f"at line {record.line_number}"
        )
    for field in ("commission", "booked_fee", "realized_pnl"):
        _optional_finite_number(
            payload.get(field),
            f"execution_record {field}",
            record.line_number,
        )
    if not isinstance(payload.get("commission_asset"), str):
        raise CalibrationArtifactError(
            f"execution_record commission_asset must be a string at line "
            f"{record.line_number}"
        )
    if not isinstance(payload.get("pre_status"), str) or not payload.get(
        "pre_status"
    ):
        raise CalibrationArtifactError(
            f"execution_record pre_status is invalid at line "
            f"{record.line_number}"
        )

    return _ExecutionEvidence(
        seq=record.seq,
        line_number=record.line_number,
        execution_id=execution_id,
        exchange_oid=exchange_oid,
        side=side,
        fill_qty=fill_qty,
        fill_price=fill_price,
        cumulative_qty=cumulative_qty,
        exchange_status=exchange_status,
        exchange_time=exchange_time,
        trade_id=trade_id,
    )


def _is_true_exchange_snapshot(
    snapshot: _OrderSnapshotEvidence,
    exchange_status: str,
) -> bool:
    return (
        snapshot.source == "exchange_update"
        and snapshot.last_exchange_status == exchange_status
        and bool(snapshot.exchange_oid)
        and snapshot.last_exchange_update_time > 0.0
    )


def _is_rest_ack_snapshot(snapshot: _OrderSnapshotEvidence) -> bool:
    return (
        snapshot.status == "PENDING_ACK"
        and snapshot.source == "rest_ack"
        and bool(snapshot.exchange_oid)
        and snapshot.updated_monotonic > 0.0
        and not snapshot.recovered_from_journal
    )
