"""Pure JSON parsing and primitive validation helpers for RPI calibration."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from datetime import datetime, timezone
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from governance.calibration_artifact_types import (
    USDT_MICRO_SCALE,
    CalibrationArtifactError,
    _JOURNAL_KEYS,
    _SHA256_RE,
    _SYMBOL_RE,
)


def _canonical_json(value: Mapping[str, Any]) -> str:
    """Match the canonical encoding used by ``oms/journal.py``."""
    return json.dumps(
        value,
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _reject_json_constant(value: str) -> None:
    raise CalibrationArtifactError(
        f"non-standard JSON number {value!r} is not allowed"
    )


def _object_without_duplicate_keys(
    pairs: list[tuple[str, Any]],
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise CalibrationArtifactError(
                f"duplicate JSON object key {key!r} is not allowed"
            )
        result[key] = value
    return result


def _parse_record(raw: str, line_number: int) -> dict[str, Any]:
    try:
        record = json.loads(
            raw,
            parse_constant=_reject_json_constant,
            object_pairs_hook=_object_without_duplicate_keys,
        )
    except (json.JSONDecodeError, CalibrationArtifactError) as exc:
        raise CalibrationArtifactError(
            f"invalid OMS journal JSON at line {line_number}: {exc}"
        ) from exc
    if not isinstance(record, dict):
        raise CalibrationArtifactError(
            f"OMS journal record at line {line_number} must be an object"
        )
    if set(record) != _JOURNAL_KEYS:
        raise CalibrationArtifactError(
            f"OMS journal v2 record keys are invalid at line {line_number}"
        )
    return record


def _positive_int(value: Any, field: str, line_number: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise CalibrationArtifactError(
            f"{field} must be a positive integer at line {line_number}"
        )
    return value


def _nonnegative_int(value: Any, field: str, line_number: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise CalibrationArtifactError(
            f"{field} must be a non-negative integer at line {line_number}"
        )
    return value


def _finite_number(
    value: Any,
    field: str,
    line_number: int,
    *,
    positive: bool = False,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CalibrationArtifactError(
            f"{field} must be a JSON number at line {line_number}"
        )
    try:
        parsed = float(value)
    except (OverflowError, ValueError) as exc:
        raise CalibrationArtifactError(
            f"{field} must be finite at line {line_number}"
        ) from exc
    invalid = not math.isfinite(parsed) or parsed < 0.0
    if positive:
        invalid = invalid or parsed == 0.0
    if invalid:
        qualifier = "positive and finite" if positive else "non-negative and finite"
        raise CalibrationArtifactError(
            f"{field} must be {qualifier} at line {line_number}"
        )
    return parsed


def _optional_finite_number(
    value: Any,
    field: str,
    line_number: int,
) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CalibrationArtifactError(
            f"{field} must be a finite JSON number or null at line "
            f"{line_number}"
        )
    parsed = float(value)
    if not math.isfinite(parsed):
        raise CalibrationArtifactError(
            f"{field} must be a finite JSON number or null at line "
            f"{line_number}"
        )
    return parsed


def _numbers_match(left: float, right: float) -> bool:
    tolerance = max(1e-9, abs(left) * 1e-9, abs(right) * 1e-9)
    return abs(left - right) <= tolerance


def _fill_count(value: Any, line_number: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise CalibrationArtifactError(
            f"fill_count must be a non-negative integer at line {line_number}"
        )
    return value


def _validated_symbol(value: Any) -> str:
    if not isinstance(value, str) or not _SYMBOL_RE.fullmatch(value):
        raise CalibrationArtifactError(
            "symbol must be an exact uppercase venue symbol"
        )
    return value


def _validated_sha256(
    value: Any,
    field: str,
    line_number: int,
) -> str:
    if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
        raise CalibrationArtifactError(
            f"{field} must be a lowercase SHA-256 at line {line_number}"
        )
    return value


def _exact_payload(
    payload: Any,
    expected_keys: frozenset[str],
    kind: str,
    line_number: int,
) -> Mapping[str, Any]:
    if not isinstance(payload, Mapping) or set(payload) != expected_keys:
        raise CalibrationArtifactError(
            f"{kind} payload keys are invalid at line {line_number}"
        )
    return payload


def _journal_int(
    payload: Mapping[str, Any],
    field: str,
    line_number: int,
    *,
    minimum: int | None = 0,
) -> int:
    value = payload.get(field)
    if isinstance(value, bool) or not isinstance(value, int):
        raise CalibrationArtifactError(
            f"{field} must be an integer at line {line_number}"
        )
    if minimum is not None and value < minimum:
        raise CalibrationArtifactError(
            f"{field} must be at least {minimum} at line {line_number}"
        )
    return value


def _journal_decimal(
    value: Any,
    field: str,
    line_number: int,
) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise CalibrationArtifactError(
            f"{field} must be a finite positive decimal at line {line_number}"
        )
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise CalibrationArtifactError(
            f"{field} must be a finite positive decimal at line {line_number}"
        ) from exc
    if not parsed.is_finite() or parsed <= 0:
        raise CalibrationArtifactError(
            f"{field} must be a finite positive decimal at line {line_number}"
        )
    return parsed


def _decimal_text(value: Decimal) -> str:
    return format(value.normalize(), "f")


def _usdt_to_microu(value: Decimal, *, upper_bound: bool) -> int:
    rounding = ROUND_FLOOR if upper_bound else ROUND_CEILING
    return int(
        (value * USDT_MICRO_SCALE).to_integral_value(rounding=rounding)
    )


def _utc_timestamp_to_ns(value: Any, field: str, line_number: int) -> int:
    if not isinstance(value, str) or value != value.strip() or not value:
        raise CalibrationArtifactError(
            f"{field} must be an ISO-8601 UTC timestamp at line {line_number}"
        )
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise CalibrationArtifactError(
            f"{field} must be an ISO-8601 UTC timestamp at line {line_number}"
        ) from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise CalibrationArtifactError(
            f"{field} must include a UTC offset at line {line_number}"
        )
    parsed = parsed.astimezone(timezone.utc)
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    delta = parsed - epoch
    return (
        (delta.days * 86_400 + delta.seconds) * 1_000_000_000
        + delta.microseconds * 1_000
    )


def _normalized_single_symbol(
    config: Mapping[str, Any],
    field: str,
) -> str:
    symbols = config.get("symbols")
    if not isinstance(symbols, (list, tuple)) or len(symbols) != 1:
        raise CalibrationArtifactError(
            f"{field} must contain exactly one symbol"
        )
    return _validated_symbol(symbols[0])


def _validated_journal_timestamp(
    value: Any,
    line_number: int,
) -> tuple[datetime, str]:
    if not isinstance(value, str) or not value.strip():
        raise CalibrationArtifactError(
            f"ts must be a non-empty UTC timestamp at line {line_number}"
        )
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise CalibrationArtifactError(
            f"ts must be an ISO-8601 UTC timestamp at line {line_number}"
        ) from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise CalibrationArtifactError(
            f"ts must include a UTC offset at line {line_number}"
        )
    parsed_utc = parsed.astimezone(timezone.utc)
    canonical = (
        parsed_utc.isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )
    return parsed_utc, canonical


def _resolved_config_path(base_dir: Path, value: Any, field: str) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise CalibrationArtifactError(f"{field} must be a non-empty path")
    path = Path(value.strip())
    if not path.is_absolute():
        path = base_dir / path
    return path.resolve()
