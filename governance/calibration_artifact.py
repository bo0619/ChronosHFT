"""Build a GLFT RPI calibration artifact from a local OMS journal.

This module is deliberately offline-only. It validates journal bytes and
fits pure RPI exposure math without importing an OMS, gateway, or transport.
"""

from __future__ import annotations

import argparse
import hmac
import json
import math
import os
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from alpha.rpi_intensity import (  # noqa: E402
    RPIExposureBin,
    RPIIntensityRequirements,
    estimate_rpi_intensity,
)
from governance.calibration_artifact_parsing import (  # noqa: E402
    _validated_sha256,
    _validated_symbol,
)
from governance.calibration_artifact_types import (  # noqa: E402
    ARTIFACT_SCHEMA,
    CALIBRATION_ACTIVATION_KIND,
    CALIBRATION_BYPASS_KIND,
    CALIBRATION_EXPIRY_KIND,
    CALIBRATION_JOURNAL_SCHEMA,
    CALIBRATION_KINDS,
    CALIBRATION_RESERVATION_KIND,
    EXPECTED_DATA_SOURCE,
    EXPECTED_FORMULA_VERSION,
    EXPECTED_MODEL,
    EXPECTED_STRATEGY,
    EXPECTED_UNITS_VERSION,
    EXPECTED_VENUE,
    JOURNAL_RECORD_VERSION,
    MAX_SAMPLE_APPEND_LAG_SECONDS,
    NANOSECONDS_PER_SECOND,
    SAMPLE_KIND,
    SAMPLE_SCHEMA,
    USDT_MICRO_SCALE,
    CalibrationArtifactError,
    RPIJournalValidationSummary,
)
from governance.calibration_journal_replay import (  # noqa: E402, F401
    _CalibrationJournalReplay,
)
from governance.calibration_journal_validator import (  # noqa: E402
    authorized_journal_fence,
    validate_rpi_calibration_journal,
    validate_rpi_calibration_journal_unlocked,
)
from governance.contracts import market_data_environment  # noqa: E402
from governance.deployment_identity import (  # noqa: E402
    deployment_config_sha256,
)
from governance.strategy_identity import (  # noqa: E402
    canonical_model_key,
    strategy_policy_sha256,
)
from infrastructure.durability import (  # noqa: E402
    sync_directory as _sync_directory,
)


def _artifact_from_estimate(
    symbol: str,
    bins: tuple[RPIExposureBin, ...],
    *,
    journal_summary: RPIJournalValidationSummary,
    deployment_config_sha256: str,
) -> dict[str, Any]:
    return {
        "schema": ARTIFACT_SCHEMA,
        "model": EXPECTED_MODEL,
        "venue": EXPECTED_VENUE,
        "data_source": EXPECTED_DATA_SOURCE,
        "units_version": EXPECTED_UNITS_VERSION,
        "validated_formula_version": EXPECTED_FORMULA_VERSION,
        "deployment_id": journal_summary.deployment_id,
        "strategy_policy_sha256": (
            journal_summary.strategy_policy_sha256
        ),
        "deployment_config_sha256": deployment_config_sha256,
        "implementation_sha256": journal_summary.implementation_sha256,
        "order_sample_count": journal_summary.sample_count,
        "unique_order_count": journal_summary.unique_order_count,
        "exposure_sample_count": sum(
            item.sample_count for item in bins
        ),
        "source_journal": {
            "sha256": journal_summary.journal_sha256,
            "deployment_id": journal_summary.deployment_id,
            "first_seq": journal_summary.first_seq,
            "last_seq": journal_summary.last_seq,
            "final_hash": journal_summary.final_hash,
            "record_count": journal_summary.record_count,
            "first_record_at_utc": (
                journal_summary.first_record_at_utc
            ),
            "last_record_at_utc": journal_summary.last_record_at_utc,
            "first_sample_at_utc": (
                journal_summary.first_sample_at_utc
            ),
            "last_sample_at_utc": journal_summary.last_sample_at_utc,
            "first_ack_at_utc": journal_summary.first_ack_at_utc,
            "last_terminal_at_utc": (
                journal_summary.last_terminal_at_utc
            ),
            "sample_count": journal_summary.sample_count,
            "unique_order_count": journal_summary.unique_order_count,
            "censored_sample_count": (
                journal_summary.censored_sample_count
            ),
            "strategy_policy_sha256": (
                journal_summary.strategy_policy_sha256
            ),
            "implementation_sha256": (
                journal_summary.implementation_sha256
            ),
            "calibration_config_sha256": (
                journal_summary.calibration_config_sha256
            ),
            "target_deployment_config_sha256": (
                journal_summary.target_deployment_config_sha256
            ),
            "permit_activation_count": (
                journal_summary.permit_activation_count
            ),
            "permit_sha256s": list(journal_summary.permit_sha256s),
            "reservation_count": journal_summary.reservation_count,
            "cumulative_submitted_notional_microu": (
                journal_summary.cumulative_submitted_notional_microu
            ),
        },
        "symbols": {
            symbol: {
                "order_sample_count": journal_summary.sample_count,
                "unique_order_count": journal_summary.unique_order_count,
                "rpi_exposure_bins": [
                    {
                        "depth_bps": item.depth_bps,
                        "exposure_seconds": item.exposure_seconds,
                        "fill_count": item.fill_count,
                        "sample_count": item.sample_count,
                    }
                    for item in bins
                ],
            }
        },
    }


def _aggregate_samples(
    samples: tuple[RPIExposureBin, ...],
) -> tuple[RPIExposureBin, ...]:
    grouped: dict[float, list[RPIExposureBin]] = {}
    for sample in samples:
        grouped.setdefault(sample.depth_bps, []).append(sample)

    aggregated = []
    for depth_bps in sorted(grouped):
        depth_samples = grouped[depth_bps]
        try:
            exposure_seconds = math.fsum(
                sample.exposure_seconds for sample in depth_samples
            )
        except (OverflowError, ValueError) as exc:
            raise CalibrationArtifactError(
                f"aggregate exposure is not finite at depth {depth_bps:g}"
            ) from exc
        if not math.isfinite(exposure_seconds) or exposure_seconds <= 0.0:
            raise CalibrationArtifactError(
                f"aggregate exposure is not finite at depth {depth_bps:g}"
            )
        aggregated.append(
            RPIExposureBin(
                depth_bps=depth_bps,
                exposure_seconds=exposure_seconds,
                fill_count=sum(
                    sample.fill_count for sample in depth_samples
                ),
                sample_count=sum(
                    sample.sample_count for sample in depth_samples
                ),
            )
        )
    return tuple(aggregated)


def _atomic_write_json(
    output_path: Path,
    value: Mapping[str, Any],
    *,
    overwrite: bool,
) -> None:
    if not overwrite and os.path.lexists(output_path):
        raise CalibrationArtifactError(
            f"output already exists: {output_path}; use --overwrite explicitly"
        )

    try:
        encoded = (
            json.dumps(
                value,
                ensure_ascii=True,
                indent=2,
                sort_keys=True,
                allow_nan=False,
            )
            + "\n"
        )
    except (TypeError, ValueError) as exc:
        raise CalibrationArtifactError(
            "calibration artifact is not strict JSON"
        ) from exc

    try:
        output_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise CalibrationArtifactError(
            f"cannot create output directory {output_path.parent}: {exc}"
        ) from exc

    descriptor = -1
    temporary_path: Path | None = None
    try:
        descriptor, raw_temporary_path = tempfile.mkstemp(
            prefix=f".{output_path.name}.",
            suffix=".tmp",
            dir=output_path.parent,
        )
        temporary_path = Path(raw_temporary_path)
        with os.fdopen(
            descriptor,
            "w",
            encoding="utf-8",
            newline="\n",
        ) as handle:
            descriptor = -1
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())

        if overwrite:
            os.replace(temporary_path, output_path)
        else:
            try:
                os.link(temporary_path, output_path)
            except FileExistsError as exc:
                raise CalibrationArtifactError(
                    f"output already exists: {output_path}; "
                    "use --overwrite explicitly"
                ) from exc
            temporary_path.unlink()
        temporary_path = None
        _sync_directory(output_path.parent)
    except CalibrationArtifactError:
        raise
    except OSError as exc:
        raise CalibrationArtifactError(
            f"cannot atomically write calibration artifact {output_path}: {exc}"
        ) from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        if temporary_path is not None:
            try:
                temporary_path.unlink()
            except FileNotFoundError:
                pass


def _build_rpi_calibration_artifact_with_fence_held(
    journal_path: str | Path,
    output_path: str | Path,
    *,
    symbol: str,
    deployment_config_sha256: str,
    calibration_config: Mapping[str, Any] | None = None,
    target_deployment_config: Mapping[str, Any] | None = None,
    calibration_config_path: str | Path | None = None,
    target_deployment_config_path: str | Path | None = None,
    requirements: RPIIntensityRequirements | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Build and atomically publish an artifact only when the fit is READY."""
    source = Path(journal_path).resolve()
    destination = Path(output_path).resolve()
    if source == destination:
        raise CalibrationArtifactError(
            "journal_path and output_path must be different files"
        )
    if not overwrite and os.path.lexists(destination):
        raise CalibrationArtifactError(
            f"output already exists: {destination}; use --overwrite explicitly"
        )

    target_symbol = _validated_symbol(symbol)
    config_digest = _validated_sha256(
        deployment_config_sha256,
        "deployment_config_sha256",
        0,
    )
    journal_summary = validate_rpi_calibration_journal_unlocked(
        source,
        symbol=target_symbol,
        calibration_config=calibration_config,
        target_deployment_config=target_deployment_config,
        calibration_config_path=calibration_config_path,
        target_deployment_config_path=target_deployment_config_path,
    )
    authorization_replayed = (
        calibration_config is not None
        and target_deployment_config is not None
    )
    if authorization_replayed and not hmac.compare_digest(
        journal_summary.target_deployment_config_sha256, config_digest
    ):
        raise CalibrationArtifactError(
            "target deployment configuration hash does not match journal "
            "authorization"
        )
    active_requirements = requirements or RPIIntensityRequirements()
    if journal_summary.sample_count != journal_summary.unique_order_count:
        raise CalibrationArtifactError(
            "RPI journal sample_count does not equal unique_order_count"
        )
    if (
        journal_summary.unique_order_count
        < active_requirements.min_sample_count
    ):
        raise CalibrationArtifactError(
            "RPI journal unique_order_count is below min_sample_count: "
            f"{journal_summary.unique_order_count}"
            f"<{active_requirements.min_sample_count}"
        )
    aggregated_bins = _aggregate_samples(journal_summary.exposure_bins)
    estimate = estimate_rpi_intensity(
        aggregated_bins,
        requirements=active_requirements,
    )
    if not estimate.ready:
        reasons = ",".join(estimate.reasons) or estimate.state
        raise CalibrationArtifactError(
            "RPI intensity estimate is not READY: "
            f"{estimate.state}[{reasons}]"
        )

    artifact = _artifact_from_estimate(
        target_symbol,
        estimate.bins,
        journal_summary=journal_summary,
        deployment_config_sha256=config_digest,
    )
    _atomic_write_json(destination, artifact, overwrite=overwrite)
    return artifact


def build_rpi_calibration_artifact(
    journal_path: str | Path,
    output_path: str | Path,
    *,
    symbol: str,
    deployment_config_sha256: str,
    calibration_config: Mapping[str, Any] | None = None,
    target_deployment_config: Mapping[str, Any] | None = None,
    calibration_config_path: str | Path | None = None,
    target_deployment_config_path: str | Path | None = None,
    requirements: RPIIntensityRequirements | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Build and publish while excluding the configured live journal writer."""
    source = Path(journal_path).resolve()
    with authorized_journal_fence(
        source,
        calibration_config=calibration_config,
        calibration_config_path=calibration_config_path,
    ):
        return _build_rpi_calibration_artifact_with_fence_held(
            source,
            output_path,
            symbol=symbol,
            deployment_config_sha256=deployment_config_sha256,
            calibration_config=calibration_config,
            target_deployment_config=target_deployment_config,
            calibration_config_path=calibration_config_path,
            target_deployment_config_path=target_deployment_config_path,
            requirements=requirements,
            overwrite=overwrite,
        )


def load_effective_deployment_config(path: str | Path) -> dict[str, Any]:
    from infrastructure.config_scaling import load_config_document

    source = Path(path).resolve()
    try:
        raw = load_config_document(str(source))
    except (OSError, ValueError) as exc:
        raise CalibrationArtifactError(
            f"cannot read deployment config {source}: {exc}"
        ) from exc
    if not isinstance(raw, dict):
        raise CalibrationArtifactError(
            "deployment config must be a JSON object"
        )

    from infrastructure.config_scaling import (
        normalize_root_config_preapproval,
    )

    configured = normalize_root_config_preapproval(raw)
    execution = configured.get("execution", {})
    if (
        not isinstance(execution, Mapping)
        or execution.get("mode") != "live"
        or market_data_environment(configured) != "production"
    ):
        raise CalibrationArtifactError(
            "calibration artifact binding requires an explicit production "
            "live config"
        )
    return configured


def build_argument_parser() -> argparse.ArgumentParser:
    defaults = RPIIntensityRequirements()
    parser = argparse.ArgumentParser(
        description=(
            "Build a GLFT RPI calibration artifact from a local, hash-chained "
            "OMS journal. No network, gateway, OMS, or order path is used."
        )
    )
    parser.add_argument("--journal", required=True, help="OMS journal JSONL path")
    parser.add_argument("--output", required=True, help="Artifact JSON path")
    parser.add_argument(
        "--config",
        required=True,
        help=(
            "Exact live deployment config whose redacted safety projection "
            "will be bound into the artifact"
        ),
    )
    parser.add_argument(
        "--calibration-config",
        required=True,
        help=(
            "Exact rpi_calibration_canary config used to validate signed "
            "permit activations and send reservations in the journal"
        ),
    )
    parser.add_argument(
        "--symbol",
        required=True,
        help="Exact uppercase symbol to accept, for example XAUUSDT",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Explicitly replace an existing output atomically",
    )
    parser.add_argument(
        "--min-sample-count",
        type=int,
        default=defaults.min_sample_count,
    )
    parser.add_argument(
        "--min-depth-level-count",
        type=int,
        default=defaults.min_depth_level_count,
    )
    parser.add_argument(
        "--min-total-exposure-seconds",
        type=float,
        default=defaults.min_total_exposure_seconds,
    )
    parser.add_argument(
        "--min-fill-count",
        type=int,
        default=defaults.min_fill_count,
    )
    parser.add_argument(
        "--min-depth-span-bps",
        type=float,
        default=defaults.min_depth_span_bps,
    )
    parser.add_argument(
        "--min-k-per-bps",
        type=float,
        default=defaults.min_k_per_bps,
    )
    parser.add_argument(
        "--max-k-per-bps",
        type=float,
        default=defaults.max_k_per_bps,
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_argument_parser().parse_args(argv)
    try:
        deployment_config = load_effective_deployment_config(args.config)
        calibration_config = load_effective_deployment_config(
            args.calibration_config
        )
        strategy = deployment_config.get("strategy", {})
        if not isinstance(strategy, Mapping):
            raise CalibrationArtifactError("strategy must be an object")
        model = canonical_model_key(
            strategy.get("primary_model", strategy.get("name"))
        )
        if model != EXPECTED_MODEL:
            raise CalibrationArtifactError(
                "deployment config primary model must be 'glft'"
            )
        calibration_strategy = calibration_config.get("strategy", {})
        if not isinstance(calibration_strategy, Mapping):
            raise CalibrationArtifactError(
                "calibration config strategy must be an object"
            )
        calibration_model = canonical_model_key(
            calibration_strategy.get(
                "primary_model",
                calibration_strategy.get("name"),
            )
        )
        if calibration_model != EXPECTED_MODEL:
            raise CalibrationArtifactError(
                "calibration config primary model must be 'glft'"
            )
        configured_symbols = deployment_config.get("symbols")
        if configured_symbols != [args.symbol]:
            raise CalibrationArtifactError(
                "deployment config must contain exactly the requested symbol"
            )
        if calibration_config.get("symbols") != [args.symbol]:
            raise CalibrationArtifactError(
                "calibration config must contain exactly the requested symbol"
            )
        deployment_launch = deployment_config.get("live_launch", {})
        calibration_launch = calibration_config.get("live_launch", {})
        if (
            not isinstance(deployment_launch, Mapping)
            or deployment_launch.get("stage") != "canary"
            or not isinstance(calibration_launch, Mapping)
            or calibration_launch.get("stage")
            != "rpi_calibration_canary"
        ):
            raise CalibrationArtifactError(
                "config stages must be target 'canary' and "
                "'rpi_calibration_canary'"
            )
        deployment_id = str(
            deployment_launch.get("deployment_id", "") or ""
        ).strip()
        if (
            not deployment_id
            or deployment_id
            != str(
                calibration_launch.get("deployment_id", "") or ""
            ).strip()
        ):
            raise CalibrationArtifactError(
                "deployment and calibration config deployment_id values "
                "must match"
            )
        if strategy_policy_sha256(
            calibration_config,
            calibration_model,
        ) != strategy_policy_sha256(deployment_config, model):
            raise CalibrationArtifactError(
                "calibration and target GLFT strategy policies must match"
            )
        requirements = RPIIntensityRequirements(
            min_sample_count=args.min_sample_count,
            min_depth_level_count=args.min_depth_level_count,
            min_total_exposure_seconds=args.min_total_exposure_seconds,
            min_fill_count=args.min_fill_count,
            min_depth_span_bps=args.min_depth_span_bps,
            min_k_per_bps=args.min_k_per_bps,
            max_k_per_bps=args.max_k_per_bps,
        )
        artifact = build_rpi_calibration_artifact(
            args.journal,
            args.output,
            symbol=args.symbol,
            deployment_config_sha256=deployment_config_sha256(
                deployment_config
            ),
            calibration_config=calibration_config,
            target_deployment_config=deployment_config,
            calibration_config_path=args.calibration_config,
            target_deployment_config_path=args.config,
            requirements=requirements,
            overwrite=args.overwrite,
        )
    except (CalibrationArtifactError, ValueError) as exc:
        print(f"BLOCKED: {exc}", file=sys.stderr)
        return 2

    symbol_payload = artifact["symbols"][args.symbol]
    bins = symbol_payload["rpi_exposure_bins"]
    sample_count = sum(item["sample_count"] for item in bins)
    print(
        f"WROTE {Path(args.output).resolve()} "
        f"({args.symbol}, {sample_count} samples, {len(bins)} depth bins)"
    )
    return 0


__all__ = [
    "ARTIFACT_SCHEMA",
    "CALIBRATION_ACTIVATION_KIND",
    "CALIBRATION_BYPASS_KIND",
    "CALIBRATION_EXPIRY_KIND",
    "CALIBRATION_JOURNAL_SCHEMA",
    "CALIBRATION_KINDS",
    "CALIBRATION_RESERVATION_KIND",
    "CalibrationArtifactError",
    "EXPECTED_DATA_SOURCE",
    "EXPECTED_FORMULA_VERSION",
    "EXPECTED_MODEL",
    "EXPECTED_STRATEGY",
    "EXPECTED_UNITS_VERSION",
    "EXPECTED_VENUE",
    "JOURNAL_RECORD_VERSION",
    "MAX_SAMPLE_APPEND_LAG_SECONDS",
    "NANOSECONDS_PER_SECOND",
    "PROJECT_ROOT",
    "RPIJournalValidationSummary",
    "SAMPLE_KIND",
    "SAMPLE_SCHEMA",
    "USDT_MICRO_SCALE",
    "authorized_journal_fence",
    "build_argument_parser",
    "build_rpi_calibration_artifact",
    "load_effective_deployment_config",
    "main",
    "validate_rpi_calibration_journal",
    "validate_rpi_calibration_journal_unlocked",
]


if __name__ == "__main__":
    raise SystemExit(main())
