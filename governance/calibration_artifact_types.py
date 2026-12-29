"""Shared constants, schemas, and data structures for RPI calibration."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from alpha.rpi_intensity import RPIExposureBin
from governance.contracts import (
    RPI_CALIBRATION_ARTIFACT_SCHEMA,
    RPI_EXPOSURE_SAMPLE_SCHEMA,
)
from strategy.quote_math import (
    GLFT_FORMULA_VERSION,
    UNITS_VERSION,
)

JOURNAL_RECORD_VERSION = 2
SAMPLE_KIND = "rpi_exposure_sample"
SAMPLE_SCHEMA = RPI_EXPOSURE_SAMPLE_SCHEMA
ARTIFACT_SCHEMA = RPI_CALIBRATION_ARTIFACT_SCHEMA
EXPECTED_STRATEGY = "GLFT_MultiScale"
EXPECTED_MODEL = "glft"
EXPECTED_VENUE = "BINANCE_USDM"
EXPECTED_DATA_SOURCE = "LIVE_BINANCE_RPI_ACK"
EXPECTED_UNITS_VERSION = UNITS_VERSION
EXPECTED_FORMULA_VERSION = GLFT_FORMULA_VERSION
MAX_SAMPLE_APPEND_LAG_SECONDS = 5.0
USDT_MICRO_SCALE = Decimal("1000000")
NANOSECONDS_PER_SECOND = Decimal("1000000000")
CALIBRATION_JOURNAL_SCHEMA = "chronoshft.oms_rpi_calibration_quota.v1"
CALIBRATION_ACTIVATION_KIND = "rpi_calibration_permit_activated"
CALIBRATION_RESERVATION_KIND = "rpi_calibration_send_reserved"
CALIBRATION_EXPIRY_KIND = "rpi_calibration_permit_expired"
CALIBRATION_BYPASS_KIND = "rpi_calibration_emergency_reduce_bypass"
CALIBRATION_KINDS = frozenset(
    {
        CALIBRATION_ACTIVATION_KIND,
        CALIBRATION_RESERVATION_KIND,
        CALIBRATION_EXPIRY_KIND,
        CALIBRATION_BYPASS_KIND,
    }
)

_JOURNAL_KEYS = frozenset(
    {"version", "seq", "ts", "kind", "payload", "prev_hash", "hash"}
)
_SAMPLE_KEYS = frozenset(
    {
        "schema",
        "strategy",
        "symbol",
        "client_oid",
        "exchange_oid",
        "terminal_status",
        "side",
        "price",
        "quantity",
        "ack_time",
        "ack_monotonic",
        "terminal_time",
        "terminal_monotonic",
        "deployment_id",
        "strategy_policy_sha256",
        "implementation_sha256",
        "exposure_bins",
        "fill_count",
        "censored",
        "censor_reason",
        "units_version",
        "formula_version",
        "data_source",
    }
)
_TERMINAL_STATUSES = frozenset(
    {
        "FILLED",
        "CANCELLED",
        "REJECTED",
        "REJECTED_LOCALLY",
        "EXPIRED",
    }
)
_EXECUTION_STATUSES = frozenset({"PARTIALLY_FILLED", "FILLED"})
_ORDER_SNAPSHOT_REQUIRED_KEYS = frozenset(
    {
        "client_oid",
        "exchange_oid",
        "status",
        "filled_volume",
        "avg_price",
        "cumulative_cost",
        "created_at",
        "updated_at",
        "created_monotonic",
        "updated_monotonic",
        "recovered_from_journal",
        "error_msg",
        "last_update_seq",
        "last_exchange_status",
        "last_exchange_update_time",
        "intent",
        "source",
    }
)
_LEGACY_INTENT_KEYS = frozenset(
    {
        "strategy_id",
        "symbol",
        "side",
        "price",
        "volume",
        "order_type",
        "time_in_force",
        "is_post_only",
        "reduce_only",
        "policy",
        "tag",
    }
)
_CALIBRATION_INTENT_KEYS = frozenset(
    {
        "calibration_permit_id",
        "calibration_depth_bps",
        "calibration_reference_mid",
    }
)
_EXECUTION_KEYS = frozenset(
    {
        "execution_id",
        "venue",
        "client_oid",
        "exchange_oid",
        "strategy_id",
        "symbol",
        "side",
        "fill_qty",
        "fill_price",
        "cum_filled_qty",
        "exchange_status",
        "exchange_time",
        "trade_id",
        "commission",
        "commission_asset",
        "booked_fee",
        "realized_pnl",
        "is_maker",
        "pre_status",
    }
)
_CALIBRATION_ACTIVATION_KEYS = frozenset(
    {
        "schema",
        "signed_permit",
        "permit_id",
        "permit_sha256",
        "deployment_id",
        "stage",
        "venue",
        "symbol",
        "model",
        "calibration_config_sha256",
        "target_deployment_config_sha256",
        "strategy_policy_sha256",
        "implementation_sha256",
        "activated_at_exchange_ns",
        "not_before_exchange_ns",
        "expires_at_exchange_ns",
        "fixed_depths_bps",
        "order_ttl_ns",
        "min_order_interval_ns",
        "max_active_orders",
        "max_order_count",
        "min_order_notional_microu",
        "max_order_notional_microu",
        "max_cumulative_submitted_notional_microu",
        "max_calibration_loss_microu",
        "effective_deployment_loss_cap_microu",
        "deployment_start_equity_microu",
        "deployment_start_external_cash_flow_microu",
        "peak_observed_loss_microu",
        "starting_reserved_order_count",
        "starting_cumulative_submitted_notional_microu",
    }
)
_CALIBRATION_RESERVATION_KEYS = frozenset(
    {
        "schema",
        "reservation_seq",
        "permit_reservation_seq",
        "reservation_id",
        "client_oid",
        "permit_id",
        "permit_sha256",
        "deployment_id",
        "calibration_config_sha256",
        "target_deployment_config_sha256",
        "strategy_policy_sha256",
        "implementation_sha256",
        "reserved_at_exchange_ns",
        "symbol",
        "strategy_id",
        "side",
        "price",
        "quantity",
        "declared_depth_bps",
        "calibration_reference_mid",
        "order_type",
        "time_in_force",
        "post_only",
        "reduce_only",
        "submitted_notional_microu",
        "cumulative_submitted_notional_microu",
        "permit_cumulative_submitted_notional_microu",
        "loss_before_send_microu",
        "effective_deployment_loss_cap_microu",
    }
)
_CALIBRATION_EXPIRY_KEYS = frozenset(
    {
        "schema",
        "signed_permit",
        "permit_id",
        "permit_sha256",
        "deployment_id",
        "symbol",
        "calibration_config_sha256",
        "target_deployment_config_sha256",
        "strategy_policy_sha256",
        "implementation_sha256",
        "reason",
        "budget_exhausted",
        "expired_at_exchange_ns",
        "reserved_order_count",
        "cumulative_submitted_notional_microu",
        "deployment_start_equity_microu",
        "deployment_start_external_cash_flow_microu",
        "peak_observed_loss_microu",
        "effective_deployment_loss_cap_microu",
    }
)
_CALIBRATION_BYPASS_KEYS = frozenset(
    {
        "schema",
        "bypass_id",
        "client_oid",
        "permit_id",
        "permit_sha256",
        "deployment_id",
        "recorded_at_exchange_ns",
        "symbol",
        "side",
        "price",
        "quantity",
        "reduce_only",
        "estimated_notional_microu",
        "reason",
    }
)
_EXCHANGE_STATUS_BY_TERMINAL_STATUS = {
    "FILLED": "FILLED",
    "CANCELLED": "CANCELED",
    "REJECTED": "REJECTED",
    "EXPIRED": "EXPIRED",
}
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SYMBOL_RE = re.compile(r"^[A-Z0-9]{2,32}$")
_CLIENT_OID_RE = re.compile(r"^[.A-Z:/a-z0-9_-]{1,36}$")


class CalibrationArtifactError(ValueError):
    """Raised when trusted calibration output cannot be produced."""


@dataclass(frozen=True)
class _EvidenceRecord:
    seq: int
    line_number: int
    payload: Mapping[str, Any]


@dataclass(frozen=True)
class _ValidatedSample:
    seq: int
    line_number: int
    record_at_utc: str
    symbol: str
    client_oid: str
    exchange_oid: str
    terminal_status: str
    side: str
    price: float
    quantity: float
    ack_time: float
    ack_monotonic: float
    terminal_time: float
    terminal_monotonic: float
    deployment_id: str
    strategy_policy_sha256: str
    implementation_sha256: str
    reported_fill_count: int
    censored: bool
    censor_reason: str
    exposure_bins: tuple[RPIExposureBin, ...]


@dataclass(frozen=True)
class _OrderSnapshotEvidence:
    seq: int
    line_number: int
    status: str
    source: str
    exchange_oid: str
    price: float
    filled_volume: float
    avg_price: float
    cumulative_cost: float
    intent_volume: float
    side: str
    reduce_only: bool
    tag: str
    created_at: float
    updated_at: float
    created_monotonic: float
    updated_monotonic: float
    recovered_from_journal: bool
    last_exchange_status: str
    last_exchange_update_time: float
    calibration_permit_id: str
    calibration_depth_bps: float | None
    calibration_reference_mid: float | None


@dataclass(frozen=True)
class _ExecutionEvidence:
    seq: int
    line_number: int
    execution_id: str
    exchange_oid: str
    side: str
    fill_qty: float
    fill_price: float
    cumulative_qty: float
    exchange_status: str
    exchange_time: float
    trade_id: int


@dataclass(frozen=True)
class _CalibrationActivation:
    seq: int
    line_number: int
    permit_id: str
    permit_sha256: str
    deployment_id: str
    symbol: str
    calibration_config_sha256: str
    target_deployment_config_sha256: str
    strategy_policy_sha256: str
    implementation_sha256: str
    activated_at_exchange_ns: int
    not_before_exchange_ns: int
    expires_at_exchange_ns: int
    fixed_depths_bps: tuple[str, ...]
    order_ttl_ns: int
    min_order_interval_ns: int
    max_active_orders: int
    max_order_count: int
    min_order_notional_microu: int
    max_order_notional_microu: int
    max_cumulative_submitted_notional_microu: int
    max_calibration_loss_microu: int
    effective_deployment_loss_cap_microu: int
    deployment_start_equity_microu: int
    deployment_start_external_cash_flow_microu: int
    peak_observed_loss_microu: int
    starting_reserved_order_count: int
    starting_cumulative_submitted_notional_microu: int


@dataclass(frozen=True)
class _CalibrationReservation:
    seq: int
    line_number: int
    reservation_seq: int
    permit_reservation_seq: int
    client_oid: str
    permit_id: str
    permit_sha256: str
    deployment_id: str
    calibration_config_sha256: str
    target_deployment_config_sha256: str
    strategy_policy_sha256: str
    implementation_sha256: str
    reserved_at_exchange_ns: int
    symbol: str
    side: str
    price: Decimal
    quantity: Decimal
    declared_depth_bps: Decimal
    calibration_reference_mid: Decimal
    reduce_only: bool
    submitted_notional_microu: int
    cumulative_submitted_notional_microu: int
    permit_cumulative_submitted_notional_microu: int


@dataclass(frozen=True)
class RPIJournalValidationSummary:
    journal_path: str
    journal_sha256: str
    first_seq: int
    last_seq: int
    final_hash: str
    record_count: int
    first_record_at_utc: str
    last_record_at_utc: str
    first_sample_at_utc: str
    last_sample_at_utc: str
    first_ack_at_utc: str
    last_terminal_at_utc: str
    sample_count: int
    unique_order_count: int
    censored_sample_count: int
    deployment_id: str
    strategy_policy_sha256: str
    implementation_sha256: str
    calibration_config_sha256: str
    target_deployment_config_sha256: str
    permit_activation_count: int
    permit_sha256s: tuple[str, ...]
    reservation_count: int
    cumulative_submitted_notional_microu: int
    exposure_bins: tuple[RPIExposureBin, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "journal_path": self.journal_path,
            "journal_sha256": self.journal_sha256,
            "first_seq": self.first_seq,
            "last_seq": self.last_seq,
            "final_hash": self.final_hash,
            "record_count": self.record_count,
            "first_record_at_utc": self.first_record_at_utc,
            "last_record_at_utc": self.last_record_at_utc,
            "first_sample_at_utc": self.first_sample_at_utc,
            "last_sample_at_utc": self.last_sample_at_utc,
            "first_ack_at_utc": self.first_ack_at_utc,
            "last_terminal_at_utc": self.last_terminal_at_utc,
            "sample_count": self.sample_count,
            "unique_order_count": self.unique_order_count,
            "censored_sample_count": self.censored_sample_count,
            "deployment_id": self.deployment_id,
            "strategy_policy_sha256": self.strategy_policy_sha256,
            "implementation_sha256": self.implementation_sha256,
            "calibration_config_sha256": (
                self.calibration_config_sha256
            ),
            "target_deployment_config_sha256": (
                self.target_deployment_config_sha256
            ),
            "permit_activation_count": self.permit_activation_count,
            "permit_sha256s": list(self.permit_sha256s),
            "reservation_count": self.reservation_count,
            "cumulative_submitted_notional_microu": (
                self.cumulative_submitted_notional_microu
            ),
        }
