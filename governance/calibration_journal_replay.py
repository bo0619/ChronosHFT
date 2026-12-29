"""Stateful authorization replay over RPI calibration OMS journal records."""

from __future__ import annotations

import hmac
from collections.abc import Mapping
from datetime import datetime, timezone
from decimal import ROUND_CEILING
from pathlib import Path
from typing import Any

from governance.calibration_artifact_parsing import (
    _exact_payload,
    _journal_decimal,
    _journal_int,
    _normalized_single_symbol,
    _usdt_to_microu,
    _utc_timestamp_to_ns,
    _validated_sha256,
)
from governance.calibration_artifact_types import (
    CALIBRATION_ACTIVATION_KIND,
    CALIBRATION_BYPASS_KIND,
    CALIBRATION_EXPIRY_KIND,
    CALIBRATION_JOURNAL_SCHEMA,
    CALIBRATION_RESERVATION_KIND,
    EXPECTED_MODEL,
    USDT_MICRO_SCALE,
    CalibrationArtifactError,
    _CALIBRATION_BYPASS_KEYS,
    _CALIBRATION_EXPIRY_KEYS,
    _CLIENT_OID_RE,
    _CalibrationActivation,
    _CalibrationReservation,
)
from governance.calibration_permit_handlers import (
    handle_permit_activation,
    handle_send_reservation,
)
from governance.deployment_identity import deployment_config_sha256
from governance.strategy_identity import (
    canonical_model_key,
    implementation_sha256_for_model,
    strategy_policy_sha256,
)


class _CalibrationJournalReplay:
    def __init__(
        self,
        *,
        symbol: str,
        calibration_config: Mapping[str, Any],
        target_deployment_config: Mapping[str, Any],
        calibration_config_path: str | Path | None,
        target_deployment_config_path: str | Path | None,
    ) -> None:
        if not isinstance(calibration_config, Mapping):
            raise CalibrationArtifactError(
                "calibration_config must be an effective configuration object"
            )
        if not isinstance(target_deployment_config, Mapping):
            raise CalibrationArtifactError(
                "target_deployment_config must be an effective configuration "
                "object"
            )

        calibration_launch = calibration_config.get("live_launch")
        target_launch = target_deployment_config.get("live_launch")
        if not isinstance(calibration_launch, Mapping) or not isinstance(
            target_launch,
            Mapping,
        ):
            raise CalibrationArtifactError(
                "calibration and target live_launch sections are required"
            )
        if (
            calibration_launch.get("stage") != "rpi_calibration_canary"
            or target_launch.get("stage") != "canary"
        ):
            raise CalibrationArtifactError(
                "journal authorization requires calibration stage "
                "'rpi_calibration_canary' and target stage 'canary'"
            )
        deployment_id = str(
            calibration_launch.get("deployment_id", "") or ""
        ).strip()
        if (
            not deployment_id
            or deployment_id
            != str(target_launch.get("deployment_id", "") or "").strip()
        ):
            raise CalibrationArtifactError(
                "calibration and target deployment_id values must match"
            )
        if (
            _normalized_single_symbol(
                calibration_config,
                "calibration config symbols",
            )
            != symbol
            or _normalized_single_symbol(
                target_deployment_config,
                "target config symbols",
            )
            != symbol
        ):
            raise CalibrationArtifactError(
                "calibration and target configs must contain the requested "
                "symbol"
            )

        calibration_strategy = calibration_config.get("strategy")
        target_strategy = target_deployment_config.get("strategy")
        if not isinstance(calibration_strategy, Mapping) or not isinstance(
            target_strategy,
            Mapping,
        ):
            raise CalibrationArtifactError(
                "calibration and target strategy sections are required"
            )
        calibration_model = canonical_model_key(
            calibration_strategy.get(
                "primary_model",
                calibration_strategy.get("name"),
            )
        )
        target_model = canonical_model_key(
            target_strategy.get(
                "primary_model",
                target_strategy.get("name"),
            )
        )
        if calibration_model != EXPECTED_MODEL or target_model != EXPECTED_MODEL:
            raise CalibrationArtifactError(
                "RPI calibration journal authorization requires GLFT"
            )

        calibration_digest = deployment_config_sha256(calibration_config)
        target_digest = deployment_config_sha256(target_deployment_config)
        if hmac.compare_digest(calibration_digest, target_digest):
            raise CalibrationArtifactError(
                "calibration and target deployment config digests must differ"
            )
        policy_digest = strategy_policy_sha256(
            calibration_config,
            calibration_model,
        )
        if not hmac.compare_digest(
            policy_digest,
            strategy_policy_sha256(
                target_deployment_config,
                target_model,
            ),
        ):
            raise CalibrationArtifactError(
                "calibration and target strategy policy digests must match"
            )
        implementation_digest = implementation_sha256_for_model(
            calibration_model
        )
        trusted_signers = calibration_launch.get(
            "calibration_permit_trusted_signers"
        )
        if not isinstance(trusted_signers, Mapping) or not trusted_signers:
            raise CalibrationArtifactError(
                "calibration permit trusted signer keyring is required"
            )

        self.symbol = symbol
        self.deployment_id = deployment_id
        self.calibration_config = calibration_config
        self.target_deployment_config = target_deployment_config
        self.calibration_config_sha256 = calibration_digest
        self.target_deployment_config_sha256 = target_digest
        self.strategy_policy_sha256 = policy_digest
        self.implementation_sha256 = implementation_digest
        self.trusted_signers = trusted_signers
        self.calibration_base_dir = (
            Path(calibration_config_path).resolve().parent
            if calibration_config_path is not None
            else None
        )
        self.target_base_dir = (
            Path(target_deployment_config_path).resolve().parent
            if target_deployment_config_path is not None
            else None
        )

        self.activations: dict[str, _CalibrationActivation] = {}
        self.reservations: dict[str, _CalibrationReservation] = {}
        self.permit_identities: dict[str, tuple[str, str]] = {}
        self.signed_windows: dict[str, tuple[str, int, int]] = {}
        self.expired_permits: set[str] = set()
        self.send_ids: set[str] = set()
        self.open_permit_id = ""
        self.reserved_order_count = 0
        self.cumulative_notional_microu = 0
        self.last_reserved_exchange_ns = 0
        self.last_expired_exchange_ns = 0
        self.latest_signed_window_end_ns = 0
        self.deployment_start_equity_microu = 0
        self.deployment_start_external_cash_flow_microu = 0
        self.effective_loss_cap_microu = 0
        self.peak_observed_loss_microu = 0
        self.last_bypass_exchange_ns = 0

    def consume(
        self,
        kind: str,
        payload: Mapping[str, Any],
        *,
        seq: int,
        line_number: int,
    ) -> None:
        if kind == CALIBRATION_ACTIVATION_KIND:
            self._activate(payload, seq=seq, line_number=line_number)
        elif kind == CALIBRATION_RESERVATION_KIND:
            self._reserve(payload, seq=seq, line_number=line_number)
        elif kind == CALIBRATION_EXPIRY_KIND:
            self._expire(payload, line_number=line_number)
        elif kind == CALIBRATION_BYPASS_KIND:
            self._bypass(payload, line_number=line_number)

    def _validate_signed_permit(
        self,
        signed_permit: Any,
        permit_sha256: str,
        *,
        validation_ns: int,
        line_number: int,
    ) -> Mapping[str, Any]:
        from infrastructure.rpi_calibration_permit import (
            RpiCalibrationPermitError,
            validate_rpi_calibration_permit,
        )

        try:
            validated = validate_rpi_calibration_permit(
                signed_permit,
                calibration_config=self.calibration_config,
                target_deployment_config=self.target_deployment_config,
                trusted_signers=self.trusted_signers,
                now_utc=datetime.fromtimestamp(
                    validation_ns / 1_000_000_000,
                    tz=timezone.utc,
                ),
                calibration_config_base_dir=self.calibration_base_dir,
                target_deployment_config_base_dir=self.target_base_dir,
            )
        except (RpiCalibrationPermitError, ValueError) as exc:
            raise CalibrationArtifactError(
                "cannot independently validate signed calibration permit at "
                f"line {line_number}: {exc}"
            ) from exc
        if not hmac.compare_digest(
            validated["permit_sha256"],
            permit_sha256,
        ):
            raise CalibrationArtifactError(
                f"signed calibration permit hash mismatch at line {line_number}"
            )
        return validated["permit"]

    def _register_signed_window(
        self,
        *,
        permit_id: str,
        permit_sha256: str,
        not_before_ns: int,
        expires_at_ns: int,
        line_number: int,
    ) -> None:
        signed_identity = (permit_sha256, not_before_ns, expires_at_ns)
        existing = self.signed_windows.get(permit_id)
        if existing is not None:
            if existing != signed_identity:
                raise CalibrationArtifactError(
                    f"signed permit identity changed at line {line_number}"
                )
            return
        if not_before_ns < self.latest_signed_window_end_ns:
            raise CalibrationArtifactError(
                "calibration signed permit validity windows overlap at line "
                f"{line_number}"
            )
        if permit_sha256 in {
            identity[0] for identity in self.signed_windows.values()
        }:
            raise CalibrationArtifactError(
                f"duplicate signed permit hash at line {line_number}"
            )
        self.signed_windows[permit_id] = signed_identity
        self.latest_signed_window_end_ns = expires_at_ns

    def _activate(
        self,
        raw_payload: Mapping[str, Any],
        *,
        seq: int,
        line_number: int,
    ) -> None:
        handle_permit_activation(
            self,
            raw_payload,
            seq=seq,
            line_number=line_number,
        )

    def _reserve(
        self,
        raw_payload: Mapping[str, Any],
        *,
        seq: int,
        line_number: int,
    ) -> None:
        handle_send_reservation(
            self,
            raw_payload,
            seq=seq,
            line_number=line_number,
        )

    def _expire(
        self,
        raw_payload: Mapping[str, Any],
        *,
        line_number: int,
    ) -> None:
        payload = _exact_payload(
            raw_payload,
            _CALIBRATION_EXPIRY_KEYS,
            CALIBRATION_EXPIRY_KIND,
            line_number,
        )
        if payload.get("schema") != CALIBRATION_JOURNAL_SCHEMA:
            raise CalibrationArtifactError(
                f"invalid calibration expiry schema at line {line_number}"
            )
        permit_id = str(payload.get("permit_id", "") or "").strip()
        permit_sha256 = _validated_sha256(
            payload.get("permit_sha256"),
            "expiry permit_sha256",
            line_number,
        )
        deployment_id = str(payload.get("deployment_id", "") or "").strip()
        if (
            not permit_id
            or permit_id in self.expired_permits
            or deployment_id != self.deployment_id
        ):
            raise CalibrationArtifactError(
                f"invalid calibration expiry identity at line {line_number}"
            )
        signed_permit = payload.get("signed_permit")
        if not isinstance(signed_permit, Mapping):
            raise CalibrationArtifactError(
                f"expiry signed_permit must be an object at line {line_number}"
            )
        not_before_ns = _utc_timestamp_to_ns(
            signed_permit.get("not_before_utc"),
            "expiry permit.not_before_utc",
            line_number,
        )
        expires_at_ns = _utc_timestamp_to_ns(
            signed_permit.get("expires_at_utc"),
            "expiry permit.expires_at_utc",
            line_number,
        )
        permit = self._validate_signed_permit(
            signed_permit,
            permit_sha256,
            validation_ns=not_before_ns,
            line_number=line_number,
        )
        permit_identity = {
            "permit_id": permit_id,
            "deployment_id": self.deployment_id,
            "symbol": self.symbol,
            "calibration_config_sha256": (
                self.calibration_config_sha256
            ),
            "target_deployment_config_sha256": (
                self.target_deployment_config_sha256
            ),
            "strategy_policy_sha256": self.strategy_policy_sha256,
            "implementation_sha256": self.implementation_sha256,
        }
        if any(
            payload.get(field) != expected
            or permit.get(field) != expected
            for field, expected in permit_identity.items()
        ):
            raise CalibrationArtifactError(
                f"calibration expiry identity mismatch at line {line_number}"
            )
        self._register_signed_window(
            permit_id=permit_id,
            permit_sha256=permit_sha256,
            not_before_ns=not_before_ns,
            expires_at_ns=expires_at_ns,
            line_number=line_number,
        )
        identity = (permit_sha256, deployment_id)
        if (
            permit_id in self.permit_identities
            and self.permit_identities[permit_id] != identity
        ):
            raise CalibrationArtifactError(
                f"expiry permit identity mismatch at line {line_number}"
            )
        self.permit_identities[permit_id] = identity
        reason = payload.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            raise CalibrationArtifactError(
                f"expiry reason is required at line {line_number}"
            )
        if not isinstance(payload.get("budget_exhausted"), bool):
            raise CalibrationArtifactError(
                f"expiry budget flag is invalid at line {line_number}"
            )
        if (
            _journal_int(
                payload,
                "reserved_order_count",
                line_number,
            )
            != self.reserved_order_count
            or _journal_int(
                payload,
                "cumulative_submitted_notional_microu",
                line_number,
            )
            != self.cumulative_notional_microu
        ):
            raise CalibrationArtifactError(
                f"expiry quota counters mismatch at line {line_number}"
            )
        expired_at_ns = _journal_int(
            payload,
            "expired_at_exchange_ns",
            line_number,
            minimum=1,
        )
        if expired_at_ns < self.last_reserved_exchange_ns:
            raise CalibrationArtifactError(
                f"expiry time moved backwards at line {line_number}"
            )
        activation = self.activations.get(permit_id)
        if self.open_permit_id and self.open_permit_id != permit_id:
            raise CalibrationArtifactError(
                f"expiry does not match the open permit at line {line_number}"
            )
        start_equity = _journal_int(
            payload,
            "deployment_start_equity_microu",
            line_number,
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
        signed_loss_cap = _usdt_to_microu(
            _journal_decimal(
                permit["policy"]["max_calibration_loss_usdt"],
                "expiry permit.policy.max_calibration_loss_usdt",
                line_number,
            ),
            upper_bound=True,
        )
        expected_loss_cap = min(
            self.effective_loss_cap_microu or signed_loss_cap,
            signed_loss_cap,
        )
        if effective_loss_cap != expected_loss_cap:
            raise CalibrationArtifactError(
                f"expiry widened the deployment loss cap at line {line_number}"
            )
        if self.deployment_start_equity_microu:
            if (
                start_equity != self.deployment_start_equity_microu
                or start_cash_flow
                != self.deployment_start_external_cash_flow_microu
            ):
                raise CalibrationArtifactError(
                    f"expiry loss baseline mismatch at line {line_number}"
                )
        elif start_equity != 0 or start_cash_flow != 0:
            raise CalibrationArtifactError(
                f"unused permit expiry invented a loss baseline at line "
                f"{line_number}"
            )
        if peak_observed_loss < self.peak_observed_loss_microu:
            raise CalibrationArtifactError(
                f"expiry peak loss regressed at line {line_number}"
            )
        if activation is not None:
            if self.open_permit_id != permit_id:
                raise CalibrationArtifactError(
                    f"expiry does not close the active permit at line "
                    f"{line_number}"
                )
            self.open_permit_id = ""
        self.effective_loss_cap_microu = effective_loss_cap
        self.peak_observed_loss_microu = peak_observed_loss
        self.expired_permits.add(permit_id)
        self.last_expired_exchange_ns = expired_at_ns

    def _bypass(
        self,
        raw_payload: Mapping[str, Any],
        *,
        line_number: int,
    ) -> None:
        payload = _exact_payload(
            raw_payload,
            _CALIBRATION_BYPASS_KEYS,
            CALIBRATION_BYPASS_KIND,
            line_number,
        )
        if payload.get("schema") != CALIBRATION_JOURNAL_SCHEMA:
            raise CalibrationArtifactError(
                f"invalid calibration bypass schema at line {line_number}"
            )
        bypass_id = str(payload.get("bypass_id", "") or "")
        client_oid = str(payload.get("client_oid", "") or "")
        if (
            not _CLIENT_OID_RE.fullmatch(client_oid)
            or bypass_id != client_oid
            or client_oid in self.send_ids
            or payload.get("reduce_only") is not True
            or payload.get("deployment_id") != self.deployment_id
            or payload.get("symbol") != self.symbol
            or payload.get("side") not in {"BUY", "SELL"}
        ):
            raise CalibrationArtifactError(
                f"invalid calibration emergency bypass at line {line_number}"
            )
        reason = payload.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            raise CalibrationArtifactError(
                f"calibration bypass reason is required at line {line_number}"
            )
        permit_id = str(payload.get("permit_id", "") or "").strip()
        permit_sha256 = _validated_sha256(
            payload.get("permit_sha256"),
            "bypass permit_sha256",
            line_number,
        )
        identity = (permit_sha256, self.deployment_id)
        if (
            not permit_id
            or (
                permit_id in self.permit_identities
                and self.permit_identities[permit_id] != identity
            )
        ):
            raise CalibrationArtifactError(
                f"bypass permit identity mismatch at line {line_number}"
            )
        self.permit_identities[permit_id] = identity
        recorded_at_ns = _journal_int(
            payload,
            "recorded_at_exchange_ns",
            line_number,
            minimum=1,
        )
        if recorded_at_ns <= self.last_bypass_exchange_ns:
            raise CalibrationArtifactError(
                f"bypass time is not monotonic at line {line_number}"
            )
        price = _journal_decimal(payload.get("price"), "price", line_number)
        quantity = _journal_decimal(
            payload.get("quantity"),
            "quantity",
            line_number,
        )
        calculated_notional = int(
            (price * quantity * USDT_MICRO_SCALE).to_integral_value(
                rounding=ROUND_CEILING
            )
        )
        if (
            _journal_int(
                payload,
                "estimated_notional_microu",
                line_number,
                minimum=1,
            )
            != calculated_notional
        ):
            raise CalibrationArtifactError(
                f"bypass notional mismatch at line {line_number}"
            )
        self.send_ids.add(client_oid)
        self.last_bypass_exchange_ns = recorded_at_ns

    def finish(
        self,
        *,
        last_record_kind: str,
        last_record_payload: Mapping[str, Any],
    ) -> None:
        if not self.activations:
            raise CalibrationArtifactError(
                "OMS journal contains no independently verified calibration "
                "permit activation"
            )
        if not self.reservations:
            raise CalibrationArtifactError(
                "OMS journal contains no authorized calibration send "
                "reservation"
            )
        if self.open_permit_id:
            raise CalibrationArtifactError(
                "authorized calibration journal is not sealed: permit "
                f"{self.open_permit_id!r} has no durable expiry"
            )
        unexpired_permits = sorted(
            set(self.activations).difference(self.expired_permits)
        )
        if unexpired_permits:
            raise CalibrationArtifactError(
                "authorized calibration journal is not sealed: activated "
                "permits without durable expiry: "
                + ",".join(unexpired_permits)
            )
        if last_record_kind != "oms_stopped":
            raise CalibrationArtifactError(
                "authorized calibration journal is not sealed: the final "
                "durable record must be oms_stopped"
            )
        if last_record_payload.get("cancel_verified") is not True:
            raise CalibrationArtifactError(
                "authorized calibration journal is not sealed: final "
                "oms_stopped must prove cancel_verified=true"
            )
