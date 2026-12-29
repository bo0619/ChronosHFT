"""Journal fencing and full-stream validation for RPI calibration artifacts."""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from alpha.rpi_intensity import RPIExposureBin
from governance.calibration_artifact_parsing import (
    _canonical_json,
    _parse_record,
    _positive_int,
    _resolved_config_path,
    _validated_journal_timestamp,
    _validated_symbol,
)
from governance.calibration_artifact_types import (
    CALIBRATION_KINDS,
    JOURNAL_RECORD_VERSION,
    SAMPLE_KIND,
    CalibrationArtifactError,
    RPIJournalValidationSummary,
    _SHA256_RE,
    _EvidenceRecord,
    _ValidatedSample,
)
from governance.calibration_evidence_correlation import (
    _correlate_sample_evidence,
)
from governance.calibration_evidence_records import _validated_sample
from governance.calibration_journal_replay import _CalibrationJournalReplay


@contextmanager
def authorized_journal_fence(
    journal_path: Path,
    *,
    calibration_config: Mapping[str, Any] | None,
    calibration_config_path: str | Path | None,
) -> Iterator[None]:
    """Prove the live OMS writer is absent while authorized evidence is read."""
    if calibration_config is None:
        yield
        return
    if calibration_config_path is None:
        raise CalibrationArtifactError(
            "authorized journal validation requires the exact calibration "
            "config path before acquiring its writer fence"
        )
    oms_config = calibration_config.get("oms")
    if not isinstance(oms_config, Mapping):
        raise CalibrationArtifactError(
            "authorized calibration config oms section is required"
        )
    base_dir = Path(calibration_config_path).resolve().parent
    configured_journal = _resolved_config_path(
        base_dir,
        oms_config.get("journal_path"),
        "calibration config oms.journal_path",
    )
    if configured_journal != journal_path:
        raise CalibrationArtifactError(
            "authorized journal path does not match calibration config "
            "oms.journal_path"
        )
    fence_config = oms_config.get("single_writer_fence")
    if (
        not isinstance(fence_config, Mapping)
        or fence_config.get("enabled") is not True
    ):
        raise CalibrationArtifactError(
            "authorized calibration journal requires an enabled OMS "
            "single-writer fence"
        )
    fence_path = _resolved_config_path(
        base_dir,
        fence_config.get("path"),
        "calibration config oms.single_writer_fence.path",
    )
    expected_fence_path = Path(f"{journal_path}.lock").resolve()
    if fence_path != expected_fence_path:
        raise CalibrationArtifactError(
            "authorized calibration journal fence must resolve to "
            "journal_path + '.lock'"
        )
    if not fence_path.is_file():
        raise CalibrationArtifactError(
            "authorized calibration journal writer fence file is missing; "
            "the journal is not eligible for artifact construction"
        )

    from infrastructure.single_writer_fence import (
        SingleWriterFence,
        SingleWriterFenceError,
    )

    fence = SingleWriterFence(
        str(fence_path),
        owner_metadata={
            "component": "rpi_calibration_artifact_validator",
            "journal_path": str(journal_path),
        },
    )
    try:
        fence.acquire()
    except SingleWriterFenceError as exc:
        raise CalibrationArtifactError(
            "authorized calibration journal is still owned by an OMS "
            "writer; stop the calibration runtime cleanly before building "
            "or validating its artifact"
        ) from exc
    try:
        yield
    finally:
        try:
            fence.release()
        except OSError as exc:
            raise CalibrationArtifactError(
                "could not release calibration journal validation fence"
            ) from exc


def validate_rpi_calibration_journal_unlocked(
    journal_path: str | Path,
    *,
    symbol: str,
    calibration_config: Mapping[str, Any] | None = None,
    target_deployment_config: Mapping[str, Any] | None = None,
    calibration_config_path: str | Path | None = None,
    target_deployment_config_path: str | Path | None = None,
) -> RPIJournalValidationSummary:
    """Validate the full journal file and return source-evidence facts.

    Passing both deployment configs enables the authorization replay required
    by the live artifact and source-evidence paths. Calls without configs are
    retained only for parsing older, non-promotable research journals.
    """
    source = Path(journal_path).resolve()
    target_symbol = _validated_symbol(symbol)
    has_calibration_config = calibration_config is not None
    has_target_config = target_deployment_config is not None
    if has_calibration_config != has_target_config:
        raise CalibrationArtifactError(
            "calibration and target deployment configs must be supplied "
            "together"
        )
    if has_calibration_config and (
        calibration_config_path is None
        or target_deployment_config_path is None
    ):
        raise CalibrationArtifactError(
            "authorized journal validation requires both exact config paths"
        )
    calibration_replay = (
        _CalibrationJournalReplay(
            symbol=target_symbol,
            calibration_config=calibration_config,
            target_deployment_config=target_deployment_config,
            calibration_config_path=calibration_config_path,
            target_deployment_config_path=target_deployment_config_path,
        )
        if calibration_config is not None
        and target_deployment_config is not None
        else None
    )
    samples: list[_ValidatedSample] = []
    order_records_by_client_oid: dict[str, list[_EvidenceRecord]] = {}
    execution_records_by_client_oid: dict[str, list[_EvidenceRecord]] = {}
    seen_client_oids: set[str] = set()
    expected_seq = 1
    first_seq = 0
    last_seq = 0
    previous_hash = ""
    record_count = 0
    first_record_at_utc = ""
    last_record_at_utc = ""
    last_record_kind = ""
    last_record_payload: Mapping[str, Any] = {}
    previous_record_at: datetime | None = None
    journal_digest = hashlib.sha256()

    try:
        with source.open("rb") as handle:
            for line_number, raw_bytes in enumerate(handle, start=1):
                journal_digest.update(raw_bytes)
                try:
                    raw = raw_bytes.decode("utf-8-sig")
                except UnicodeDecodeError as exc:
                    raise CalibrationArtifactError(
                        "OMS journal is not valid UTF-8 at line "
                        f"{line_number}"
                    ) from exc
                stripped = raw.strip()
                if not stripped:
                    continue
                record_count += 1
                record = _parse_record(stripped, line_number)

                if (
                    isinstance(record["version"], bool)
                    or record["version"] != JOURNAL_RECORD_VERSION
                ):
                    raise CalibrationArtifactError(
                        "calibration input requires an all-v2 OMS journal; "
                        f"invalid version at line {line_number}"
                    )
                seq = _positive_int(record["seq"], "seq", line_number)
                if seq != expected_seq:
                    raise CalibrationArtifactError(
                        "OMS journal sequence gap at line "
                        f"{line_number}: expected {expected_seq}, got {seq}"
                    )
                if not first_seq:
                    first_seq = seq
                last_seq = seq

                stored_prev_hash = record["prev_hash"]
                if not isinstance(stored_prev_hash, str):
                    raise CalibrationArtifactError(
                        f"prev_hash must be a string at line {line_number}"
                    )
                if stored_prev_hash != previous_hash:
                    raise CalibrationArtifactError(
                        "OMS journal hash-chain mismatch at line "
                        f"{line_number}"
                    )

                stored_hash = record["hash"]
                if not isinstance(stored_hash, str) or not _SHA256_RE.fullmatch(
                    stored_hash
                ):
                    raise CalibrationArtifactError(
                        f"hash must be a lowercase SHA-256 at line {line_number}"
                    )
                unsigned_record = dict(record)
                unsigned_record.pop("hash")
                try:
                    calculated_hash = hashlib.sha256(
                        _canonical_json(unsigned_record).encode("utf-8")
                    ).hexdigest()
                except (TypeError, ValueError) as exc:
                    raise CalibrationArtifactError(
                        "OMS journal record cannot be canonically encoded "
                        f"at line {line_number}"
                    ) from exc
                if not hmac.compare_digest(calculated_hash, stored_hash):
                    raise CalibrationArtifactError(
                        "OMS journal record hash mismatch at line "
                        f"{line_number}"
                    )

                record_at, record_at_utc = _validated_journal_timestamp(
                    record["ts"],
                    line_number,
                )
                if (
                    previous_record_at is not None
                    and record_at < previous_record_at
                ):
                    raise CalibrationArtifactError(
                        "OMS journal timestamps must be non-decreasing at "
                        f"line {line_number}"
                    )
                if not first_record_at_utc:
                    first_record_at_utc = record_at_utc
                last_record_at_utc = record_at_utc
                previous_record_at = record_at
                if not isinstance(record["kind"], str):
                    raise CalibrationArtifactError(
                        f"kind must be a string at line {line_number}"
                    )
                if not isinstance(record["payload"], dict):
                    raise CalibrationArtifactError(
                        f"payload must be an object at line {line_number}"
                    )
                last_record_kind = record["kind"]
                last_record_payload = record["payload"]
                evidence_record = _EvidenceRecord(
                    seq=seq,
                    line_number=line_number,
                    payload=record["payload"],
                )
                if record["kind"] == SAMPLE_KIND:
                    samples.append(
                        _validated_sample(
                            record,
                            seq=seq,
                            line_number=line_number,
                            record_at_utc=record_at_utc,
                            record_at_epoch=record_at.timestamp(),
                            seen_client_oids=seen_client_oids,
                        )
                    )
                elif record["kind"] == "order_snapshot":
                    client_oid = record["payload"].get("client_oid")
                    if isinstance(client_oid, str):
                        order_records_by_client_oid.setdefault(
                            client_oid,
                            [],
                        ).append(evidence_record)
                elif record["kind"] == "execution_record":
                    client_oid = record["payload"].get("client_oid")
                    if isinstance(client_oid, str):
                        execution_records_by_client_oid.setdefault(
                            client_oid,
                            [],
                        ).append(evidence_record)
                if (
                    calibration_replay is not None
                    and record["kind"] in CALIBRATION_KINDS
                ):
                    calibration_replay.consume(
                        record["kind"],
                        record["payload"],
                        seq=seq,
                        line_number=line_number,
                    )

                expected_seq = seq + 1
                previous_hash = stored_hash
    except OSError as exc:
        raise CalibrationArtifactError(
            f"cannot read OMS journal at {source}: {exc}"
        ) from exc

    if record_count == 0:
        raise CalibrationArtifactError("OMS journal contains no v2 records")
    if calibration_replay is not None:
        calibration_replay.finish(
            last_record_kind=last_record_kind,
            last_record_payload=last_record_payload,
        )
        foreign_samples = tuple(
            sample for sample in samples if sample.symbol != target_symbol
        )
        if foreign_samples:
            raise CalibrationArtifactError(
                "authorized calibration journal contains exposure samples "
                "outside its single permitted symbol"
            )
    target_samples = tuple(
        sample for sample in samples if sample.symbol == target_symbol
    )
    if not target_samples:
        raise CalibrationArtifactError(
            f"OMS journal contains no {SAMPLE_KIND} samples for "
            f"{target_symbol}"
        )

    deployment_ids = {sample.deployment_id for sample in target_samples}
    policy_hashes = {
        sample.strategy_policy_sha256 for sample in target_samples
    }
    implementation_hashes = {
        sample.implementation_sha256 for sample in target_samples
    }
    if len(deployment_ids) != 1:
        raise CalibrationArtifactError(
            f"RPI samples mix deployment_id values for {target_symbol}"
        )
    if len(policy_hashes) != 1:
        raise CalibrationArtifactError(
            f"RPI samples mix strategy policy hashes for {target_symbol}"
        )
    if len(implementation_hashes) != 1:
        raise CalibrationArtifactError(
            f"RPI samples mix implementation hashes for {target_symbol}"
        )

    correlated_bins: list[RPIExposureBin] = []
    for sample in target_samples:
        reservation = (
            calibration_replay.reservations.get(sample.client_oid)
            if calibration_replay is not None
            else None
        )
        if calibration_replay is not None and reservation is None:
            raise CalibrationArtifactError(
                f"RPI exposure sample {sample.client_oid!r} has no unique "
                "prior calibration send reservation"
            )
        correlated_bins.extend(
            _correlate_sample_evidence(
                sample,
                symbol=target_symbol,
                order_records=order_records_by_client_oid.get(
                    sample.client_oid,
                    (),
                ),
                execution_records=execution_records_by_client_oid.get(
                    sample.client_oid,
                    (),
                ),
                reservation=reservation,
            )
        )
    valid_samples = tuple(
        sample for sample in target_samples if not sample.censored
    )
    if not valid_samples:
        raise CalibrationArtifactError(
            f"OMS journal contains no valid uncensored RPI samples for "
            f"{target_symbol}"
        )
    first_ack_at = min(sample.ack_time for sample in valid_samples)
    last_terminal_at = max(
        sample.terminal_time for sample in valid_samples
    )
    first_ack_at_utc = (
        datetime.fromtimestamp(first_ack_at, tz=timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )
    last_terminal_at_utc = (
        datetime.fromtimestamp(last_terminal_at, tz=timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )
    return RPIJournalValidationSummary(
        journal_path=str(source),
        journal_sha256=journal_digest.hexdigest(),
        first_seq=first_seq,
        last_seq=last_seq,
        final_hash=previous_hash,
        record_count=record_count,
        first_record_at_utc=first_record_at_utc,
        last_record_at_utc=last_record_at_utc,
        first_sample_at_utc=valid_samples[0].record_at_utc,
        last_sample_at_utc=valid_samples[-1].record_at_utc,
        first_ack_at_utc=first_ack_at_utc,
        last_terminal_at_utc=last_terminal_at_utc,
        sample_count=len(valid_samples),
        unique_order_count=len(
            {sample.client_oid for sample in valid_samples}
        ),
        censored_sample_count=sum(
            1 for sample in target_samples if sample.censored
        ),
        deployment_id=next(iter(deployment_ids)),
        strategy_policy_sha256=next(iter(policy_hashes)),
        implementation_sha256=next(iter(implementation_hashes)),
        calibration_config_sha256=(
            calibration_replay.calibration_config_sha256
            if calibration_replay is not None
            else ""
        ),
        target_deployment_config_sha256=(
            calibration_replay.target_deployment_config_sha256
            if calibration_replay is not None
            else ""
        ),
        permit_activation_count=(
            len(calibration_replay.activations)
            if calibration_replay is not None
            else 0
        ),
        permit_sha256s=(
            tuple(
                activation.permit_sha256
                for activation in sorted(
                    calibration_replay.activations.values(),
                    key=lambda item: item.seq,
                )
            )
            if calibration_replay is not None
            else ()
        ),
        reservation_count=(
            len(calibration_replay.reservations)
            if calibration_replay is not None
            else 0
        ),
        cumulative_submitted_notional_microu=(
            calibration_replay.cumulative_notional_microu
            if calibration_replay is not None
            else 0
        ),
        exposure_bins=tuple(correlated_bins),
    )


def validate_rpi_calibration_journal(
    journal_path: str | Path,
    *,
    symbol: str,
    calibration_config: Mapping[str, Any] | None = None,
    target_deployment_config: Mapping[str, Any] | None = None,
    calibration_config_path: str | Path | None = None,
    target_deployment_config_path: str | Path | None = None,
) -> RPIJournalValidationSummary:
    """Validate one stable journal while excluding its configured OMS writer."""
    source = Path(journal_path).resolve()
    with authorized_journal_fence(
        source,
        calibration_config=calibration_config,
        calibration_config_path=calibration_config_path,
    ):
        return validate_rpi_calibration_journal_unlocked(
            source,
            symbol=symbol,
            calibration_config=calibration_config,
            target_deployment_config=target_deployment_config,
            calibration_config_path=calibration_config_path,
            target_deployment_config_path=target_deployment_config_path,
        )
