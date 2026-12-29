"""Cross-record correlation of RPI exposure samples with lifecycle evidence."""

from __future__ import annotations

from collections.abc import Sequence

from alpha.rpi_intensity import RPIExposureBin
from governance.calibration_artifact_parsing import _numbers_match
from governance.calibration_artifact_types import (
    CalibrationArtifactError,
    _EXCHANGE_STATUS_BY_TERMINAL_STATUS,
    _CalibrationReservation,
    _EvidenceRecord,
    _ValidatedSample,
)
from governance.calibration_evidence_records import (
    _is_rest_ack_snapshot,
    _is_true_exchange_snapshot,
    _validated_execution,
    _validated_order_snapshot,
)


def _correlate_sample_evidence(
    sample: _ValidatedSample,
    *,
    symbol: str,
    order_records: Sequence[_EvidenceRecord],
    execution_records: Sequence[_EvidenceRecord],
    reservation: _CalibrationReservation | None = None,
) -> tuple[RPIExposureBin, ...]:
    client_oid = sample.client_oid
    if reservation is not None:
        if (
            reservation.client_oid != client_oid
            or reservation.symbol != symbol
            or reservation.seq >= sample.seq
        ):
            raise CalibrationArtifactError(
                f"RPI sample lacks a unique prior send reservation for "
                f"{client_oid!r} at line {sample.line_number}"
            )
        if (
            sample.deployment_id != reservation.deployment_id
            or sample.strategy_policy_sha256
            != reservation.strategy_policy_sha256
            or sample.implementation_sha256
            != reservation.implementation_sha256
        ):
            raise CalibrationArtifactError(
                f"RPI sample reservation identity mismatch for "
                f"{client_oid!r} at line {sample.line_number}"
            )
    if not order_records:
        raise CalibrationArtifactError(
            f"no order lifecycle evidence for {client_oid!r} before RPI "
            f"sample at line {sample.line_number}"
        )
    if any(record.seq > sample.seq for record in order_records):
        raise CalibrationArtifactError(
            f"order lifecycle evidence must precede RPI sample for "
            f"{client_oid!r} at line {sample.line_number}"
        )
    if any(record.seq > sample.seq for record in execution_records):
        raise CalibrationArtifactError(
            f"execution evidence must precede RPI sample for {client_oid!r} "
            f"at line {sample.line_number}"
        )

    snapshots = tuple(
        _validated_order_snapshot(
            record,
            client_oid=client_oid,
            symbol=symbol,
        )
        for record in sorted(order_records, key=lambda item: item.seq)
    )
    if reservation is not None:
        if reservation.seq >= snapshots[0].seq:
            raise CalibrationArtifactError(
                f"send reservation must precede the order lifecycle for "
                f"{client_oid!r}"
            )
        for snapshot in snapshots:
            if (
                snapshot.calibration_permit_id != reservation.permit_id
                or snapshot.calibration_depth_bps is None
                or snapshot.calibration_reference_mid is None
                or snapshot.side != reservation.side
                or snapshot.reduce_only != reservation.reduce_only
                or snapshot.tag != "rpi_calibration_canary"
                or not _numbers_match(
                    snapshot.price,
                    float(reservation.price),
                )
                or not _numbers_match(
                    snapshot.intent_volume,
                    float(reservation.quantity),
                )
                or not _numbers_match(
                    snapshot.calibration_depth_bps,
                    float(reservation.declared_depth_bps),
                )
                or not _numbers_match(
                    snapshot.calibration_reference_mid,
                    float(reservation.calibration_reference_mid),
                )
            ):
                raise CalibrationArtifactError(
                    f"order lifecycle differs from its send reservation for "
                    f"{client_oid!r} at line {snapshot.line_number}"
                )
    rest_acknowledgements = tuple(
        snapshot for snapshot in snapshots if _is_rest_ack_snapshot(snapshot)
    )
    if len(rest_acknowledgements) != 1:
        raise CalibrationArtifactError(
            f"expected exactly one true REST PENDING_ACK snapshot for "
            f"{client_oid!r} before RPI sample at line {sample.line_number}"
        )
    rest_ack = rest_acknowledgements[0]

    expected_terminal_exchange_status = (
        _EXCHANGE_STATUS_BY_TERMINAL_STATUS.get(sample.terminal_status)
    )
    if expected_terminal_exchange_status is None:
        raise CalibrationArtifactError(
            f"terminal status {sample.terminal_status!r} has no exchange "
            f"terminal evidence for {client_oid!r}"
        )
    terminal_candidates = tuple(
        snapshot
        for snapshot in snapshots
        if snapshot.status == sample.terminal_status
        and _is_true_exchange_snapshot(
            snapshot,
            expected_terminal_exchange_status,
        )
    )
    if not terminal_candidates:
        raise CalibrationArtifactError(
            f"missing matching terminal order_snapshot for {client_oid!r}: "
            f"expected {sample.terminal_status}"
        )
    terminal = terminal_candidates[-1]
    if snapshots[-1].seq != terminal.seq:
        raise CalibrationArtifactError(
            f"terminal order_snapshot is not the last lifecycle state before "
            f"the RPI sample for {client_oid!r}"
        )
    if rest_ack.seq > terminal.seq:
        raise CalibrationArtifactError(
            f"exchange acknowledgement occurs after terminal snapshot for "
            f"{client_oid!r}"
        )

    exchange_oids = {
        snapshot.exchange_oid
        for snapshot in snapshots
        if snapshot.exchange_oid
    }
    if len(exchange_oids) != 1:
        raise CalibrationArtifactError(
            f"order lifecycle exchange_oid is inconsistent for {client_oid!r}"
        )
    sides = {snapshot.side for snapshot in snapshots}
    prices = {snapshot.price for snapshot in snapshots}
    intent_volumes = {snapshot.intent_volume for snapshot in snapshots}
    calibration_permit_ids = {
        snapshot.calibration_permit_id for snapshot in snapshots
    }
    calibration_depths = {
        snapshot.calibration_depth_bps for snapshot in snapshots
    }
    calibration_reference_mids = {
        snapshot.calibration_reference_mid for snapshot in snapshots
    }
    if (
        len(sides) != 1
        or len(prices) != 1
        or len(intent_volumes) != 1
        or len(calibration_permit_ids) != 1
        or len(calibration_depths) != 1
        or len(calibration_reference_mids) != 1
    ):
        raise CalibrationArtifactError(
            f"order lifecycle intent changed for {client_oid!r}"
        )
    previous_filled_volume = 0.0
    for snapshot in snapshots:
        if snapshot.filled_volume + 1e-9 < previous_filled_volume:
            raise CalibrationArtifactError(
                f"order_snapshot filled volume moved backwards for "
                f"{client_oid!r} at line {snapshot.line_number}"
            )
        previous_filled_volume = max(
            previous_filled_volume,
            snapshot.filled_volume,
        )

    executions = tuple(
        _validated_execution(
            record,
            client_oid=client_oid,
            symbol=symbol,
        )
        for record in sorted(execution_records, key=lambda item: item.seq)
    )
    if any(execution.seq <= snapshots[0].seq for execution in executions):
        raise CalibrationArtifactError(
            f"execution evidence precedes order intent lifecycle for "
            f"{client_oid!r}"
        )
    if any(execution.seq > terminal.seq for execution in executions):
        raise CalibrationArtifactError(
            f"execution evidence occurs after terminal snapshot for "
            f"{client_oid!r}"
        )
    if len({execution.execution_id for execution in executions}) != len(
        executions
    ):
        raise CalibrationArtifactError(
            f"duplicate execution_id evidence for {client_oid!r}"
        )

    expected_exchange_oid = next(iter(exchange_oids))
    expected_side = next(iter(sides))
    if sample.exchange_oid != expected_exchange_oid:
        raise CalibrationArtifactError(
            f"RPI sample exchange_oid mismatch for {client_oid!r}"
        )
    if sample.side != expected_side:
        raise CalibrationArtifactError(
            f"RPI sample side mismatch for {client_oid!r}"
        )
    if not _numbers_match(sample.price, rest_ack.price):
        raise CalibrationArtifactError(
            f"RPI sample price mismatch for {client_oid!r}"
        )
    if not _numbers_match(sample.quantity, rest_ack.intent_volume):
        raise CalibrationArtifactError(
            f"RPI sample quantity mismatch for {client_oid!r}"
        )
    if not sample.censored:
        if any(snapshot.recovered_from_journal for snapshot in snapshots):
            raise CalibrationArtifactError(
                f"uncensored RPI sample crosses a process recovery for "
                f"{client_oid!r}"
            )
        if not _numbers_match(
            sample.ack_monotonic,
            rest_ack.updated_monotonic,
        ):
            raise CalibrationArtifactError(
                f"RPI sample ACK monotonic mismatch for {client_oid!r}"
            )
        if not _numbers_match(sample.ack_time, rest_ack.updated_at):
            raise CalibrationArtifactError(
                f"RPI sample ACK time mismatch for {client_oid!r}"
            )
        if not _numbers_match(
            sample.terminal_monotonic,
            terminal.updated_monotonic,
        ):
            raise CalibrationArtifactError(
                f"RPI sample terminal monotonic mismatch for {client_oid!r}"
            )
        if not _numbers_match(sample.terminal_time, terminal.updated_at):
            raise CalibrationArtifactError(
                f"RPI sample terminal time mismatch for {client_oid!r}"
            )
    running_qty = 0.0
    running_cost = 0.0
    previous_exchange_time = 0.0
    for execution in executions:
        if execution.exchange_oid != expected_exchange_oid:
            raise CalibrationArtifactError(
                f"execution_record exchange_oid mismatch for {client_oid!r} "
                f"at line {execution.line_number}"
            )
        if execution.side != expected_side:
            raise CalibrationArtifactError(
                f"execution_record side mismatch for {client_oid!r} at line "
                f"{execution.line_number}"
            )
        if execution.exchange_time + 1e-9 < previous_exchange_time:
            raise CalibrationArtifactError(
                f"execution exchange time moved backwards for {client_oid!r} "
                f"at line {execution.line_number}"
            )
        running_qty += execution.fill_qty
        running_cost += execution.fill_qty * execution.fill_price
        if not _numbers_match(running_qty, execution.cumulative_qty):
            raise CalibrationArtifactError(
                f"execution cumulative quantity mismatch for {client_oid!r} "
                f"at line {execution.line_number}"
            )
        previous_exchange_time = execution.exchange_time

    if (
        not sample.censored
        and sample.reported_fill_count != len(executions)
    ):
        raise CalibrationArtifactError(
            f"RPI sample fill_count mismatch for {client_oid!r}: "
            f"sample={sample.reported_fill_count}, "
            f"execution_records={len(executions)}"
        )
    if not _numbers_match(running_qty, terminal.filled_volume):
        raise CalibrationArtifactError(
            f"terminal filled_volume does not match execution records for "
            f"{client_oid!r}"
        )
    if not _numbers_match(running_cost, terminal.cumulative_cost):
        raise CalibrationArtifactError(
            f"terminal cumulative_cost does not match execution records for "
            f"{client_oid!r}"
        )
    expected_avg_price = running_cost / running_qty if running_qty else 0.0
    if not _numbers_match(expected_avg_price, terminal.avg_price):
        raise CalibrationArtifactError(
            f"terminal avg_price does not match execution records for "
            f"{client_oid!r}"
        )
    if sample.terminal_status == "FILLED":
        intent_volume = next(iter(intent_volumes))
        if not executions or not _numbers_match(running_qty, intent_volume):
            raise CalibrationArtifactError(
                f"FILLED terminal evidence is incomplete for {client_oid!r}"
            )
        if executions[-1].exchange_status != "FILLED":
            raise CalibrationArtifactError(
                f"FILLED terminal lacks a final FILLED execution for "
                f"{client_oid!r}"
            )

    for snapshot in snapshots:
        executed_before_snapshot = sum(
            execution.fill_qty
            for execution in executions
            if execution.seq < snapshot.seq
        )
        if not _numbers_match(
            executed_before_snapshot,
            snapshot.filled_volume,
        ):
            raise CalibrationArtifactError(
                f"order_snapshot fill state does not match prior executions "
                f"for {client_oid!r} at line {snapshot.line_number}"
            )

    return () if sample.censored else sample.exposure_bins
