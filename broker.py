# ==============================================================================
# CENTRAL QUANT - BROKER BINGX SAFE MODE
# Versão: 2026-07-09-BROKER-DISASTER-STOP-HEDGE-MODE-FIX-V1.1
# Patch adicional: 2026-07-11-REAL-CLOSE-RECONCILIATION-V1 (read-only order/fill/PnL)
# Auditoria CTO: 2026-07-11-BROKER-AUTH-TOKEN-THREAD-SAFETY-V1
#
# Objetivo:
# - Isolar toda comunicação real com a BingX em um único arquivo.
# - Suportar modos PAPER / READY / VERIFY / LIVE.
# - Nunca enviar ordem real se ENABLE_REAL_TRADING=false.
# - Em VERIFY, montar uma prévia completa da ordem: preço, quantidade,
#   precisão detalhada, margin mode, leverage, reduceOnly, clientOrderId, payload e
#   assinatura HMAC, sem enviar a ordem.
# - Em LIVE, enviar automaticamente apenas se EXECUTION_MODE=LIVE,
#   ENABLE_REAL_TRADING=true e BROKER_DRY_RUN=false.
#
# Correções desta versão:
# - Corrige bug "name 'margin' is not defined" em amount_details().
# - Mantém margem/alavancagem por robô via Render.
# - Calcula quantidade pela exposição efetiva = margem * alavancagem.
# - Arredonda campos exibidos para evitar floats como 59.138999999999996.
# - Adiciona Execution Audit Log V1 para registrar previews, bloqueios, erros e ordens reais.
# - Adiciona Hedge Mode Support V2.6: envia positionSide=LONG/SHORT quando habilitado.
# - V2.6.1 Preview Isolation: qualquer VERIFY/DRY_RUN retorna antes de create_order().
# - V2.6.2 Execution Authorization Token: envio real exige token curto gerado pelo Execution Engine.
# - V2.7 Disaster Stop Manager: após MARKET real preenchida, cria stop de desastre na BingX.
# - V2.7.8 / Fix V1.1: em Hedge Mode, disaster stop NÃO envia reduceOnly e mantém positionSide.
# - Adiciona campos de apresentação para VERIFY:
#   margin_usdt_display, leverage_display, planned_exposure_usdt_display,
#   actual_exposure_usdt_display, estimated_margin_after_open_usdt_display,
#   estimated_max_loss_usdt_display.
#
# Variáveis principais no Render:
# - BINGX_API_KEY
# - BINGX_API_SECRET
# - ENABLE_REAL_TRADING=false
# - EXECUTION_MODE=PAPER ou READY ou VERIFY ou LIVE
# - BINGX_DEFAULT_TYPE=swap
# - BINGX_MARGIN_MODE=isolated ou cross
# - DEFAULT_REAL_MARGIN_USDT=20
# - DEFAULT_REAL_LEVERAGE=3
# - <BOT>_REAL_MARGIN_USDT / <BOT>_REAL_LEVERAGE para configuração por robô
# - BINGX_DEFAULT_LEVERAGE=3
# - BINGX_TIMEOUT_MS=15000
# ============================================================================

import hashlib
import secrets
import hmac
import json
import math
import os
import re
import shutil
import time
import threading
from pathlib import Path
from datetime import datetime, timezone, timedelta
from urllib.parse import urlencode

import ccxt
from runtime_drain_v1 import RUNTIME_DRAIN, guard_new_live_entries
from paper_state_storage import append_paper_text, read_paper_tail_lines

from account_client_order_id import (
    ROLE_BREAK_EVEN_STOP,
    ROLE_EMERGENCY_TERMINAL_STOP_CLOSE,
    ROLE_ENTRY,
    ROLE_INITIAL_DISASTER_STOP,
    ROLE_MANAGED_CLOSE,
    ROLE_REPLACEMENT_STOP,
    ROLE_ROLLBACK_STOP,
    ROLE_TP50_CLOSE,
    ROLE_TRAILING_STOP,
    claim_account_client_order_send_authorization,
    normalize_account_client_order_id,
    record_account_client_order_attempt_outcome,
    verify_account_client_order_id_reservation,
)
from account_entry_capacity import AccountEntryCapacityAttempt

TIMEZONE_BR = timezone(timedelta(hours=-3))


# ==============================================================================
# CONFIG / ENV
# ============================================================================

def env_bool(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "sim", "on"}


def _broker_factual_writes_enabled():
    """Return whether a public Broker writer may reach the exchange."""

    return bool(
        str(EXECUTION_MODE or "").upper().strip() == "LIVE"
        and ENABLE_REAL_TRADING
        and not BROKER_DRY_RUN
    )


def validate_broker_client_order_id(value, *, required=False):
    """Validate an exchange clientOrderId without ever truncating it.

    A composed identifier that exceeds the BingX boundary is invalid.  Cutting
    it here would discard entropy and can silently alias two logical orders.
    """
    if value is None:
        if required:
            raise ValueError("client_order_id is required")
        return None
    text = str(value).strip().upper()
    if not text:
        if required:
            raise ValueError("client_order_id is required")
        return None
    if len(text) > BROKER_CLIENT_ORDER_ID_MAX_LENGTH:
        raise ValueError("CLIENT_ORDER_ID_INVALID_LENGTH")
    if not _BROKER_CLIENT_ORDER_ID_PATTERN.fullmatch(text):
        raise ValueError("CLIENT_ORDER_ID_INVALID_CHARACTERS")
    return text


def _broker_account_reservation_verification(
    reservation,
    client_order_id,
    reservation_verifier=None,
):
    """Read the permanent account ledger immediately before an exchange send."""

    verifier = reservation_verifier or verify_account_client_order_id_reservation
    try:
        result = verifier(
            reservation or {}, expected_client_order_id=client_order_id
        )
    except TypeError:
        # Test fakes and legacy injected verifiers may use positional arguments.
        try:
            result = verifier(reservation or {}, client_order_id)
        except Exception as exc:
            return {
                "ok": False,
                "send_allowed": False,
                "status": "CLIENT_ORDER_ID_AUTHORITY_ERROR",
                "client_order_id": client_order_id,
                "persistent": False,
                "error_type": type(exc).__name__,
            }
    except Exception as exc:
        return {
            "ok": False,
            "send_allowed": False,
            "status": "CLIENT_ORDER_ID_AUTHORITY_ERROR",
            "client_order_id": client_order_id,
            "persistent": False,
            "error_type": type(exc).__name__,
        }
    result = dict(result) if isinstance(result, dict) else {}
    try:
        attempt_sequence = int(result.get("attempt_sequence"))
    except (TypeError, ValueError):
        attempt_sequence = None
    verified = bool(
        result.get("ok") is True
        and result.get("send_allowed") is True
        and result.get("status") == "RESERVED_UNIQUE"
        and result.get("persistent") is True
        and result.get("client_order_id_reserved") is True
        and result.get("client_order_id_unique") is True
        and str(result.get("client_order_id") or "").upper() == client_order_id
        and result.get("canonical_operation_id")
        and result.get("attempt_id")
        and result.get("attempt_identity_hash")
        and attempt_sequence is not None
        and attempt_sequence >= 0
    )
    result["attempt_sequence"] = attempt_sequence
    result["ok"] = verified
    result["send_allowed"] = verified
    if not verified:
        result.setdefault("status", "CLIENT_ORDER_ID_RESERVATION_REQUIRED")
    return result


def _broker_account_order_context(
    symbol, order_type, order_side, params, reservation_verification, expected_roles
):
    """Bind one permanent reservation to the factual order about to be sent."""

    verification = (
        reservation_verification
        if isinstance(reservation_verification, dict)
        else {}
    )
    params = params if isinstance(params, dict) else {}
    role = str(verification.get("role") or "").upper().strip()
    reserved_symbol = str(verification.get("symbol") or "").upper().strip()
    requested_symbol = str(symbol or "").upper().strip()
    for fragment in ("/", "-"):
        reserved_symbol = reserved_symbol.replace(fragment, "")
        requested_symbol = requested_symbol.replace(fragment, "")
    if reserved_symbol.endswith(":USDT"):
        reserved_symbol = reserved_symbol[:-5]
    if requested_symbol.endswith(":USDT"):
        requested_symbol = requested_symbol[:-5]

    reserved_order_type = str(
        verification.get("order_type") or ""
    ).upper().strip().replace("-", "_")
    requested_order_type = str(order_type or "").upper().strip().replace("-", "_")
    reserved_side = str(verification.get("side") or "").upper().strip()
    order_side_norm = str(order_side or "").upper().strip()
    position_side = str(
        params.get("positionSide") or params.get("position_side") or ""
    ).upper().strip()
    if position_side in {"BUY", "SELL"}:
        position_side = "LONG" if position_side == "BUY" else "SHORT"
    if role == ROLE_ENTRY:
        factual_position_side = "LONG" if order_side_norm == "BUY" else (
            "SHORT" if order_side_norm == "SELL" else ""
        )
    else:
        factual_position_side = position_side or (
            "LONG" if order_side_norm == "SELL" else (
                "SHORT" if order_side_norm == "BUY" else ""
            )
        )
    allowed_roles = {
        str(value or "").upper().strip() for value in (expected_roles or ())
        if str(value or "").strip()
    }
    checks = {
        "role_matches_writer": bool(role and role in allowed_roles),
        "symbol_matches_writer": bool(
            reserved_symbol and reserved_symbol == requested_symbol
        ),
        "side_matches_writer": bool(
            reserved_side and reserved_side == factual_position_side
        ),
        "order_type_matches_writer": bool(
            reserved_order_type and reserved_order_type == requested_order_type
        ),
        "lifecycle_identity_present": bool(verification.get("lifecycle_id")),
        "attempt_identity_present": bool(
            verification.get("canonical_operation_id")
            and verification.get("attempt_id")
            and verification.get("attempt_identity_hash")
        ),
    }
    failed_checks = [name for name, valid in checks.items() if not valid]
    return {
        "ok": not failed_checks,
        "status": (
            "CLIENT_ORDER_ID_RESERVATION_CONTEXT_MATCH"
            if not failed_checks
            else "CLIENT_ORDER_ID_RESERVATION_CONTEXT_MISMATCH"
        ),
        **checks,
        "failed_checks": failed_checks,
        "role": role or None,
        "symbol": reserved_symbol or None,
        "side": reserved_side or None,
        "order_type": reserved_order_type or None,
        "requested_symbol": requested_symbol or None,
        "requested_position_side": factual_position_side or None,
        "requested_order_type": requested_order_type or None,
    }


def _broker_returned_client_order_id(order):
    order = order if isinstance(order, dict) else {}
    info = order.get("info") if isinstance(order.get("info"), dict) else {}
    observed = []
    for source in (order, info):
        for key in (
            "clientOrderId",
            "clientOrderID",
            "client_order_id",
            "clientOid",
            "client_orderId",
        ):
            value = source.get(key)
            if value not in (None, ""):
                try:
                    normalized = normalize_account_client_order_id(str(value))
                except Exception:
                    normalized = str(value).strip().upper() or None
                if normalized:
                    observed.append(normalized)
    unique = set(observed)
    return observed[0] if len(unique) == 1 else None


def _broker_material_disaster_stop_confirmation(
    order,
    *,
    expected_symbol,
    expected_close_side,
    expected_position_side,
    expected_amount,
    expected_stop_price,
    entry_price,
    allow_missing_trigger=False,
):
    """Validate factual material returned for a newly-created protective stop.

    A successful ``create_order`` response is not protection by itself.  The
    returned order must describe the exact leg, close direction, quantity and
    protective trigger that were requested.  Missing evidence fails closed.
    """

    payload = order if isinstance(order, dict) else {}
    info = payload.get("info") if isinstance(payload.get("info"), dict) else {}

    def values(*keys):
        observed = []
        for source in (payload, info):
            for key in keys:
                value = source.get(key)
                if value not in (None, ""):
                    observed.append(value)
        return observed

    def first(*keys):
        observed = values(*keys)
        return observed[0] if observed else None

    def number(value):
        try:
            if value in (None, "") or isinstance(value, bool):
                return None
            return float(value)
        except (TypeError, ValueError):
            return None

    def truthy(value):
        if isinstance(value, bool):
            return value
        return str(value or "").strip().lower() in {
            "1", "true", "yes", "y", "on",
        }

    def canonical_symbol(value):
        text = str(value or "").upper().strip().replace(":USDT", "")
        return text.replace("/", "").replace("-", "")

    factual_symbols = {
        canonical_symbol(value)
        for value in values("symbol", "contract", "instrument")
        if canonical_symbol(value)
    }
    factual_symbol = next(iter(factual_symbols), "")
    requested_symbol = canonical_symbol(expected_symbol)
    factual_sides = {
        str(value).lower().strip()
        for value in values("side", "orderSide")
        if str(value).strip()
    }
    factual_side = next(iter(factual_sides), "")
    requested_close_side = str(expected_close_side or "").lower().strip()
    factual_position_sides = {
        str(value).upper().strip()
        for value in values("positionSide", "position_side", "posSide")
        if str(value).strip()
    }
    factual_position_side = next(iter(factual_position_sides), "")
    requested_position_side = str(expected_position_side or "").upper().strip()

    type_values = {
        str(value).upper().strip()
        for value in values("type", "orderType", "planType", "triggerOrderType")
        if value not in (None, "")
    }
    stop_loss_prices = [
        number(value)
        for value in values("stopLossPrice", "stop_loss_price")
        if number(value) is not None
    ]
    take_profit_prices = [
        number(value)
        for value in values("takeProfitPrice", "take_profit_price")
        if number(value) is not None
    ]
    raw_trigger_values = values(
        "stopLossPrice", "stop_loss_price", "stopPrice", "triggerPrice"
    )
    trigger_prices = [
        number(value)
        for value in raw_trigger_values
        if number(value) is not None
    ]
    factual_amounts = [
        number(value)
        for value in values("amount", "origQty", "quantity", "qty", "orderQty")
        if number(value) is not None
    ]
    stop_loss_price = stop_loss_prices[0] if stop_loss_prices else None
    take_profit_price = take_profit_prices[0] if take_profit_prices else None
    trigger_price = trigger_prices[0] if trigger_prices else None
    factual_amount = factual_amounts[0] if factual_amounts else None
    requested_amount = number(expected_amount)
    requested_stop_price = number(expected_stop_price)
    factual_entry_price = number(entry_price)

    take_profit_evidence_present = bool(
        take_profit_price is not None
        or any(
            "TAKE_PROFIT" in value or "TAKEPROFIT" in value
            for value in type_values
        )
    )
    stop_loss_evidence_present = bool(
        stop_loss_price is not None
        or any(
            value in {"STOP", "STOP_MARKET", "STOP_LOSS", "TRIGGER_MARKET"}
            or ("STOP" in value and "TAKE_PROFIT" not in value)
            for value in type_values
        )
    )

    symbol_matches = bool(
        factual_symbols and factual_symbols == {requested_symbol}
    )
    close_side_matches = bool(
        factual_sides and factual_sides == {requested_close_side}
    )
    if requested_position_side:
        position_side_matches = bool(
            factual_position_sides
            and factual_position_sides == {requested_position_side}
        )
        close_semantics_valid = position_side_matches
    else:
        position_side_matches = not factual_position_sides or factual_position_sides <= {
            "BOTH", "NET"
        }
        close_semantics_valid = bool(
            any(truthy(value) for value in values("reduceOnly", "reduce_only"))
            or any(
                truthy(value)
                for value in values("closePosition", "close_position", "closeAll")
            )
        )

    trigger_present = bool(trigger_price is not None and trigger_price > 0)
    trigger_matches_requested = bool(
        trigger_prices
        and requested_stop_price is not None
        and all(
            abs(value - requested_stop_price)
            <= max(1e-12, abs(requested_stop_price) * 1e-8)
            for value in trigger_prices
        )
    )
    if factual_entry_price is None or factual_entry_price <= 0:
        trigger_direction_valid = False
    elif requested_position_side == "SHORT" or requested_close_side == "buy":
        trigger_direction_valid = bool(
            trigger_present and trigger_price > factual_entry_price
        )
    else:
        trigger_direction_valid = bool(
            trigger_present and trigger_price < factual_entry_price
        )

    quantity_matches = bool(
        factual_amounts
        and requested_amount is not None
        and requested_amount > 0
        and all(
            abs(value - requested_amount)
            <= max(1e-12, abs(requested_amount) * 1e-8)
            for value in factual_amounts
        )
    )
    recognized_stop_types = {"STOP", "STOP_MARKET", "STOP_LOSS", "TRIGGER_MARKET"}
    explicit_stop_types = type_values & recognized_stop_types
    conflicting_types = type_values - recognized_stop_types - {"MARKET"}
    type_valid = bool(
        stop_loss_evidence_present
        and explicit_stop_types
        and not conflicting_types
        and not take_profit_evidence_present
    )

    trigger_attestation_from_creation = bool(
        allow_missing_trigger and not raw_trigger_values
    )
    checks = {
        "symbol_matches": symbol_matches,
        "close_side_matches": close_side_matches,
        "position_side_matches": position_side_matches,
        "close_semantics_valid": close_semantics_valid,
        "type_valid": type_valid,
        "trigger_present": trigger_present or trigger_attestation_from_creation,
        "trigger_matches_requested": trigger_matches_requested or trigger_attestation_from_creation,
        "trigger_direction_valid": trigger_direction_valid or trigger_attestation_from_creation,
        "quantity_matches": quantity_matches,
    }
    failed_checks = [name for name, valid in checks.items() if not valid]
    return {
        "materially_valid": not failed_checks,
        **checks,
        "failed_checks": failed_checks,
        "factual_symbol": factual_symbol or None,
        "factual_side": factual_side or None,
        "factual_position_side": factual_position_side or None,
        "factual_amount": factual_amount,
        "factual_trigger_price": trigger_price,
        "factual_symbols": sorted(factual_symbols),
        "factual_sides": sorted(factual_sides),
        "factual_position_sides": sorted(factual_position_sides),
        "factual_amounts": factual_amounts,
        "factual_trigger_prices": trigger_prices,
        "type_values": sorted(type_values),
        "stop_loss_evidence_present": stop_loss_evidence_present,
        "take_profit_evidence_present": take_profit_evidence_present,
        "trigger_attestation_from_creation": trigger_attestation_from_creation,
    }


def validate_entry_fill_for_disaster_stop(
    order,
    *,
    expected_order_id,
    expected_client_order_id,
    expected_symbol,
    expected_side,
    expected_amount,
):
    """Require exact, internally consistent full-fill evidence before sizing a stop."""
    payload = order if isinstance(order, dict) else {}
    info = payload.get("info") if isinstance(payload.get("info"), dict) else {}

    def observed(*keys):
        values = []
        for source in (payload, info):
            for key in keys:
                value = source.get(key)
                if value not in (None, ""):
                    values.append(value)
        return values

    def number(value):
        try:
            if value in (None, "") or isinstance(value, bool):
                return None
            parsed = float(value)
            return parsed if math.isfinite(parsed) else None
        except (TypeError, ValueError):
            return None

    def canonical_symbol(value):
        return (
            str(value or "").upper().strip().replace(":USDT", "")
            .replace("/", "").replace("-", "")
        )

    order_ids = {
        str(value).strip()
        for value in observed("id", "orderId", "order_id")
    }
    client_ids = {
        str(value).strip()
        for value in observed("clientOrderId", "client_order_id", "clientId")
    }
    symbols = {
        canonical_symbol(value)
        for value in observed("symbol", "contract", "instrument")
        if canonical_symbol(value)
    }
    sides = {
        str(value).lower().strip()
        for value in observed("side", "orderSide")
        if str(value).strip()
    }
    statuses = {
        str(payload.get("status")).lower().strip()
    } if payload.get("status") not in (None, "") else set()
    raw_statuses = {
        str(value).upper().strip()
        for value in observed("orderStatus", "order_status", "raw_status")
        if str(value).strip()
    }
    if info.get("status") not in (None, ""):
        raw_statuses.add(str(info["status"]).upper().strip())

    requested_amount = number(expected_amount)

    def numeric_observations(*keys):
        values = []
        malformed = False
        for value in observed(*keys):
            parsed = number(value)
            if parsed is None:
                malformed = True
            else:
                values.append(parsed)
        return values, not malformed

    amounts, amounts_well_formed = numeric_observations(
        "amount", "origQty", "quantity", "qty", "orderQty"
    )
    fills, fills_well_formed = numeric_observations(
        "filled", "executedQty", "filledQty", "executed_quantity", "cumExecQty", "z"
    )
    averages, averages_well_formed = numeric_observations(
        "average", "avgPrice", "ap"
    )
    normalized_alias_status = payload.get("numeric_aliases_well_formed")
    if isinstance(normalized_alias_status, dict):
        amounts_well_formed = (
            amounts_well_formed
            and normalized_alias_status.get("amount") is True
        )
        fills_well_formed = (
            fills_well_formed
            and normalized_alias_status.get("filled") is True
        )
        averages_well_formed = (
            averages_well_formed
            and normalized_alias_status.get("average") is True
        )

    def all_match(values, expected):
        return bool(
            expected is not None
            and expected > 0
            and values
            and all(
                abs(value - expected) <= max(1e-12, abs(expected) * 1e-8)
                for value in values
            )
        )

    checks = {
        "exact_order_id": order_ids == {str(expected_order_id).strip()},
        "exact_client_order_id": client_ids == {str(expected_client_order_id).strip()},
        "exact_symbol": symbols == {canonical_symbol(expected_symbol)},
        "exact_side": sides == {str(expected_side or "").lower().strip()},
        "terminal_status": statuses == {"closed"}
        and (not raw_statuses or raw_statuses <= {"FILLED", "CLOSED", "FULLY_FILLED", "ALL_FILLED", "FINISHED"}),
        "requested_amount_consistent": (
            amounts_well_formed and all_match(amounts, requested_amount)
        ),
        "full_fill_confirmed": (
            fills_well_formed and all_match(fills, requested_amount)
        ),
        "average_price_confirmed": bool(
            averages_well_formed
            and averages
            and all(value > 0 for value in averages)
            and all(
                abs(value - averages[0]) <= max(1e-12, abs(averages[0]) * 1e-8)
                for value in averages
            )
        ),
    }
    ok = all(checks.values())
    return {
        "ok": ok,
        "status": "ENTRY_FILL_CONFIRMED" if ok else "ENTRY_FILL_EVIDENCE_UNVERIFIED",
        **checks,
        "failed_checks": [name for name, valid in checks.items() if not valid],
        "filled": fills[0] if fills else None,
        "average": averages[0] if averages else None,
    }


def _create_order_with_reserved_attempt(
    ex,
    symbol,
    order_type,
    side,
    amount,
    price,
    params,
    *,
    client_order_id_reservation,
    expected_reservation_roles,
    client_order_id_reservation_verifier=None,
    send_state=None,
    exchange_client_order_id_supported=True,
):
    """The sole raw ``create_order`` boundary for Central-managed orders."""

    # Defense in depth: even if a caller bypasses its public mode guard, this
    # sole exchange-write boundary must independently fail closed. Check before
    # consuming the persistent one-shot send authorization.
    if not _broker_factual_writes_enabled():
        return {
            "ok": False,
            "status": "BROKER_WRITE_MODE_DISABLED",
            "sent": False,
            "send_attempted": False,
            "send_outcome_unknown": False,
            "create_returned": False,
        }

    send_state = send_state if isinstance(send_state, dict) else {}
    params = dict(params or {})

    def persist_attempt_outcome(
        outcome_state, *, reason=None, failure_phase=None
    ):
        """Persist the material send outcome without changing the send fact."""

        try:
            outcome_kwargs = {"outcome_state": outcome_state}
            if reason not in (None, ""):
                outcome_kwargs["reason"] = str(reason)[:120]
            if failure_phase not in (None, ""):
                outcome_kwargs["failure_phase"] = str(failure_phase)[:80]
            outcome = record_account_client_order_attempt_outcome(
                client_order_id_reservation or {}, **outcome_kwargs
            )
        except Exception as exc:
            outcome = {
                "ok": False,
                "status": "ATTEMPT_OUTCOME_PERSISTENCE_ERROR",
                "persistent": False,
                "id_released": False,
                "error_type": type(exc).__name__,
            }
        outcome = dict(outcome) if isinstance(outcome, dict) else {}
        materially_persisted = bool(
            outcome.get("ok") is True and outcome.get("persistent") is True
        )
        outcome["ok"] = materially_persisted
        outcome["persistent"] = materially_persisted
        outcome["materially_persisted"] = materially_persisted
        outcome["requested_outcome_state"] = outcome_state
        outcome["reconciliation_required"] = bool(
            outcome.get("reconciliation_required") or not materially_persisted
        )
        if not materially_persisted:
            outcome.setdefault("status", "ATTEMPT_OUTCOME_PERSISTENCE_ERROR")
        return outcome
    raw_client_order_id = (
        params.get("clientOrderId")
        or params.get("clientOrderID")
        or params.get("client_order_id")
    )
    try:
        exact_client_order_id = validate_broker_client_order_id(
            raw_client_order_id, required=True
        )
    except Exception as exc:
        return {
            "ok": False,
            "status": str(exc)
            if str(exc).startswith("CLIENT_ORDER_ID_")
            else "CLIENT_ORDER_ID_REQUIRED",
            "sent": False,
            "send_attempted": False,
            "send_outcome_unknown": False,
            "client_order_id": None,
            "error_type": type(exc).__name__,
        }
    params["clientOrderId"] = exact_client_order_id
    params.pop("clientOrderID", None)
    params.pop("client_order_id", None)
    verification = _broker_account_reservation_verification(
        client_order_id_reservation,
        exact_client_order_id,
        reservation_verifier=client_order_id_reservation_verifier,
    )
    if not verification.get("ok"):
        return {
            "ok": False,
            "status": verification.get("status")
            or "CLIENT_ORDER_ID_RESERVATION_REQUIRED",
            "sent": False,
            "send_attempted": False,
            "send_outcome_unknown": False,
            "client_order_id": exact_client_order_id,
            "client_order_id_reserved": False,
            "client_order_id_unique": False,
            "reservation_verification": verification,
        }
    context_verification = _broker_account_order_context(
        symbol,
        order_type,
        side,
        params,
        verification,
        expected_reservation_roles,
    )
    if not context_verification.get("ok"):
        outcome_persistence = persist_attempt_outcome(
            "PRE_SEND_FAILED_ATTEMPT_CONSUMED",
            reason=context_verification.get("status")
            or "CLIENT_ORDER_ID_RESERVATION_CONTEXT_MISMATCH",
            failure_phase="PRE_SEND_CONTEXT_VALIDATION",
        )
        return {
            "ok": False,
            "status": context_verification.get("status"),
            "sent": False,
            "send_attempted": False,
            "send_outcome_unknown": False,
            "client_order_id": exact_client_order_id,
            "client_order_id_reserved": True,
            "client_order_id_unique": True,
            "reservation_verification": verification,
            "reservation_context": context_verification,
            "reconciliation_required": True,
            "attempt_outcome_persistent": outcome_persistence.get(
                "materially_persisted"
            ) is True,
            "attempt_outcome_persistence_ok": outcome_persistence.get(
                "materially_persisted"
            ) is True,
            "attempt_outcome_persistence": outcome_persistence,
        }
    try:
        send_claim = claim_account_client_order_send_authorization(
            client_order_id_reservation or {},
            expected_client_order_id=exact_client_order_id,
        )
    except Exception as exc:
        send_claim = {
            "ok": False,
            "send_allowed": False,
            "send_claimed": False,
            "status": "CLIENT_ORDER_SEND_CLAIM_AUTHORITY_ERROR",
            "client_order_id": exact_client_order_id,
            "persistent": False,
            "reconciliation_required": True,
            "error_type": type(exc).__name__,
        }
    claim_verified = bool(
        isinstance(send_claim, dict)
        and send_claim.get("ok") is True
        and send_claim.get("send_allowed") is True
        and send_claim.get("send_claimed") is True
        and send_claim.get("status") == "SEND_CLAIMED"
        and send_claim.get("persistent") is True
        and str(send_claim.get("client_order_id") or "").upper()
        == exact_client_order_id
        and send_claim.get("canonical_operation_id")
        == verification.get("canonical_operation_id")
        and send_claim.get("attempt_id") == verification.get("attempt_id")
        and send_claim.get("attempt_identity_hash")
        == verification.get("attempt_identity_hash")
        and send_claim.get("attempt_sequence")
        == verification.get("attempt_sequence")
        and send_claim.get("attempt_disposition") == "SEND_CLAIMED"
    )
    if not claim_verified:
        claim_status = (send_claim or {}).get("status")
        if bool(
            isinstance(send_claim, dict)
            and send_claim.get("ok") is True
            and send_claim.get("send_claimed") is True
        ):
            claim_status = "CLIENT_ORDER_SEND_CLAIM_CONTEXT_MISMATCH"
        return {
            "ok": False,
            "status": claim_status or "CLIENT_ORDER_SEND_CLAIM_REQUIRED",
            "sent": False,
            "send_attempted": False,
            "send_outcome_unknown": False,
            "client_order_id": exact_client_order_id,
            "client_order_id_reserved": True,
            "client_order_id_unique": True,
            "send_claimed": bool((send_claim or {}).get("send_claimed")),
            "reconciliation_required": bool(
                (send_claim or {}).get("reconciliation_required")
            ),
            "reservation_verification": verification,
            "send_claim": send_claim,
        }

    # Entries reserve account-wide capacity durably before crossing the sole
    # exchange-write boundary. Management/reduce-only orders do not consume an
    # entry slot. This coordinates this service's writers; it is not an
    # exchange-atomic reservation, so uncertain sends remain reserved.
    entry_capacity = None
    entry_capacity_context_open = False
    entry_capacity_result = None
    expected_roles = {
        str(value or "").upper().strip()
        for value in (expected_reservation_roles or ())
    }
    if ROLE_ENTRY in expected_roles:
        capacity_attempt_identity = {
            "canonical_operation_id": verification.get("canonical_operation_id"),
            "attempt_id": verification.get("attempt_id"),
            "attempt_sequence": verification.get("attempt_sequence"),
            "client_order_id": exact_client_order_id,
        }
        capacity_attempt_id = hashlib.sha256(
            json.dumps(
                capacity_attempt_identity,
                sort_keys=True,
                ensure_ascii=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest().upper()

        def read_positions_snapshot():
            return _broker_rpg_v1_open_positions_count(ex)

        def read_open_orders_snapshot():
            all_orders = []
            # BingX exposes TWAP open orders through the same CCXT method but
            # a separate endpoint. Both snapshots are required before entry.
            for query in ({}, {"twap": True}):
                try:
                    orders = ex.fetch_open_orders(params=query)
                except Exception:
                    return {"ok": False, "orders": None}
                if not isinstance(orders, (list, tuple)) or any(
                    not isinstance(item, dict) for item in orders
                ):
                    return {"ok": False, "orders": None}
                all_orders.extend(orders)
                if len(all_orders) > 100:
                    return {"ok": False, "orders": None}
            return {"ok": True, "orders": all_orders}

        def read_exact_order_snapshot(order_id, requested_symbol):
            try:
                order = ex.fetch_order(order_id, requested_symbol)
            except Exception:
                return {"ok": False, "order": None}
            if not isinstance(order, dict):
                return {"ok": False, "order": None}
            return {"ok": True, "order": order}

        entry_capacity = AccountEntryCapacityAttempt(
            {
                "client_order_id": exact_client_order_id,
                "attempt_id": capacity_attempt_id,
                "symbol": verification.get("symbol") or symbol,
                "side": verification.get("side"),
            },
            max_open_positions=BROKER_REAL_PILOT_MAX_OPEN_POSITIONS,
            position_snapshot_reader=read_positions_snapshot,
            open_orders_snapshot_reader=read_open_orders_snapshot,
            order_snapshot_reader=read_exact_order_snapshot,
            data_dir=CENTRAL_DATA_DIR,
            require_mount=True,
        )
        entry_capacity.__enter__()
        entry_capacity_context_open = True
        entry_capacity_result = dict(entry_capacity.result)
        if not entry_capacity.allowed:
            try:
                entry_capacity.__exit__(None, None, None)
            finally:
                entry_capacity_context_open = False
            reason = entry_capacity_result.get("status") or "ACCOUNT_ENTRY_CAPACITY_BLOCKED"
            outcome_persistence = persist_attempt_outcome(
                "PRE_SEND_FAILED_ATTEMPT_CONSUMED",
                reason=reason,
                failure_phase="ACCOUNT_ENTRY_CAPACITY",
            )
            return {
                "ok": False,
                "status": reason,
                "sent": False,
                "send_attempted": False,
                "send_outcome_unknown": False,
                "client_order_id": exact_client_order_id,
                "client_order_id_reserved": True,
                "client_order_id_unique": True,
                "send_claimed": True,
                "reservation_verification": verification,
                "reservation_context": context_verification,
                "send_claim": send_claim,
                "entry_capacity": entry_capacity_result,
                "attempt_outcome_persistent": outcome_persistence.get(
                    "materially_persisted"
                ) is True,
                "attempt_outcome_persistence": outcome_persistence,
                "reconciliation_required": True,
            }

    send_state.update(
        {
            "phase": "SEND_CLAIMED_PRE_CREATE",
            "send_claimed": True,
            "send_claim": send_claim,
            "send_attempted": True,
            "create_returned": False,
            "client_order_id": exact_client_order_id,
        }
    )
    send_state["phase"] = "CREATE_ORDER_CALL"
    create_call_started = False
    try:
        exchange_params = dict(params)
        if exchange_client_order_id_supported is False:
            # Keep the durable internal reservation, but do not send an
            # unsupported clientOrderId field to this exchange order family.
            exchange_params.pop("clientOrderId", None)
            exchange_params.pop("clientOrderID", None)
            exchange_params.pop("client_order_id", None)
        create_call_started = True
        order = ex.create_order(
            symbol, order_type, side, amount, price, exchange_params
        )
    except Exception:
        if entry_capacity is not None:
            if create_call_started:
                entry_capacity.mark_unknown()
            else:
                entry_capacity.release_pre_send()
            if entry_capacity_context_open:
                entry_capacity.__exit__(None, None, None)
                entry_capacity_context_open = False
        outcome_persistence = persist_attempt_outcome(
            "CREATE_ORDER_OUTCOME_UNKNOWN"
        )
        send_state.update(
            {
                "phase": "CREATE_ORDER_OUTCOME_UNKNOWN",
                "send_outcome_unknown": True,
                "attempt_outcome_persistent": outcome_persistence.get(
                    "materially_persisted"
                ) is True,
                "attempt_outcome_persistence_ok": outcome_persistence.get(
                    "materially_persisted"
                ) is True,
                "reconciliation_required": True,
                "attempt_outcome_persistence": outcome_persistence,
            }
        )
        raise
    send_state.update(
        {
            "phase": "POST_CREATE_RETURN",
            "create_returned": True,
            "send_outcome_unknown": False,
        }
    )
    returned_client_order_id = _broker_returned_client_order_id(order)
    entry_capacity_acknowledged = None
    if entry_capacity is not None:
        returned_order_id = order.get("id") if isinstance(order, dict) else None
        try:
            entry_capacity_acknowledged = entry_capacity.acknowledge(
                order_id=returned_order_id,
                returned_identity_matches=(
                    returned_client_order_id == exact_client_order_id
                ),
            )
        except Exception:
            entry_capacity.mark_unknown()
            entry_capacity_acknowledged = False
        entry_capacity_result = dict(entry_capacity.result)
        if entry_capacity_context_open:
            entry_capacity.__exit__(None, None, None)
            entry_capacity_context_open = False
        entry_capacity_result = dict(entry_capacity.result)
    entry_capacity_persistence_degraded = bool(
        entry_capacity is not None and entry_capacity_acknowledged is not True
    )
    outcome_persistence = persist_attempt_outcome("ACKNOWLEDGED")
    outcome_persisted = bool(
        outcome_persistence.get("materially_persisted") is True
    )
    reconciliation_required = bool(
        not outcome_persisted or entry_capacity_persistence_degraded
    )
    send_state.update(
        {
            "attempt_outcome_persistence": outcome_persistence,
            "attempt_outcome_persistent": outcome_persisted,
            "attempt_outcome_persistence_ok": outcome_persisted,
            "entry_capacity_persistence_degraded": (
                entry_capacity_persistence_degraded
            ),
            "reconciliation_required": reconciliation_required,
        }
    )
    return {
        "ok": outcome_persisted,
        "status": (
            "CREATE_ORDER_RETURNED_OUTCOME_PERSISTENCE_ERROR"
            if not outcome_persisted
            else "CREATE_ORDER_RETURNED_CAPACITY_PERSISTENCE_ERROR"
            if entry_capacity_persistence_degraded
            else "CREATE_ORDER_RETURNED"
        ),
        "sent": True,
        "send_attempted": True,
        "send_outcome_unknown": False,
        "order": order,
        "client_order_id": exact_client_order_id,
        "client_order_id_reserved": True,
        "client_order_id_unique": True,
        "send_claimed": True,
        "attempt_outcome_persistent": outcome_persisted,
        "attempt_outcome_persistence_ok": outcome_persisted,
        "reconciliation_required": reconciliation_required,
        "reservation_verification": verification,
        "reservation_context": context_verification,
        "send_claim": send_claim,
        "attempt_outcome_persistence": outcome_persistence,
        "entry_capacity": entry_capacity_result,
        "entry_capacity_acknowledged": entry_capacity_acknowledged,
        "entry_capacity_persistence_degraded": (
            entry_capacity_persistence_degraded
        ),
        "returned_client_order_id": returned_client_order_id,
        "returned_client_order_id_matches": bool(
            returned_client_order_id == exact_client_order_id
        ),
    }


BINGX_API_KEY = os.environ.get("BINGX_API_KEY") or os.environ.get("BINGX_KEY")
BINGX_API_SECRET = os.environ.get("BINGX_API_SECRET") or os.environ.get("BINGX_SECRET")
BINGX_DEFAULT_TYPE = os.environ.get("BINGX_DEFAULT_TYPE", "swap")
BINGX_MARGIN_MODE = os.environ.get("BINGX_MARGIN_MODE", "isolated")
BINGX_DEFAULT_LEVERAGE = int(os.environ.get("BINGX_DEFAULT_LEVERAGE", os.environ.get("DEFAULT_REAL_LEVERAGE", "3")))
DEFAULT_REAL_MARGIN_USDT = float(
    os.environ.get(
        "DEFAULT_REAL_MARGIN_USDT",
        os.environ.get("REAL_TRADING_MARGIN_USDT", os.environ.get("REAL_TRADING_MAX_NOTIONAL_USDT", "20")),
    )
)
DEFAULT_REAL_LEVERAGE = int(
    os.environ.get("DEFAULT_REAL_LEVERAGE", os.environ.get("REAL_TRADING_LEVERAGE", str(BINGX_DEFAULT_LEVERAGE)))
)
BINGX_TIMEOUT_MS = int(os.environ.get("BINGX_TIMEOUT_MS", "15000"))
ENABLE_REAL_TRADING = env_bool("ENABLE_REAL_TRADING", False)
EXECUTION_MODE = os.environ.get("EXECUTION_MODE", "PAPER").strip().upper()


def _broker_dry_run_enabled(value) -> bool:
    """Stay in dry-run unless the operator explicitly supplies false."""

    if value is None:
        return True
    return str(value).strip().lower() not in {
        "0", "false", "no", "nao", "não", "off",
    }


# Missing or malformed configuration must not inherit permission to write.
BROKER_DRY_RUN = _broker_dry_run_enabled(os.environ.get("BROKER_DRY_RUN"))

# Automatic Broker Preview Firewall V1
# Bloqueia previews automáticos no broker para bots específicos quando o envio real não está habilitado.
# Objetivo: impedir que sinais automáticos como PREDATOR gerem BROKER_PREVIEW_ISOLATED/DRY_RUN em /live.
BROKER_AUTO_PREVIEW_FIREWALL_ENABLED = env_bool("BROKER_AUTO_PREVIEW_FIREWALL_ENABLED", True)
BROKER_BLOCK_AUTOMATIC_PREVIEW_BOTS = {
    x.strip().upper()
    for x in os.environ.get("BROKER_BLOCK_AUTOMATIC_PREVIEW_BOTS", os.environ.get("PREDATOR_BROKER_PREVIEW_BLOCK_BOTS", "PREDATOR")).split(",")
    if x.strip()
}
BROKER_AUTO_PREVIEW_FIREWALL_STATUS = os.environ.get("BROKER_AUTO_PREVIEW_FIREWALL_STATUS", "AUTO_BROKER_PREVIEW_BLOCKED").strip().upper()


# Real Pilot Guard V1 — trava final no broker antes de create_order().
# Mesmo que algum robô chame broker.place_market_order direto, o envio real só passa
# se o piloto real estiver armado, o bot estiver na whitelist e o tamanho estiver dentro do limite.
BROKER_REAL_PILOT_GUARD_ENABLED = env_bool("BROKER_REAL_PILOT_GUARD_ENABLED", env_bool("CENTRAL_REAL_PILOT_GUARD_ENABLED", True))
BROKER_REAL_PILOT_FAIL_CLOSED = env_bool("BROKER_REAL_PILOT_FAIL_CLOSED", True)
BROKER_REAL_PILOT_ALLOW_REDUCE_ONLY_ALWAYS = env_bool("BROKER_REAL_PILOT_ALLOW_REDUCE_ONLY_ALWAYS", True)
BROKER_REAL_PILOT_MIN_FREE_DISK_BYTES = 256 * 1024 * 1024
BROKER_PAPER_MIN_FREE_DISK_BYTES = 256 * 1024 * 1024
BROKER_REAL_PILOT_ALLOWED_BOTS = {
    x.strip().upper()
    for x in os.environ.get(
        "BROKER_REAL_PILOT_ALLOWED_BOTS",
        os.environ.get("CENTRAL_REAL_PILOT_ALLOWED_BOTS", os.environ.get("REAL_PILOT_ALLOWED_BOTS", "FALCON")),
    ).split(",")
    if x.strip()
}
BROKER_REAL_PILOT_ALLOWED_SYMBOLS = {
    x.strip().upper().replace("/USDT:USDT", "USDT").replace("/USDT", "USDT").replace(":USDT", "").replace("-", "")
    for x in os.environ.get(
        "BROKER_REAL_PILOT_ALLOWED_SYMBOLS",
        os.environ.get("CENTRAL_REAL_PILOT_ALLOWED_SYMBOLS", os.environ.get("REAL_PILOT_ALLOWED_SYMBOLS", "*")),
    ).split(",")
    if x.strip()
}
BROKER_REAL_PILOT_MAX_NOTIONAL_USDT = float(os.environ.get(
    "BROKER_REAL_PILOT_MAX_NOTIONAL_USDT",
    os.environ.get("CENTRAL_REAL_PILOT_MAX_NOTIONAL_USDT", os.environ.get("REAL_PILOT_MAX_NOTIONAL_USDT", "20")),
))
BROKER_REAL_PILOT_MAX_OPEN_POSITIONS = int(float(os.environ.get(
    "BROKER_REAL_PILOT_MAX_OPEN_POSITIONS",
    os.environ.get("CENTRAL_REAL_PILOT_MAX_OPEN_POSITIONS", os.environ.get("REAL_PILOT_MAX_OPEN_POSITIONS", "1")),
)))

# Hedge Mode:
# - AUTO/true: envia positionSide=LONG/SHORT nas ordens.
# - false/oneway: não envia positionSide.
# Para sua conta BingX atual, o erro 109400 indicou Hedge Mode ativo.
BINGX_POSITION_MODE = os.environ.get("BINGX_POSITION_MODE", os.environ.get("BINGX_HEDGE_MODE", "HEDGE")).strip().upper()
BINGX_HEDGE_MODE_ENABLED = env_bool("BINGX_HEDGE_MODE_ENABLED", BINGX_POSITION_MODE in {"HEDGE", "HEDGED", "DUAL", "TRUE", "YES", "1", "ON"})

# Execution Authorization Token:
# - Em LIVE real, o broker só chama create_order() se receber um token válido.
# - O token é gerado pelo Execution Engine e expira rapidamente.
# - Preview/VERIFY/DRY_RUN não exige token porque nunca chama create_order().
EXECUTION_AUTH_TOKEN_ENABLED = env_bool("EXECUTION_AUTH_TOKEN_ENABLED", True)
EXECUTION_AUTH_TOKEN_TTL_SECONDS = int(os.environ.get("EXECUTION_AUTH_TOKEN_TTL_SECONDS", "30"))
_EXECUTION_AUTH_TOKENS = {}
_EXECUTION_AUTH_TOKENS_LOCK = threading.RLock()
BROKER_AUTH_TOKEN_THREAD_SAFETY_VERSION = "2026-07-11-BROKER-AUTH-TOKEN-THREAD-SAFETY-V1"

# Disaster Stop Manager V2.7
DISASTER_STOP_ENABLED = env_bool("DISASTER_STOP_ENABLED", True)
DISASTER_STOP_REQUIRE_FOR_LIVE = env_bool("DISASTER_STOP_REQUIRE_FOR_LIVE", True)
DISASTER_STOP_WORKING_TYPE = os.environ.get("DISASTER_STOP_WORKING_TYPE", "MARK_PRICE").strip().upper()
DISASTER_STOP_PRICE_BUFFER_PCT = float(os.environ.get("DISASTER_STOP_PRICE_BUFFER_PCT", "0"))
DISASTER_STOP_CLIENT_SUFFIX = os.environ.get("DISASTER_STOP_CLIENT_SUFFIX", "-DS")
BROKER_CLIENT_ORDER_ID_MAX_LENGTH = 32
_BROKER_CLIENT_ORDER_ID_PATTERN = re.compile(r"^[A-Z0-9_-]{1,32}$")

# Broker Disaster Stop Hedge Mode Fix V1.1
# BingX em Hedge Mode rejeita reduceOnly em ordens STOP/STOP_MARKET.
# Portanto, para disaster stop em Hedge Mode, removemos reduceOnly e preservamos positionSide=LONG/SHORT.
DISASTER_STOP_HEDGE_MODE_FIX_VERSION = "2026-07-09-BROKER-DISASTER-STOP-HEDGE-MODE-FIX-V1.1"
_LAST_DISASTER_STOP_ERROR = None
_LAST_DISASTER_STOP_PAYLOAD_SANITIZED = None
_LAST_DISASTER_STOP_RESULT = None

# Endpoint usado apenas para prévia/assinatura no VERIFY.
# O envio real continua usando ccxt.create_order(), pois é mais seguro e padronizado.
BINGX_SWAP_ORDER_ENDPOINT = "/openApi/swap/v2/trade/order"

# Log local/persistente de execução. A Central lê este arquivo em /live, /sync e /executions.
# V2.7.4: por padrão usa CENTRAL_DATA_DIR para sobreviver melhor a restarts/deploys no Render.
CENTRAL_DATA_DIR = Path(os.environ.get("CENTRAL_DATA_DIR", os.environ.get("DATA_DIR", "/data")))
BROKER_LEGACY_EXECUTIONS_LOG_FILE = Path("daily_history") / "executions_log.jsonl"
BROKER_LEGACY_AUDIT_LOG_FILE = Path("daily_history") / "execution_audit_log.jsonl"
EXECUTIONS_LOG_FILE = os.environ.get("EXECUTIONS_LOG_FILE", str(CENTRAL_DATA_DIR / "broker_executions_log.jsonl"))
EXECUTIONS_LOG_MAX_READ = int(os.environ.get("EXECUTIONS_LOG_MAX_READ", "50"))

# Audit log persistente/estruturado para rastrear toda tentativa de execução.
# Diferente do log operacional, este arquivo é pensado para auditoria posterior.
EXECUTION_AUDIT_LOG_FILE = os.environ.get("EXECUTION_AUDIT_LOG_FILE", str(CENTRAL_DATA_DIR / "broker_execution_audit_log.jsonl"))
EXECUTION_AUDIT_LOG_MAX_READ = int(os.environ.get("EXECUTION_AUDIT_LOG_MAX_READ", "100"))

_exchange = None
_last_ready = None
_last_ready_ts = 0


# ==============================================================================
# UTIL
# ============================================================================

def agora_sp_str():
    return datetime.now(TIMEZONE_BR).strftime("%d/%m/%Y %H:%M")


def now_ms() -> int:
    return int(time.time() * 1000)


def round_float(value, ndigits=8, default=None):
    try:
        if value is None:
            return default
        return round(float(value), ndigits)
    except Exception:
        return default


def money(value, ndigits=2, default=None):
    return round_float(value, ndigits=ndigits, default=default)


def normalize_symbol(symbol: str) -> str:
    """Formato CCXT, exemplo BTCUSDT -> BTC/USDT:USDT."""
    s = str(symbol or "").upper().strip()
    if not s:
        return s
    if "/" in s:
        return s
    if s.endswith("USDT"):
        return f"{s[:-4]}/USDT:USDT"
    return s


def bingx_api_symbol(symbol: str) -> str:
    """Formato usado em payload BingX, exemplo BTC/USDT:USDT -> BTC-USDT."""
    s = normalize_symbol(symbol)
    if "/USDT" in s:
        base = s.split("/", 1)[0]
        return f"{base}-USDT"
    return str(symbol or "").upper().replace("USDT", "-USDT")


def normalize_side(side: str) -> str:
    """Lado CCXT."""
    s = str(side or "").upper().strip()
    if s in {"LONG", "BUY"}:
        return "buy"
    if s in {"SHORT", "SELL"}:
        return "sell"
    raise ValueError(f"side inválido: {side}")


def bingx_api_side(side: str) -> str:
    """Lado para payload textual BingX."""
    return "BUY" if normalize_side(side) == "buy" else "SELL"


def bingx_position_side(side: str):
    """
    PositionSide exigido pela BingX quando a conta está em Hedge Mode.
    LONG -> positionSide LONG
    SHORT -> positionSide SHORT
    Em One-Way Mode, retorna None.
    """
    if not BINGX_HEDGE_MODE_ENABLED:
        return None
    s = str(side or "").upper().strip()
    if s in {"LONG", "BUY"}:
        return "LONG"
    if s in {"SHORT", "SELL"}:
        return "SHORT"
    return None


def safe_float(value, default=None):
    try:
        if value is None:
            return default
        number = float(value)
        return number if math.isfinite(number) else default
    except Exception:
        return default


def mask_secret(value: str, keep: int = 4) -> str:
    if not value:
        return ""
    value = str(value)
    if len(value) <= keep * 2:
        return "***"
    return value[:keep] + "***" + value[-keep:]


def sign_query(params: dict) -> tuple[str, str]:
    """
    Assina uma query string com HMAC SHA256.
    Usado no VERIFY para validar que a ordem consegue ser montada/assinada.
    """
    if not BINGX_API_SECRET:
        raise RuntimeError("BINGX_API_SECRET ausente")
    ordered = {k: params[k] for k in sorted(params.keys()) if params[k] is not None}
    query = urlencode(ordered, doseq=False)
    signature = hmac.new(
        BINGX_API_SECRET.encode("utf-8"),
        query.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return query, signature


# ==============================================================================
# EXECUTIONS LOG
# ==============================================================================

def _json_default(value):
    try:
        return str(value)
    except Exception:
        return None


def log_execution_event(event: dict):
    """Registra prévias VERIFY/DRY_RUN, ordens LIVE e erros do broker."""
    try:
        payload = dict(event or {})
        payload.setdefault("ts", agora_sp_str())
        payload.setdefault("execution_mode", EXECUTION_MODE)
        payload.setdefault("enable_real_trading", ENABLE_REAL_TRADING)
        path = Path(EXECUTIONS_LOG_FILE)
        append_paper_text(
            path,
            json.dumps(payload, ensure_ascii=False, default=_json_default) + "\n",
            encoding="utf-8",
        )
        return True
    except Exception:
        return False


def _audit_sanitize(value):
    """Remove ou mascara dados sensíveis antes de persistir auditoria."""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            lk = str(k).lower()
            if any(token in lk for token in ["secret", "signature", "apikey", "api_key", "x-bx-apikey"]):
                out[k] = mask_secret(str(v)) if v else v
            elif lk in {"raw", "info"}:
                # Evita salvar payloads muito grandes da exchange.
                out[k] = str(v)[:1000]
            else:
                out[k] = _audit_sanitize(v)
        return out
    if isinstance(value, list):
        return [_audit_sanitize(x) for x in value[:20]]
    return value


def log_execution_audit_event(event: dict):
    """
    Execution Audit Log V1.
    Registra eventos relevantes da camada broker sem guardar segredos.
    Eventos típicos:
    - BROKER_PREVIEW
    - BROKER_DRY_RUN
    - BROKER_CONSTRAINTS_BLOCKED
    - BROKER_LIVE_SENT
    - BROKER_LIVE_ERROR
    - BROKER_NOT_READY
    """
    try:
        payload = _audit_sanitize(dict(event or {}))
        payload.setdefault("audit_version", "2026-07-06-EXECUTION-AUDIT-LOG-V1")
        payload.setdefault("ts", agora_sp_str())
        payload.setdefault("epoch", time.time())
        payload.setdefault("exchange", "bingx")
        payload.setdefault("execution_mode", EXECUTION_MODE)
        payload.setdefault("enable_real_trading", ENABLE_REAL_TRADING)
        payload.setdefault("broker_dry_run", BROKER_DRY_RUN)
        payload.setdefault("api_key_masked", mask_secret(BINGX_API_KEY))
        path = Path(EXECUTION_AUDIT_LOG_FILE)
        append_paper_text(
            path,
            json.dumps(payload, ensure_ascii=False, default=_json_default) + "\n",
            encoding="utf-8",
        )
        return True
    except Exception:
        return False


def _read_jsonl_file(path, limit=None, source=None):
    try:
        limit = int(limit or EXECUTION_AUDIT_LOG_MAX_READ)
        limit = max(1, min(limit, 500))
        p = Path(path)
        try:
            lines = read_paper_tail_lines(p, limit=limit, max_bytes=6 * 1024 * 1024)
        except FileNotFoundError:
            return []
        out = []
        for line in lines:
            try:
                item = json.loads(line)
                if isinstance(item, dict):
                    item.setdefault("_source_file", str(p))
                    item.setdefault("_source_name", source or str(p))
                    out.append(item)
            except Exception:
                out.append({"raw": line[:1000], "_source_file": str(p), "_source_name": source or str(p)})
        return out
    except Exception as exc:
        return [{"ok": False, "error": str(exc), "_source_file": str(path), "_source_name": source or str(path)}]


def get_execution_audit_log(limit: int = None):
    """Retorna os últimos eventos do Execution Audit Log, lendo caminho novo e legado."""
    try:
        limit = int(limit or EXECUTION_AUDIT_LOG_MAX_READ)
        limit = max(1, min(limit, 500))
    except Exception:
        limit = EXECUTION_AUDIT_LOG_MAX_READ
    rows = []
    rows.extend(_read_jsonl_file(EXECUTION_AUDIT_LOG_FILE, limit=limit, source="broker_execution_audit_primary"))
    try:
        if (
            os.environ.get("RENDER", "").strip().lower() != "true"
            and str(BROKER_LEGACY_AUDIT_LOG_FILE) != str(EXECUTION_AUDIT_LOG_FILE)
        ):
            rows.extend(_read_jsonl_file(BROKER_LEGACY_AUDIT_LOG_FILE, limit=limit, source="broker_execution_audit_legacy"))
    except Exception:
        pass
    rows = sorted(rows, key=lambda x: float(x.get("epoch") or 0) if isinstance(x, dict) else 0, reverse=True)
    return rows[:limit]


def get_executions_log(limit: int = None):
    """Retorna os últimos eventos de execução registrados pelo broker, lendo caminho novo e legado."""
    try:
        limit = int(limit or EXECUTIONS_LOG_MAX_READ)
        limit = max(1, min(limit, 500))
    except Exception:
        limit = EXECUTIONS_LOG_MAX_READ
    rows = []
    rows.extend(_read_jsonl_file(EXECUTIONS_LOG_FILE, limit=limit, source="broker_executions_primary"))
    try:
        if (
            os.environ.get("RENDER", "").strip().lower() != "true"
            and str(BROKER_LEGACY_EXECUTIONS_LOG_FILE) != str(EXECUTIONS_LOG_FILE)
        ):
            rows.extend(_read_jsonl_file(BROKER_LEGACY_EXECUTIONS_LOG_FILE, limit=limit, source="broker_executions_legacy"))
    except Exception:
        pass
    rows = sorted(rows, key=lambda x: float(x.get("epoch") or 0) if isinstance(x, dict) else 0, reverse=True)
    return rows[:limit]

# ==============================================================================
# EXCHANGE / STATUS
# ============================================================================

def exchange():
    global _exchange
    if _exchange is not None:
        return _exchange
    if not BINGX_API_KEY or not BINGX_API_SECRET:
        raise RuntimeError("BINGX_API_KEY/BINGX_API_SECRET ausentes")
    ex = ccxt.bingx({
        "apiKey": BINGX_API_KEY,
        "secret": BINGX_API_SECRET,
        "enableRateLimit": True,
        "timeout": BINGX_TIMEOUT_MS,
        "options": {"defaultType": BINGX_DEFAULT_TYPE},
    })
    ex.options["defaultType"] = BINGX_DEFAULT_TYPE
    # The authenticated broker client is distinct from the public shared
    # client. Keep its public ticker/candle/market-metadata/time reads inside
    # the same process-wide throttle/cooldown, while leaving account and order
    # methods untouched.
    from exchange_manager import install_shared_market_data_throttle_guards

    install_shared_market_data_throttle_guards(ex)
    _exchange = ex
    return _exchange




def _cleanup_execution_auth_tokens():
    """Remove tokens expirados de forma segura entre threads."""
    now = time.time()
    with _EXECUTION_AUTH_TOKENS_LOCK:
        expired = [
            token
            for token, data in list(_EXECUTION_AUTH_TOKENS.items())
            if float(data.get("expires_at", 0)) < now
        ]
        for token in expired:
            _EXECUTION_AUTH_TOKENS.pop(token, None)
        return len(expired)


def _active_execution_auth_token_count() -> int:
    """Retorna a contagem atual sem iterar o dicionário fora do lock."""
    _cleanup_execution_auth_tokens()
    with _EXECUTION_AUTH_TOKENS_LOCK:
        return len(_EXECUTION_AUTH_TOKENS)


def issue_execution_auth_token(context: dict = None, ttl_seconds: int = None):
    """
    Gera token efêmero para autorizar UMA tentativa de envio real.
    Chamado pelo Execution Engine imediatamente antes de chamar o broker em LIVE real.
    """
    _cleanup_execution_auth_tokens()
    ttl = int(ttl_seconds or EXECUTION_AUTH_TOKEN_TTL_SECONDS)
    token = secrets.token_urlsafe(32)
    now = time.time()
    token_data = {
        "created_at": now,
        "expires_at": now + max(1, ttl),
        "used": False,
        "context": dict(context or {}),
    }
    with _EXECUTION_AUTH_TOKENS_LOCK:
        _EXECUTION_AUTH_TOKENS[token] = token_data
    return {
        "ok": True,
        "token": token,
        "expires_at": token_data["expires_at"],
        "ttl_seconds": ttl,
        "context": dict(context or {}),
        "thread_safety_version": BROKER_AUTH_TOKEN_THREAD_SAFETY_VERSION,
    }


def validate_execution_auth_token(token: str, context: dict = None, consume: bool = True):
    """
    Valida token de autorização de execução real.
    Em caso de sucesso, consome o token para evitar replay.
    """
    if not EXECUTION_AUTH_TOKEN_ENABLED:
        return {"ok": True, "status": "AUTH_DISABLED", "reason": "EXECUTION_AUTH_TOKEN_ENABLED=false"}

    _cleanup_execution_auth_tokens()

    if not token:
        return {
            "ok": False,
            "status": "MISSING_EXECUTION_AUTH_TOKEN",
            "reason": "execution_auth_token ausente",
            "thread_safety_version": BROKER_AUTH_TOKEN_THREAD_SAFETY_VERSION,
        }

    token_key = str(token)
    with _EXECUTION_AUTH_TOKENS_LOCK:
        data = _EXECUTION_AUTH_TOKENS.get(token_key)
        if not data:
            return {
                "ok": False,
                "status": "INVALID_EXECUTION_AUTH_TOKEN",
                "reason": "token inexistente ou expirado",
                "thread_safety_version": BROKER_AUTH_TOKEN_THREAD_SAFETY_VERSION,
            }

        if data.get("used"):
            return {
                "ok": False,
                "status": "USED_EXECUTION_AUTH_TOKEN",
                "reason": "token já utilizado",
                "thread_safety_version": BROKER_AUTH_TOKEN_THREAD_SAFETY_VERSION,
            }

        if float(data.get("expires_at", 0)) < time.time():
            _EXECUTION_AUTH_TOKENS.pop(token_key, None)
            return {
                "ok": False,
                "status": "EXPIRED_EXECUTION_AUTH_TOKEN",
                "reason": "token expirado",
                "thread_safety_version": BROKER_AUTH_TOKEN_THREAD_SAFETY_VERSION,
            }

        # Test-and-set atômico: duas threads não conseguem consumir o mesmo token.
        if consume:
            data["used"] = True

        expires_at = data.get("expires_at")
        stored_context = dict(data.get("context") or {})

    return {
        "ok": True,
        "status": "EXECUTION_AUTH_TOKEN_OK",
        "reason": "token válido",
        "expires_at": expires_at,
        "context": stored_context,
        "thread_safety_version": BROKER_AUTH_TOKEN_THREAD_SAFETY_VERSION,
    }


def is_real_live_send_enabled() -> bool:
    """
    Única condição autorizada para chamar create_order().
    Se qualquer uma das três travas estiver diferente, o broker deve retornar preview.
    """
    return EXECUTION_MODE == "LIVE" and ENABLE_REAL_TRADING is True and BROKER_DRY_RUN is False


def status_payload(check_ready: bool = False):
    payload = {
        "ok": True,
        "ts": agora_sp_str(),
        "exchange": "bingx",
        "execution_mode": EXECUTION_MODE,
        "enable_real_trading": ENABLE_REAL_TRADING,
        "broker_dry_run": BROKER_DRY_RUN,
        "position_mode": BINGX_POSITION_MODE,
        "hedge_mode_enabled": BINGX_HEDGE_MODE_ENABLED,
        "api_key_configured": bool(BINGX_API_KEY),
        "api_secret_configured": bool(BINGX_API_SECRET),
        "api_key_masked": mask_secret(BINGX_API_KEY),
        "default_type": BINGX_DEFAULT_TYPE,
        "margin_mode": BINGX_MARGIN_MODE,
        "default_leverage": BINGX_DEFAULT_LEVERAGE,
        "default_real_margin_usdt": DEFAULT_REAL_MARGIN_USDT,
        "default_real_leverage": DEFAULT_REAL_LEVERAGE,
        "default_effective_notional_usdt": DEFAULT_REAL_MARGIN_USDT * DEFAULT_REAL_LEVERAGE,
        "timeout_ms": BINGX_TIMEOUT_MS,
        "execution_audit_log_file": EXECUTION_AUDIT_LOG_FILE,
        "preview_isolation_version": "2026-07-06-BROKER-V2.6.1",
        "live_send_enabled": is_real_live_send_enabled(),
        "execution_auth_token_enabled": EXECUTION_AUTH_TOKEN_ENABLED,
        "execution_auth_token_ttl_seconds": EXECUTION_AUTH_TOKEN_TTL_SECONDS,
        "active_execution_auth_tokens": _active_execution_auth_token_count(),
        "execution_auth_token_thread_safety_version": BROKER_AUTH_TOKEN_THREAD_SAFETY_VERSION,
        "disaster_stop_enabled": DISASTER_STOP_ENABLED,
        "disaster_stop_require_for_live": DISASTER_STOP_REQUIRE_FOR_LIVE,
        "disaster_stop_working_type": DISASTER_STOP_WORKING_TYPE,
        "disaster_stop_price_buffer_pct": DISASTER_STOP_PRICE_BUFFER_PCT,
        "disaster_stop_hedge_mode_fix_version": DISASTER_STOP_HEDGE_MODE_FIX_VERSION,
        "last_disaster_stop_error": _LAST_DISASTER_STOP_ERROR,
        "last_disaster_stop_payload_sanitized": _LAST_DISASTER_STOP_PAYLOAD_SANITIZED,
        "last_disaster_stop_status": (_LAST_DISASTER_STOP_RESULT or {}).get("status") if isinstance(_LAST_DISASTER_STOP_RESULT, dict) else None,
        "last_disaster_stop_created": (_LAST_DISASTER_STOP_RESULT or {}).get("created") if isinstance(_LAST_DISASTER_STOP_RESULT, dict) else None,
        "last_disaster_stop_client_order_id_reserved": (_LAST_DISASTER_STOP_RESULT or {}).get("client_order_id_reserved") if isinstance(_LAST_DISASTER_STOP_RESULT, dict) else None,
        "last_disaster_stop_client_order_id_unique": (_LAST_DISASTER_STOP_RESULT or {}).get("client_order_id_unique") if isinstance(_LAST_DISASTER_STOP_RESULT, dict) else None,
        "last_disaster_stop_operationally_armed": (_LAST_DISASTER_STOP_RESULT or {}).get("stop_operationally_armed") if isinstance(_LAST_DISASTER_STOP_RESULT, dict) else None,
    }
    if check_ready:
        payload["ready"] = ready_check()
    return payload


def get_balance():
    ex = exchange()
    bal = ex.fetch_balance({"type": BINGX_DEFAULT_TYPE})
    usdt = (bal.get("USDT") or {}) if isinstance(bal, dict) else {}
    return {
        "ok": True,
        "total_usdt": usdt.get("total"),
        "free_usdt": usdt.get("free"),
        "used_usdt": usdt.get("used"),
        "raw_keys": list(bal.keys())[:20] if isinstance(bal, dict) else [],
    }


def get_positions(symbols=None, *, strict=False):
    ex = exchange()
    markets = None
    if symbols:
        markets = [normalize_symbol(s) for s in symbols]
    try:
        positions = ex.fetch_positions(markets)
    except TypeError:
        positions = ex.fetch_positions()
    if strict:
        if not isinstance(positions, (list, tuple)):
            raise ValueError("broker positions response invalid")
        if any(not isinstance(position, dict) for position in positions):
            raise ValueError("broker positions row invalid")
        return list(positions)
    return positions or []


def fetch_last_price(symbol):
    ex = exchange()
    ticker = ex.fetch_ticker(normalize_symbol(symbol))
    price = ticker.get("last") or ticker.get("close") or ticker.get("bid") or ticker.get("ask")
    if not price:
        raise RuntimeError(f"não foi possível obter preço de {symbol}")
    return float(price)


def market_info(symbol):
    ex = exchange()
    sym = normalize_symbol(symbol)
    try:
        ex.load_markets()
    except Exception:
        pass
    market = ex.market(sym)
    precision = market.get("precision") or {}
    limits = market.get("limits") or {}
    return {
        "ok": True,
        "symbol": market.get("symbol", sym),
        "id": market.get("id"),
        "base": market.get("base"),
        "quote": market.get("quote"),
        "settle": market.get("settle"),
        "type": market.get("type"),
        "contract": market.get("contract"),
        "contract_size": market.get("contractSize"),
        "linear": market.get("linear"),
        "precision": precision,
        "limits": limits,
        "amount_precision": precision.get("amount"),
        "price_precision": precision.get("price"),
        "min_amount": (limits.get("amount") or {}).get("min"),
        "min_cost": (limits.get("cost") or {}).get("min"),
    }


def _bot_env_prefix(bot):
    bot = str(bot or "").upper().strip()
    aliases = {
        "TRENDPRO": "TREND",
        "TREND_PRO": "TREND",
        "SMARTPREDATOR": "PREDATOR",
        "SMART_PREDATOR": "PREDATOR",
        "SMART PREDATOR": "PREDATOR",
    }
    return aliases.get(bot, bot)


def execution_config_for_bot(bot=None, margin_usdt=None, leverage=None):
    """
    Retorna configuração de margem/alavancagem por robô.
    Variáveis no Render:
    - FALCON_REAL_MARGIN_USDT / FALCON_REAL_LEVERAGE
    - PREDATOR_REAL_MARGIN_USDT / PREDATOR_REAL_LEVERAGE
    - DEFAULT_REAL_MARGIN_USDT / DEFAULT_REAL_LEVERAGE como fallback.
    """
    prefix = _bot_env_prefix(bot)
    margin_env = os.environ.get(f"{prefix}_REAL_MARGIN_USDT") if prefix else None
    lev_env = os.environ.get(f"{prefix}_REAL_LEVERAGE") if prefix else None

    try:
        margin = float(margin_usdt if margin_usdt is not None else (margin_env if margin_env is not None else DEFAULT_REAL_MARGIN_USDT))
    except Exception:
        margin = DEFAULT_REAL_MARGIN_USDT

    try:
        lev = int(leverage if leverage is not None else (lev_env if lev_env is not None else DEFAULT_REAL_LEVERAGE))
    except Exception:
        lev = DEFAULT_REAL_LEVERAGE

    if margin <= 0:
        margin = DEFAULT_REAL_MARGIN_USDT
    if lev <= 0:
        lev = DEFAULT_REAL_LEVERAGE

    planned_exposure = float(margin) * int(lev)

    return {
        "bot": prefix or None,
        "margin_usdt": float(margin),
        "leverage": int(lev),
        "effective_notional_usdt": planned_exposure,
        "planned_exposure_usdt": planned_exposure,
        "margin_mode": BINGX_MARGIN_MODE,
    }


def amount_from_notional(symbol, notional_usdt):
    """
    Calcula quantidade a partir do notional e retorna tupla compatível:
    amount, price_ref.
    """
    details = amount_details(symbol, notional_usdt)
    return details["amount"], details["price_ref"]


def amount_details(symbol, notional_usdt, margin_usdt=None, leverage=None):
    """
    Calcula quantidade a partir da exposição efetiva em USDT.
    Não usa variáveis externas margin/lev para evitar NameError.
    """
    sym = normalize_symbol(symbol)
    price = fetch_last_price(sym)
    if price <= 0:
        raise RuntimeError(f"preço inválido para {symbol}: {price}")

    ex = exchange()
    market = None
    planned_notional = float(notional_usdt)
    raw_amount = None
    amount = None
    contract_size = 1.0
    precision_error = None

    try:
        market = ex.market(sym)
        if market.get("contract"):
            contract_size = safe_float(market.get("contractSize"), None)
            if contract_size is None or contract_size <= 0:
                raise ValueError("CONTRACT_SIZE_UNAVAILABLE")
        raw_amount = planned_notional / (price * contract_size)
        amount = float(ex.amount_to_precision(market["symbol"], raw_amount))
        if not math.isfinite(amount) or amount <= 0:
            raise ValueError("ORDER_AMOUNT_PRECISION_INVALID")
    except Exception as exc:
        precision_error = type(exc).__name__
        amount = None

    actual_notional = amount * price * contract_size if amount is not None and price is not None else None
    try:
        info = market_info(sym) if market else {"symbol": sym}
    except Exception:
        info = {"symbol": sym}
    info.setdefault("contract_size", contract_size if market and market.get("contract") else 1.0)

    return {
        "ok": precision_error is None and amount is not None,
        "symbol": sym,
        "bingx_symbol": bingx_api_symbol(sym),
        "margin_usdt": margin_usdt,
        "leverage": leverage,
        "planned_notional_usdt": planned_notional,
        "notional_usdt": money(actual_notional, 8),
        "planned_exposure_usdt": money(planned_notional, 8),
        "actual_exposure_usdt": money(actual_notional, 8),
        "price_ref": price,
        "amount_raw": raw_amount,
        "amount": amount,
        "amount_final": amount,
        "contract_size": contract_size if market and market.get("contract") else 1.0,
        "effective_notional_usdt": money(actual_notional, 8),
        "precision_error": precision_error,
        "market": info,
    }


def _order_constraint_evidence(details, reduce_only=False):
    details = details if isinstance(details, dict) else {}
    market = details.get("market") if isinstance(details.get("market"), dict) else {}
    amount = safe_float(details.get("amount"), None)
    actual_notional = safe_float(details.get("effective_notional_usdt"), None)
    min_amount = safe_float(market.get("min_amount"), None)
    min_cost = safe_float(market.get("min_cost"), None)
    contract = market.get("contract") is True
    contract_size = safe_float(details.get("contract_size", market.get("contract_size")), None)
    reasons = []

    if details.get("ok") is not True or details.get("precision_error"):
        reasons.append("AMOUNT_PRECISION_UNCONFIRMED")
    if amount is None or amount <= 0:
        reasons.append("AMOUNT_INVALID")
    if min_amount is None or min_amount <= 0:
        reasons.append("MIN_QTY_UNAVAILABLE")
    elif amount is not None and amount < min_amount:
        reasons.append("AMOUNT_BELOW_MIN_QTY")
    if not reduce_only:
        if min_cost is None or min_cost <= 0:
            reasons.append("MIN_NOTIONAL_UNAVAILABLE")
        elif actual_notional is None or actual_notional < min_cost:
            reasons.append("NOTIONAL_BELOW_MINIMUM")
    if contract and (contract_size is None or contract_size <= 0):
        reasons.append("CONTRACT_SIZE_UNAVAILABLE")

    return {
        "ok": not reasons,
        "constraints_ok": not reasons,
        "constraints_complete": not reasons,
        "constraint_reasons": reasons,
        "amount": amount,
        "actual_notional_usdt": actual_notional,
        "min_amount": min_amount,
        "min_cost": min_cost,
        "contract": contract,
        "contract_size": contract_size,
        "reduce_only": bool(reduce_only),
    }


def ready_check(cache_seconds: int = 30):
    global _last_ready, _last_ready_ts
    now = time.time()
    if _last_ready is not None and now - _last_ready_ts <= cache_seconds:
        return dict(_last_ready)

    started = time.perf_counter()
    disaster_stop_result = None  # V2.7.2: também existe em preview/dry-run
    try:
        ex = exchange()
        server_time = None
        try:
            server_time = ex.fetch_time()
        except Exception:
            server_time = None
        balance = get_balance()
        payload = {
            "ok": True,
            "status": "READY",
            "ts": agora_sp_str(),
            "server_time": server_time,
            "latency_ms": round((time.perf_counter() - started) * 1000, 2),
            "balance": balance,
            "api_key_configured": bool(BINGX_API_KEY),
            "api_secret_configured": bool(BINGX_API_SECRET),
            "api_key_masked": mask_secret(BINGX_API_KEY),
        }
    except Exception as exc:
        payload = {
            "ok": False,
            "status": "NOT_READY",
            "ts": agora_sp_str(),
            "latency_ms": round((time.perf_counter() - started) * 1000, 2),
            "error": str(exc),
            "api_key_configured": bool(BINGX_API_KEY),
            "api_secret_configured": bool(BINGX_API_SECRET),
            "api_key_masked": mask_secret(BINGX_API_KEY),
        }

    _last_ready = dict(payload)
    _last_ready_ts = now
    return payload


# ==============================================================================
# ORDER PREVIEW / VERIFY
# ============================================================================

def build_order_preview(
    symbol,
    side,
    margin_usdt=None,
    reduce_only=False,
    client_tag=None,
    leverage=None,
    bot=None,
    notional_usdt=None,
    risk_pct=None,
    free_balance_usdt=None,
    execution_auth_token=None,
    stop_loss_price=None,
):
    """
    Monta a prévia completa de uma ordem market.
    Não envia nada. Usada em READY/VERIFY e para debug antes do LIVE.

    risk_pct é opcional e pode ser passado pelo robô para calcular perda máxima estimada.
    free_balance_usdt é opcional. Se não vier, tentamos usar get_balance().
    """
    started = time.perf_counter()
    sym = normalize_symbol(symbol)
    order_side = normalize_side(side)
    api_side = bingx_api_side(side)
    position_side = bingx_position_side(side)

    cfg = execution_config_for_bot(bot=bot, margin_usdt=margin_usdt, leverage=leverage)
    margin = cfg["margin_usdt"]
    lev = cfg["leverage"]
    planned_exposure = float(notional_usdt) if notional_usdt is not None else cfg["effective_notional_usdt"]

    details = amount_details(sym, planned_exposure, margin_usdt=margin, leverage=lev)
    amount = details["amount"]
    price = details["price_ref"]
    market = details.get("market") or {}
    actual_exposure = details.get("effective_notional_usdt")
    constraints = _order_constraint_evidence(details, reduce_only=reduce_only)

    client_order_id = validate_broker_client_order_id(
        client_tag or f"CQ-{int(time.time())}", required=True
    )

    free_balance = safe_float(free_balance_usdt)
    if free_balance is None:
        try:
            free_balance = safe_float(get_balance().get("free_usdt"))
        except Exception:
            free_balance = None

    estimated_margin_after_open = None
    if free_balance is not None:
        estimated_margin_after_open = free_balance - margin

    risk_pct_val = safe_float(risk_pct)
    estimated_max_loss_usdt = None
    if risk_pct_val is not None and actual_exposure is not None:
        estimated_max_loss_usdt = float(actual_exposure) * (risk_pct_val / 100.0)

    # Payload informativo baseado no endpoint REST da BingX.
    # O envio real usa ccxt, mas esta estrutura valida a assinatura e a ordem que seria enviada.
    timestamp = now_ms()
    api_payload = {
        "symbol": bingx_api_symbol(sym),
        "side": api_side,
        "type": "MARKET",
        "quantity": amount,
        "timestamp": timestamp,
    }
    if reduce_only:
        api_payload["reduceOnly"] = "true"
    if position_side:
        api_payload["positionSide"] = position_side
    if client_order_id:
        api_payload["clientOrderID"] = client_order_id

    signature_ok = False
    query_string = None
    signature = None
    signature_error = None
    try:
        query_string, signature = sign_query(api_payload)
        signature_ok = True
    except Exception as exc:
        signature_error = str(exc)

    latency_ms = round((time.perf_counter() - started) * 1000, 2)

    precision_payload = {
        "amount_raw": details.get("amount_raw"),
        "amount_final": amount,
        "amount": amount,
        "price_ref": price,
        "planned_exposure_usdt": money(planned_exposure, 2),
        "actual_exposure_usdt": money(actual_exposure, 2),
        "effective_notional_usdt": money(actual_exposure, 2),
        "market_symbol": market.get("symbol", sym),
        "market_id": market.get("id"),
        "amount_precision": market.get("amount_precision"),
        "price_precision": market.get("price_precision"),
        "min_amount": market.get("min_amount"),
        "min_cost": market.get("min_cost"),
        "precision_raw": market.get("precision"),
        "limits_raw": market.get("limits"),
        "precision_error": details.get("precision_error"),
    }

    return {
        "ok": True,
        "status": "PREVIEW",
        "sent": False,
        "ts": agora_sp_str(),
        "latency_ms": latency_ms,
        "exchange": "bingx",
        "endpoint": BINGX_SWAP_ORDER_ENDPOINT,
        "method": "POST",
        "execution_mode": EXECUTION_MODE,
        "enable_real_trading": ENABLE_REAL_TRADING,
        "broker_dry_run": BROKER_DRY_RUN,
        "symbol": sym,
        "bingx_symbol": bingx_api_symbol(sym),
        "market_id": market.get("id"),
        "market_symbol": market.get("symbol", sym),
        "side": order_side,
        "api_side": api_side,
        "position_side": position_side,
        "hedge_mode_enabled": BINGX_HEDGE_MODE_ENABLED,
        "position_mode": BINGX_POSITION_MODE,
        "order_type": "market",
        "reduce_only": bool(reduce_only),
        "client_tag": client_tag,
        "client_order_id": client_order_id,
        "margin_usdt": margin,
        "margin_usdt_display": money(margin, 2),
        "leverage": lev,
        "leverage_display": f"{lev}x",
        "notional_usdt": money(actual_exposure, 8),
        "planned_exposure_usdt": money(planned_exposure, 8),
        "planned_exposure_usdt_display": money(planned_exposure, 2),
        "actual_exposure_usdt": money(actual_exposure, 8),
        "actual_exposure_usdt_display": money(actual_exposure, 2),
        "effective_notional_usdt": money(actual_exposure, 8),
        "effective_notional_usdt_display": money(actual_exposure, 2),
        "price_ref": price,
        "amount_raw": details.get("amount_raw"),
        "amount": amount,
        "amount_final": amount,
        "contract_size": details.get("contract_size"),
        "margin_mode": BINGX_MARGIN_MODE,
        "free_balance_usdt": free_balance,
        "estimated_margin_after_open_usdt": money(estimated_margin_after_open, 8),
        "estimated_margin_after_open_usdt_display": money(estimated_margin_after_open, 2),
        "risk_pct": risk_pct_val,
        "estimated_max_loss_usdt": money(estimated_max_loss_usdt, 8),
        "estimated_max_loss_usdt_display": money(estimated_max_loss_usdt, 4),
        "precision": precision_payload,
        "limits": market.get("limits"),
        "amount_precision": market.get("amount_precision"),
        "price_precision": market.get("price_precision"),
        "min_amount": market.get("min_amount"),
        "min_cost": market.get("min_cost"),
        "constraints_ok": constraints.get("constraints_ok"),
        "constraints_complete": constraints.get("constraints_complete"),
        "constraint_reasons": constraints.get("constraint_reasons"),
        "constraint_evidence": constraints,
        "payload": api_payload,
        "query_string": query_string,
        "signature_ok": signature_ok,
        "signature": signature,
        "signature_masked": mask_secret(signature, keep=6),
        "signature_error": signature_error,
        "headers_preview": {
            "X-BX-APIKEY": mask_secret(BINGX_API_KEY),
        },
    }


def format_order_preview_text(preview: dict, title: str = "🧪 VERIFY BINGX") -> str:
    """Texto curto para Telegram/log, caso a Central/Falcon/Predator queira exibir a prévia."""
    if not isinstance(preview, dict):
        return f"{title}\nPrévia indisponível."
    if not preview.get("ok"):
        return f"{title}\n❌ {preview.get('status')}\nErro: {preview.get('error')}"

    risk_line = ""
    if preview.get("risk_pct") is not None:
        risk_line = (
            f"Risco setup: {preview.get('risk_pct')}%\n"
            f"Perda máx. estimada: {preview.get('estimated_max_loss_usdt_display')} USDT\n"
        )

    balance_line = ""
    if preview.get("free_balance_usdt") is not None:
        balance_line = (
            f"Saldo livre atual: {preview.get('free_balance_usdt')} USDT\n"
            f"Saldo livre após abertura estimado: {preview.get('estimated_margin_after_open_usdt_display')} USDT\n"
        )

    return (
        f"{title}\n\n"
        f"Status: {preview.get('status')} | Enviada: {preview.get('sent')}\n"
        f"Modo: {preview.get('execution_mode')} | Real trading: {preview.get('enable_real_trading')}\n"
        f"Exchange: {preview.get('exchange')} | Endpoint: {preview.get('method')} {preview.get('endpoint')}\n\n"
        f"Símbolo: {preview.get('symbol')} | BingX: {preview.get('bingx_symbol')}\n"
        f"Side: {preview.get('api_side')} | PositionSide: {preview.get('position_side')} | Type: MARKET | ReduceOnly: {preview.get('reduce_only')}\n"
        f"Margin: {preview.get('margin_mode')} | Leverage: {preview.get('leverage_display')}\n\n"
        f"EXECUÇÃO\n"
        f"Margem usada: {preview.get('margin_usdt_display')} USDT\n"
        f"Alavancagem: {preview.get('leverage_display')}\n"
        f"Exposição planejada: {preview.get('planned_exposure_usdt_display')} USDT\n"
        f"Exposição efetiva: {preview.get('actual_exposure_usdt_display')} USDT\n"
        f"Preço ref.: {preview.get('price_ref')}\n"
        f"Quantidade raw: {preview.get('amount_raw')}\n"
        f"Quantidade enviada: {preview.get('amount')}\n"
        f"{risk_line}"
        f"{balance_line}\n"
        f"Market ID: {preview.get('market_id')}\n"
        f"Amount precision: {preview.get('amount_precision')} | Price precision: {preview.get('price_precision')}\n"
        f"Min amount: {preview.get('min_amount')} | Min cost: {preview.get('min_cost')}\n\n"
        f"ClientOrderId: {preview.get('client_order_id')}\n"
        f"Payload: ✅ OK\n"
        f"Signature: {'✅ OK' if preview.get('signature_ok') else '❌ ERRO'}\n"
        f"Tempo: {preview.get('latency_ms')} ms\n\n"
        f"Resultado: 🚫 ORDEM NÃO ENVIADA ({preview.get('execution_mode')})"
    )


# ==============================================================================
# ORDER EXECUTION
# ============================================================================


def _safe_float_broker(value, default=None):
    try:
        if value is None:
            return default
        if isinstance(value, str):
            value = value.replace(",", ".").replace("%", "").strip()
            if not value:
                return default
        number = float(value)
        return number if math.isfinite(number) else default
    except Exception:
        return default


def validate_disaster_stop_price(side: str, entry_price, stop_price):
    s = str(side or "").upper().strip()
    entry = _safe_float_broker(entry_price)
    stop = _safe_float_broker(stop_price)

    if stop is None or stop <= 0:
        return {"ok": False, "reason": "stop_loss_price ausente ou inválido", "entry": entry, "stop": stop}

    if entry is not None and entry > 0:
        if s in {"LONG", "BUY"} and stop >= entry:
            return {"ok": False, "reason": f"stop inválido para LONG: stop={stop} >= entry={entry}", "entry": entry, "stop": stop}
        if s in {"SHORT", "SELL"} and stop <= entry:
            return {"ok": False, "reason": f"stop inválido para SHORT: stop={stop} <= entry={entry}", "entry": entry, "stop": stop}

    return {"ok": True, "reason": "stop válido", "entry": entry, "stop": stop}


def _apply_disaster_stop_buffer(side: str, stop_price: float) -> float:
    stop = _safe_float_broker(stop_price)
    pct = _safe_float_broker(DISASTER_STOP_PRICE_BUFFER_PCT)
    if stop is None or stop <= 0:
        raise ValueError("DISASTER_STOP_INVALID_INPUT")
    if pct is None or pct < 0:
        raise ValueError("DISASTER_STOP_BUFFER_CONFIG_INVALID")
    if pct == 0:
        return stop
    s = str(side or "").upper().strip()
    if s in {"LONG", "BUY"}:
        buffered = stop * (1 - pct / 100.0)
    elif s in {"SHORT", "SELL"}:
        buffered = stop * (1 + pct / 100.0)
    else:
        buffered = stop
    buffered = _safe_float_broker(buffered)
    if buffered is None or buffered <= 0:
        raise ValueError("DISASTER_STOP_BUFFERED_PRICE_INVALID")
    return buffered


def _prepare_buffered_disaster_stop(side: str, entry_price, stop_price):
    """Validate both the configured buffer and final trigger before any order send."""
    base_validation = validate_disaster_stop_price(side, entry_price, stop_price)
    if not base_validation.get("ok"):
        return {
            "ok": False,
            "status": "DISASTER_STOP_INVALID",
            "reason": base_validation.get("reason"),
            "validation": base_validation,
            "stop_price": None,
        }

    try:
        buffered_price = _apply_disaster_stop_buffer(side, base_validation["stop"])
    except (TypeError, ValueError, OverflowError):
        return {
            "ok": False,
            "status": "DISASTER_STOP_BUFFER_INVALID",
            "reason": "disaster stop buffer configuration or result is invalid",
            "validation": base_validation,
            "stop_price": None,
        }

    buffered_validation = validate_disaster_stop_price(
        side, base_validation.get("entry"), buffered_price
    )
    if not buffered_validation.get("ok"):
        return {
            "ok": False,
            "status": "DISASTER_STOP_BUFFER_INVALID",
            "reason": buffered_validation.get("reason"),
            "validation": base_validation,
            "buffered_validation": buffered_validation,
            "stop_price": None,
        }

    return {
        "ok": True,
        "status": "DISASTER_STOP_BUFFERED_PRICE_VALID",
        "reason": None,
        "validation": base_validation,
        "buffered_validation": buffered_validation,
        "stop_price": buffered_price,
    }


def _live_disaster_stop_preflight(side: str, entry_price, stop_price):
    """Fail closed before entry if a required stop is disabled or configured invalidly."""
    if DISASTER_STOP_REQUIRE_FOR_LIVE and not DISASTER_STOP_ENABLED:
        return {
            "ok": False,
            "status": "DISASTER_STOP_REQUIRED_BUT_DISABLED",
            "reason": "disaster stop is required for live entries but is disabled",
            "stop_price": None,
        }

    if not DISASTER_STOP_ENABLED:
        return {
            "ok": True,
            "status": "DISASTER_STOP_NOT_REQUIRED_AND_DISABLED",
            "reason": None,
            "stop_price": None,
        }

    if not DISASTER_STOP_REQUIRE_FOR_LIVE and stop_price in (None, ""):
        return {
            "ok": True,
            "status": "DISASTER_STOP_OPTIONAL_NOT_CONFIGURED",
            "reason": None,
            "stop_price": None,
        }

    return _prepare_buffered_disaster_stop(side, entry_price, stop_price)


def _disaster_stop_hedge_mode_detected() -> bool:
    mode = str(BINGX_POSITION_MODE or "").upper().strip()
    return bool(BINGX_HEDGE_MODE_ENABLED or mode in {"HEDGE", "HEDGED", "DUAL", "TRUE", "YES", "1", "ON"})


def _set_last_disaster_stop_diagnostic(result=None, error=None, payload_sanitized=None):
    global _LAST_DISASTER_STOP_ERROR, _LAST_DISASTER_STOP_PAYLOAD_SANITIZED, _LAST_DISASTER_STOP_RESULT
    _LAST_DISASTER_STOP_ERROR = error
    _LAST_DISASTER_STOP_PAYLOAD_SANITIZED = payload_sanitized
    if isinstance(result, dict):
        _LAST_DISASTER_STOP_RESULT = {k: v for k, v in result.items() if k != "raw"}
    else:
        _LAST_DISASTER_STOP_RESULT = None


def _build_disaster_stop_hedge_mode_fix_payload(position_side, reduce_only_requested=True):
    hedge_mode_detected = _disaster_stop_hedge_mode_detected()
    reduce_only_sent = bool(reduce_only_requested and not hedge_mode_detected)
    return {
        "version": DISASTER_STOP_HEDGE_MODE_FIX_VERSION,
        "hedge_mode_detected": hedge_mode_detected,
        "position_mode": BINGX_POSITION_MODE,
        "hedge_mode_enabled": BINGX_HEDGE_MODE_ENABLED,
        "position_side": position_side,
        "reduce_only_requested": bool(reduce_only_requested),
        "reduce_only_sent": reduce_only_sent,
        "reduce_only_removed_for_hedge_mode": bool(reduce_only_requested and hedge_mode_detected),
        "disaster_stop_payload_safe": True,
        "token_value_exposed": False,
    }


def _broker_readback_disaster_stop(
    ex,
    symbol,
    order_id,
    *,
    expected_close_side,
    expected_position_side,
    expected_amount,
    expected_stop_price,
    entry_price,
    creation_ack_materially_valid=False,
):
    """Read back one stop by its exact exchange-generated order ID."""
    requested_id = str(order_id or "").strip()
    fetch_order = getattr(ex, "fetch_order", None)
    if not requested_id:
        status = "DISASTER_STOP_READBACK_ORDER_ID_MISSING"
    elif not callable(fetch_order):
        status = "DISASTER_STOP_READBACK_HELPER_MISSING"
    else:
        status = None
    if status:
        return {
            "ok": False,
            "status": status,
            "order_id": requested_id or None,
            "read_only": True,
            "sent": False,
        }
    try:
        factual_order = fetch_order(requested_id, symbol)
    except Exception as exc:
        return {
            "ok": False,
            "status": "DISASTER_STOP_READBACK_ERROR",
            "order_id": requested_id,
            "error_type": type(exc).__name__,
            "read_only": True,
            "sent": False,
        }
    if not isinstance(factual_order, dict):
        return {
            "ok": False,
            "status": "DISASTER_STOP_READBACK_INVALID_PAYLOAD",
            "order_id": requested_id,
            "read_only": True,
            "sent": False,
        }
    info = factual_order.get("info") if isinstance(factual_order.get("info"), dict) else {}
    actual_ids = {
        str(value).strip()
        for value in (
            factual_order.get("id"),
            factual_order.get("orderId"),
            info.get("orderId"),
            info.get("orderID"),
            info.get("order_id"),
        )
        if value not in (None, "")
    }
    actual_id = next(iter(actual_ids), "") if len(actual_ids) == 1 else ""
    if actual_ids != {requested_id}:
        return {
            "ok": False,
            "status": "DISASTER_STOP_READBACK_IDENTITY_MISMATCH",
            "order_id": actual_id or None,
            "requested_order_id": requested_id,
            "read_only": True,
            "sent": False,
        }
    status_values = {
        str(value).upper().strip()
        for value in (
            factual_order.get("status"),
            info.get("status"),
            info.get("orderStatus"),
            info.get("planStatus"),
        )
        if value not in (None, "")
    }
    active_statuses = {
        "OPEN", "NEW", "PENDING", "ACTIVE", "TRIGGER_PENDING", "NOT_TRIGGERED"
    }
    status_active = bool(status_values and status_values <= active_statuses)
    material = _broker_material_disaster_stop_confirmation(
        factual_order,
        expected_symbol=symbol,
        expected_close_side=expected_close_side,
        expected_position_side=expected_position_side,
        expected_amount=expected_amount,
        expected_stop_price=expected_stop_price,
        entry_price=entry_price,
        allow_missing_trigger=creation_ack_materially_valid,
    )
    ok = bool(status_active and material.get("materially_valid") is True)
    return {
        "ok": ok,
        "status": "DISASTER_STOP_READBACK_CONFIRMED" if ok else "DISASTER_STOP_READBACK_NOT_CONFIRMED",
        "order_id": actual_id,
        "status_active": status_active,
        "status_values": sorted(status_values),
        "material_confirmation": material,
        "creation_ack_materially_valid": bool(creation_ack_materially_valid),
        "read_only": True,
        "sent": False,
    }


def create_disaster_stop_order(
    symbol,
    side,
    amount,
    stop_loss_price,
    client_tag=None,
    entry_price=None,
    client_order_id=None,
    client_order_id_unique=None,
    client_order_id_reservation_status=None,
    client_order_id_reservation=None,
    client_order_id_reservation_verifier=None,
):
    """
    Cria stop de desastre na BingX após abertura real.
    A posição aberta é fechada no sentido oposto:
    LONG -> SELL stop; SHORT -> BUY stop.

    Fix V1.1:
    - Em Hedge Mode, a BingX rejeita reduceOnly em STOP/STOP_MARKET.
    - Portanto, removemos reduceOnly quando hedge_mode está ativo e mantemos positionSide.
    """
    if not DISASTER_STOP_ENABLED:
        result = {"ok": True, "enabled": False, "created": False, "status": "DISASTER_STOP_DISABLED"}
        _set_last_disaster_stop_diagnostic(result=result, error=None, payload_sanitized=None)
        return result
    if not _broker_factual_writes_enabled():
        result = {
            "ok": True,
            "enabled": True,
            "created": False,
            "sent": False,
            "send_attempted": False,
            "send_outcome_unknown": False,
            "confirmed": False,
            "status": "DISASTER_STOP_DRY_RUN",
            "client_order_id_reserved": False,
            "client_order_id_unique": False,
            "stop_created": False,
            "stop_materially_valid": False,
            "stop_operationally_armed": False,
        }
        _set_last_disaster_stop_diagnostic(
            result=result, error=None, payload_sanitized=None
        )
        return result

    try:
        sym = normalize_symbol(symbol)
        normalized = normalize_side(side)
        position_side = bingx_position_side(side)
        amount_value = _safe_float_broker(amount)
        stop_loss_value = _safe_float_broker(stop_loss_price)
        entry_supplied = entry_price not in (None, "")
        entry_value = (
            _safe_float_broker(entry_price) if entry_supplied else None
        )
        if (
            not sym
            or amount_value is None
            or amount_value <= 0
            or stop_loss_value is None
            or stop_loss_value <= 0
            or (entry_supplied and (entry_value is None or entry_value <= 0))
        ):
            raise ValueError("DISASTER_STOP_INVALID_INPUT")
    except Exception as exc:
        error_details = _managed_exception_details(exc)
        result = {
            "ok": False,
            "enabled": True,
            "created": False,
            "sent": False,
            "confirmed": False,
            "send_attempted": False,
            "send_outcome_unknown": False,
            "status": "DISASTER_STOP_INVALID_INPUT",
            "stop_created": False,
            "stop_operationally_armed": False,
            **error_details,
        }
        _set_last_disaster_stop_diagnostic(
            result=result,
            error=error_details["error"],
            payload_sanitized=None,
        )
        return result

    try:
        exact_client_order_id = validate_broker_client_order_id(
            client_order_id, required=True
        )
    except Exception as exc:
        error_details = _managed_exception_details(exc)
        result = {
            "ok": False,
            "enabled": True,
            "created": False,
            "sent": False,
            "send_attempted": False,
            "send_outcome_unknown": False,
            "status": (
                str(exc)
                if str(exc).startswith("CLIENT_ORDER_ID_")
                else "DISASTER_STOP_CLIENT_ORDER_ID_REQUIRED"
            ),
            "reason": error_details["error"],
            "error_type": error_details["error_type"],
            "client_order_id": None,
            "client_order_id_unique": False,
            "client_order_id_reservation_status": client_order_id_reservation_status,
        }
        _set_last_disaster_stop_diagnostic(
            result=result, error=result["reason"], payload_sanitized=None
        )
        return result
    stop_preparation = _prepare_buffered_disaster_stop(
        side, entry_value, stop_loss_value
    )
    if not stop_preparation.get("ok"):
        result = {
            "ok": False,
            "enabled": True,
            "created": False,
            "sent": False,
            "send_attempted": False,
            "send_outcome_unknown": False,
            "confirmed": False,
            "status": stop_preparation.get("status"),
            "reason": stop_preparation.get("reason"),
            "validation": stop_preparation.get("validation"),
            "buffered_validation": stop_preparation.get("buffered_validation"),
            "disaster_stop_hedge_mode_fix": _build_disaster_stop_hedge_mode_fix_payload(position_side),
        }
        _set_last_disaster_stop_diagnostic(result=result, error=result["reason"], payload_sanitized=None)
        return result

    stop_price = stop_preparation["stop_price"]
    close_side = "sell" if normalized == "buy" else "buy"
    client_order_id = exact_client_order_id

    fix_payload = _build_disaster_stop_hedge_mode_fix_payload(position_side, reduce_only_requested=True)
    reduce_only_sent = bool(fix_payload.get("reduce_only_sent"))

    params = {
        "stopPrice": float(stop_price),
        "workingType": DISASTER_STOP_WORKING_TYPE,
        "clientOrderId": client_order_id,
    }
    if reduce_only_sent:
        params["reduceOnly"] = True
    if position_side:
        params["positionSide"] = position_side

    payload_sanitized = {
        "symbol": sym,
        "bingx_symbol": bingx_api_symbol(sym),
        "type": "stop_market",
        "side": close_side,
        "amount": amount_value,
        "stopPrice": float(stop_price),
        "workingType": DISASTER_STOP_WORKING_TYPE,
        "internal_client_order_id": client_order_id,
        "client_order_id_sent_to_exchange": False,
        "positionSide": position_side,
        "reduceOnly_in_payload": bool(reduce_only_sent),
        "reduceOnly_value": True if reduce_only_sent else None,
        "hedge_mode_detected": bool(fix_payload.get("hedge_mode_detected")),
        "reduce_only_removed_for_hedge_mode": bool(fix_payload.get("reduce_only_removed_for_hedge_mode")),
        "disaster_stop_payload_safe": True,
        "client_order_id_unique": True,
        "client_order_id_reservation_status": client_order_id_reservation_status,
    }

    send_state = {
        "phase": "PRE_SEND_SETUP",
        "send_attempted": False,
        "create_returned": False,
    }
    try:
        ex = exchange()
        create_result = _create_order_with_reserved_attempt(
            ex,
            sym,
            "stop_market",
            close_side,
            amount_value,
            None,
            params,
            client_order_id_reservation=client_order_id_reservation,
            expected_reservation_roles={ROLE_INITIAL_DISASTER_STOP},
            client_order_id_reservation_verifier=client_order_id_reservation_verifier,
            send_state=send_state,
            exchange_client_order_id_supported=False,
        )
        if not create_result.get("ok"):
            create_sent = create_result.get("sent")
            create_send_attempted = bool(create_result.get("send_attempted"))
            create_outcome_unknown = bool(
                create_result.get("send_outcome_unknown")
            )
            result = {
                "ok": False,
                "enabled": True,
                "created": (
                    True if create_sent is True
                    else None if create_outcome_unknown else False
                ),
                "sent": create_sent,
                "confirmed": (
                    None
                    if create_sent is True or create_outcome_unknown
                    else False
                ),
                "send_attempted": create_send_attempted,
                "send_outcome_unknown": create_outcome_unknown,
                "status": create_result.get("status")
                or "DISASTER_STOP_CLIENT_ORDER_ID_NOT_UNIQUE",
                "reason": "authoritative lifetime clientOrderID reservation is required",
                "client_order_id": exact_client_order_id,
                "client_order_id_reserved": create_result.get(
                    "client_order_id_reserved"
                ) is True,
                "client_order_id_unique": create_result.get(
                    "client_order_id_unique"
                ) is True,
                "client_order_id_reservation_status": client_order_id_reservation_status,
                "client_order_id_reservation": client_order_id_reservation,
                "attempt_outcome_persistence": create_result.get(
                    "attempt_outcome_persistence"
                ),
                "attempt_outcome_persistence_ok": create_result.get(
                    "attempt_outcome_persistence_ok"
                ) is True,
                "reconciliation_required": bool(
                    create_result.get("reconciliation_required")
                    or create_sent is True
                    or create_outcome_unknown
                ),
                "reservation_verification": create_result.get(
                    "reservation_verification"
                ),
            }
            _set_last_disaster_stop_diagnostic(
                result=result, error=result["reason"], payload_sanitized=payload_sanitized
            )
            return result
        order = create_result.get("order") or {}
        order_info = (
            order.get("info") if isinstance(order.get("info"), dict) else {}
        )
        status_values = {
            str(value).upper().strip()
            for value in (order.get("status"), order_info.get("status"))
            if value not in (None, "")
        }
        active_statuses = {
            "OPEN",
            "NEW",
            "PENDING",
            "ACTIVE",
            "TRIGGER_PENDING",
            "NOT_TRIGGERED",
        }
        status_active = bool(status_values and status_values <= active_statuses)
        returned_id_matches = create_result.get("returned_client_order_id_matches") is True
        material_confirmation = _broker_material_disaster_stop_confirmation(
            order,
            expected_symbol=sym,
            expected_close_side=close_side,
            expected_position_side=position_side,
            expected_amount=amount_value,
            expected_stop_price=float(stop_price),
            entry_price=entry_value,
        )
        order_id = str(
            order.get("id")
            or order.get("orderId")
            or order_info.get("orderId")
            or order_info.get("orderID")
            or order_info.get("order_id")
            or ""
        ).strip()
        readback = _broker_readback_disaster_stop(
            ex,
            sym,
            order_id,
            expected_close_side=close_side,
            expected_position_side=position_side,
            expected_amount=amount_value,
            expected_stop_price=float(stop_price),
            entry_price=entry_value,
            creation_ack_materially_valid=(
                material_confirmation.get("materially_valid") is True
            ),
        )
        operationally_armed = bool(
            create_result.get("client_order_id_unique") is True
            and order_id
            and status_active
            and order.get("id")
            and material_confirmation.get("materially_valid") is True
            and readback.get("ok") is True
            and str(readback.get("order_id") or "").strip() == order_id
        )
        result = {
            "ok": operationally_armed,
            "enabled": True,
            "created": True,
            "sent": True,
            "confirmed": operationally_armed,
            "send_attempted": True,
            "send_outcome_unknown": False,
            "status": (
                "DISASTER_STOP_CREATED"
                if operationally_armed
                else "DISASTER_STOP_CREATED_NOT_ARMED"
            ),
            "symbol": sym,
            "side": close_side,
            "position_side": position_side,
            "amount": amount_value,
            "stop_price": float(stop_price),
            "original_stop_price": stop_loss_value,
            "type": "stop_market",
            "working_type": DISASTER_STOP_WORKING_TYPE,
            "reduce_only": bool(reduce_only_sent),
            "reduce_only_requested": True,
            "reduce_only_sent": bool(reduce_only_sent),
            "hedge_mode_detected": bool(fix_payload.get("hedge_mode_detected")),
            "reduce_only_removed_for_hedge_mode": bool(fix_payload.get("reduce_only_removed_for_hedge_mode")),
            "disaster_stop_payload_safe": True,
            "disaster_stop_payload_sanitized": payload_sanitized,
            "disaster_stop_hedge_mode_fix": fix_payload,
            "client_order_id": client_order_id,
            "client_order_id_sent_to_exchange": False,
            "client_order_id_unique": True,
            "client_order_id_reserved": True,
            "client_order_id_reservation_status": "RESERVED_UNIQUE",
            "client_order_id_reservation": client_order_id_reservation,
            "reservation_verification": create_result.get("reservation_verification"),
            "returned_client_order_id": create_result.get("returned_client_order_id"),
            "returned_client_order_id_matches": returned_id_matches,
            "order_id_readback_verified": bool(
                readback.get("ok") is True
                and str(readback.get("order_id") or "").strip() == order_id
            ),
            "order_id_readback": readback,
            "stop_created": True,
            "stop_status_active": status_active,
            "stop_status_values": sorted(status_values),
            "stop_materially_valid": material_confirmation.get(
                "materially_valid"
            ) is True,
            "stop_material_confirmation": material_confirmation,
            "stop_readback_material_confirmation": readback.get("material_confirmation"),
            "stop_operationally_armed": operationally_armed,
            "attempt_outcome_persistence": create_result.get(
                "attempt_outcome_persistence"
            ),
            "attempt_outcome_persistence_ok": create_result.get(
                "attempt_outcome_persistence_ok"
            ) is True,
            "reconciliation_required": bool(
                not operationally_armed
                or create_result.get("reconciliation_required")
            ),
            "order_id": order_id or None,
            "raw": order,
        }
        _set_last_disaster_stop_diagnostic(result=result, error=None, payload_sanitized=payload_sanitized)
        log_execution_audit_event({"event": "BROKER_DISASTER_STOP_CREATED", **{k: v for k, v in result.items() if k != "raw"}})
        return result
    except Exception as exc:
        error_details = _managed_exception_details(exc)
        send_attempted = bool(send_state.get("send_attempted"))
        create_returned = bool(send_state.get("create_returned"))
        if create_returned:
            created = True
            sent = True
            confirmed = None
            send_outcome_unknown = False
        elif send_attempted:
            created = None
            sent = None
            confirmed = None
            send_outcome_unknown = True
        else:
            created = False
            sent = False
            confirmed = False
            send_outcome_unknown = False
        result = {
            "ok": False,
            "enabled": True,
            "created": created,
            "sent": sent,
            "confirmed": confirmed,
            "send_attempted": send_attempted,
            "send_outcome_unknown": send_outcome_unknown,
            "attempt_outcome_persistence": send_state.get(
                "attempt_outcome_persistence"
            ),
            "attempt_outcome_persistence_ok": send_state.get(
                "attempt_outcome_persistence_ok"
            ) is True,
            "reconciliation_required": bool(
                send_state.get("reconciliation_required")
                or sent is True
                or send_outcome_unknown
            ),
            "failure_phase": send_state.get("phase") or "PRE_SEND_SETUP",
            "status": "DISASTER_STOP_ERROR",
            "symbol": sym,
            "side": close_side,
            "position_side": position_side,
            "amount": amount_value,
            "stop_price": float(stop_price),
            "original_stop_price": stop_loss_value,
            "type": "stop_market",
            "working_type": DISASTER_STOP_WORKING_TYPE,
            "reduce_only": bool(reduce_only_sent),
            "reduce_only_requested": True,
            "reduce_only_sent": bool(reduce_only_sent),
            "hedge_mode_detected": bool(fix_payload.get("hedge_mode_detected")),
            "reduce_only_removed_for_hedge_mode": bool(fix_payload.get("reduce_only_removed_for_hedge_mode")),
            "disaster_stop_payload_safe": True,
            "disaster_stop_payload_sanitized": payload_sanitized,
            "disaster_stop_hedge_mode_fix": fix_payload,
            "client_order_id": client_order_id,
            "client_order_id_unique": True,
            "client_order_id_reservation_status": client_order_id_reservation_status,
            "client_order_id_reservation": client_order_id_reservation,
            "reconcile_by_client_order_id": client_order_id,
            **error_details,
        }
        _set_last_disaster_stop_diagnostic(
            result=result,
            error=error_details["error"],
            payload_sanitized=payload_sanitized,
        )
        log_execution_audit_event({"event": "BROKER_DISASTER_STOP_ERROR", **result})
        return result




def _bot_key_for_firewall(bot):
    try:
        value = str(bot or "UNKNOWN").upper().strip()
    except Exception:
        value = "UNKNOWN"
    aliases = {
        "SMART_PREDATOR": "PREDATOR",
        "SMARTPREDATOR": "PREDATOR",
    }
    return aliases.get(value, value)


def _infer_bot_for_audit(bot=None, client_tag=None):
    """Infere bot para auditoria sem alterar a lógica de execução."""
    explicit = _bot_key_for_firewall(bot)
    if explicit and explicit != "UNKNOWN":
        return explicit
    tag = str(client_tag or "").upper().strip()
    if tag.startswith("FALCON") or "FALCON-" in tag:
        return "FALCON"
    if tag.startswith("PREDATOR") or "SMART_PREDATOR" in tag or "SMARTPREDATOR" in tag:
        return "PREDATOR"
    if tag.startswith("DONKEY"):
        return "DONKEY"
    if tag.startswith("COBRA"):
        return "COBRA"
    if tag.startswith("TURTLE"):
        return "TURTLE"
    if tag.startswith("TRENDPRO") or tag.startswith("TREND_PRO"):
        return "TRENDPRO"
    if tag.startswith("MEME"):
        return "MEME"
    return "UNKNOWN"


def _classify_preview_audit(bot=None, client_tag=None, status=None, sent=False, live_send_enabled=False):
    """Classificação humana para /live e auditorias."""
    bot_key = _infer_bot_for_audit(bot=bot, client_tag=client_tag)
    tag = str(client_tag or "").upper().strip()
    status_norm = str(status or "").upper().strip()
    if bool(sent):
        return "LIVE_SENT"
    if status_norm == BROKER_AUTO_PREVIEW_FIREWALL_STATUS:
        return "AUTO_PREVIEW_BLOCKED"
    if bot_key == "FALCON" and ("VERIFY" in tag or status_norm in {"VERIFY", "DRY_RUN"}):
        return "FALCON_VERIFY_AUTHORIZED"
    if status_norm in {"VERIFY", "DRY_RUN"}:
        return "SAFE_DRY_RUN"
    if not live_send_enabled:
        return "PREVIEW_ISOLATED_NO_SEND"
    return "UNKNOWN_NO_SEND"


def broker_preview_firewall_health(limit: int = 20):
    """Status leve do Automatic Broker Preview Firewall."""
    blocked_recent = []
    try:
        rows = get_execution_audit_log(limit=max(1, min(int(limit), 100))) or []
        for item in rows:
            if isinstance(item, dict) and str(item.get("event") or "").upper() == BROKER_AUTO_PREVIEW_FIREWALL_STATUS:
                blocked_recent.append(item)
    except Exception:
        blocked_recent = []
    return {
        "ok": True,
        "module": "broker_auto_preview_firewall_v1",
        "version": "2026-07-07-BROKER-AUTO-PREVIEW-FIREWALL-V1",
        "generated_at": agora_sp_str(),
        "enabled": BROKER_AUTO_PREVIEW_FIREWALL_ENABLED,
        "blocked_bots": sorted(BROKER_BLOCK_AUTOMATIC_PREVIEW_BOTS),
        "status_code": BROKER_AUTO_PREVIEW_FIREWALL_STATUS,
        "execution_mode": EXECUTION_MODE,
        "enable_real_trading": ENABLE_REAL_TRADING,
        "broker_dry_run": BROKER_DRY_RUN,
        "audit_file": str(EXECUTION_AUDIT_LOG_FILE),
        "executions_file": str(EXECUTIONS_LOG_FILE),
        "blocked_recent_count": len(blocked_recent),
        "blocked_recent": blocked_recent[-limit:],
        "notes": [
            "Bloqueia preview automático antes de build_order_preview/place_market_order quando bot está na lista bloqueada.",
            "Não bloqueia execução real quando live_send_enabled=True; esse caminho continua protegido por token/guards.",
            "Para liberar preview automático, ajuste BROKER_AUTO_PREVIEW_FIREWALL_ENABLED=false ou remova o bot de BROKER_BLOCK_AUTOMATIC_PREVIEW_BOTS.",
        ],
    }


def _automatic_broker_preview_firewall(*, sym, side, bot, client_tag, live_send_enabled):
    """Retorna bloqueio para previews automáticos de bots específicos antes de tocar no broker."""
    bot_key = _bot_key_for_firewall(bot)
    if not BROKER_AUTO_PREVIEW_FIREWALL_ENABLED:
        return {"blocked": False, "reason": "BROKER_AUTO_PREVIEW_FIREWALL_ENABLED=false", "bot_key": bot_key}
    if live_send_enabled:
        return {"blocked": False, "reason": "live_send_enabled=true", "bot_key": bot_key}
    if bot_key not in BROKER_BLOCK_AUTOMATIC_PREVIEW_BOTS:
        return {"blocked": False, "reason": f"bot fora da lista bloqueada: {bot_key}", "bot_key": bot_key}
    return {
        "blocked": True,
        "reason": f"preview automático bloqueado para bot={bot_key}; envio real desarmado/preflight não manual",
        "bot_key": bot_key,
        "symbol": sym,
        "side": side,
        "client_tag": client_tag,
        "blocked_bots": sorted(BROKER_BLOCK_AUTOMATIC_PREVIEW_BOTS),
    }


def _broker_rpg_v1_bool_env(names, default=False):
    for name in names:
        try:
            if name in os.environ:
                return env_bool(name, default), name
        except Exception:
            pass
    return bool(default), None


def _broker_rpg_v1_norm_symbol(value):
    return str(value or "").upper().strip().replace("/USDT:USDT", "USDT").replace("/USDT", "USDT").replace(":USDT", "").replace("-", "").replace("/", "")


def _broker_rpg_v1_norm_side(value):
    side = str(value or "").upper().strip()
    if side in {"BUY", "LONG"}:
        return "LONG"
    if side in {"SELL", "SHORT"}:
        return "SHORT"
    return side


def _broker_rpg_v1_open_positions_count(exchange_client=None):
    try:
        if exchange_client is None:
            positions = get_positions(strict=True)
        else:
            try:
                positions = exchange_client.fetch_positions(None)
            except TypeError:
                positions = exchange_client.fetch_positions()
            if not isinstance(positions, (list, tuple)) or any(
                not isinstance(position, dict) for position in positions
            ):
                raise ValueError("broker positions response invalid")
    except Exception as exc:
        error = (
            "broker positions response invalid"
            if isinstance(exc, ValueError)
            else "broker positions read failed"
        )
        return {"ok": False, "count": None, "error": error, "positions_checked": False}
    if not isinstance(positions, (list, tuple)):
        return {
            "ok": False,
            "count": None,
            "error": "broker positions response invalid",
            "positions_checked": False,
        }
    open_items = []
    for p in positions:
        if not isinstance(p, dict):
            return {
                "ok": False,
                "count": None,
                "error": "broker positions row invalid",
                "positions_checked": False,
            }
        raw_info = p.get("info")
        if raw_info is not None and not isinstance(raw_info, dict):
            return {
                "ok": False,
                "count": None,
                "error": "broker positions info invalid",
                "positions_checked": False,
            }
        info = raw_info if isinstance(raw_info, dict) else {}
        candidates = [
            p.get("contracts"), p.get("amount"), p.get("positionAmt"),
            p.get("positionAmount"), p.get("positionQty"), p.get("notional"),
            p.get("positionValue"), info.get("positionAmt"),
            info.get("positionValue"), info.get("availableAmt"), info.get("size"),
        ]
        quantities = []
        for value in candidates:
            if value is None or (isinstance(value, str) and not value.strip()):
                continue
            if isinstance(value, bool):
                return {
                    "ok": False,
                    "count": None,
                    "error": "broker positions quantity invalid",
                    "positions_checked": False,
                }
            try:
                quantity = float(value)
            except Exception:
                return {
                    "ok": False,
                    "count": None,
                    "error": "broker positions quantity invalid",
                    "positions_checked": False,
                }
            if not math.isfinite(quantity):
                return {
                    "ok": False,
                    "count": None,
                    "error": "broker positions quantity invalid",
                    "positions_checked": False,
                }
            quantities.append(abs(quantity))
        if not quantities:
            return {
                "ok": False,
                "count": None,
                "error": "broker positions quantity missing",
                "positions_checked": False,
            }
        if any(quantity > 0 for quantity in quantities):
            open_items.append({
                "symbol": p.get("symbol") or info.get("symbol"),
                "side": p.get("side") or info.get("positionSide"),
                "position_side": p.get("positionSide") or info.get("positionSide"),
                "contracts": p.get("contracts") or info.get("positionAmt"),
                "notional": p.get("notional") or p.get("positionValue") or info.get("positionValue"),
            })
    return {"ok": True, "count": len(open_items), "open_items": open_items[:10], "positions_checked": True}


def _broker_rpg_v1_persistent_disk_space():
    """Read free space for the persistent data volume; never writes to it."""
    try:
        usage = shutil.disk_usage(CENTRAL_DATA_DIR)
        return {
            "ok": True,
            "path": str(CENTRAL_DATA_DIR),
            "total_bytes": int(usage.total),
            "used_bytes": int(usage.used),
            "free_bytes": int(usage.free),
        }
    except Exception as exc:
        return {
            "ok": False,
            "path": str(CENTRAL_DATA_DIR),
            "error_type": type(exc).__name__,
        }


def broker_paper_persistence_guard_v1_validate():
    """Fail closed before a PAPER preview when its persistent audit volume is unhealthy."""
    disk_space = _broker_rpg_v1_persistent_disk_space()
    free_bytes = None
    try:
        if disk_space.get("ok") is True:
            free_bytes = int(disk_space.get("free_bytes"))
    except (TypeError, ValueError):
        free_bytes = None
    allowed = (
        free_bytes is not None
        and free_bytes >= BROKER_PAPER_MIN_FREE_DISK_BYTES
    )
    return {
        "ok": allowed,
        "allowed": allowed,
        "status": "PAPER_PERSISTENCE_READY" if allowed else "PAPER_PERSISTENCE_BLOCKED",
        "free_bytes": free_bytes,
        "minimum_free_bytes": BROKER_PAPER_MIN_FREE_DISK_BYTES,
        "disk_measurement_ok": disk_space.get("ok") is True,
        "error_type": disk_space.get("error_type") if disk_space.get("ok") is not True else None,
    }


FALCON_REAL_POSITION_OWNERSHIP_LIMIT_V1_VERSION = "2026-07-16-FALCON-REAL-POSITION-OWNERSHIP-LIMIT-V1"
FALCON_OWNERSHIP_EVIDENCE_MAX_AGE_SECONDS = 30.0


def _broker_validate_falcon_ownership_limit(evidence, *, symbol, side, position_snapshot, max_positions):
    """Fail closed unless fresh Central evidence matches the Broker snapshot."""
    reasons = []
    evidence = evidence if isinstance(evidence, dict) else {}
    if evidence.get("version") != FALCON_REAL_POSITION_OWNERSHIP_LIMIT_V1_VERSION:
        reasons.append("ownership evidence version mismatch")
    if evidence.get("allowed") is not True:
        reasons.append("ownership evidence did not allow entry")
    if evidence.get("audit_ok") is not True or evidence.get("registry_mode_ok") is not True:
        reasons.append("audit or Registry ownership not confirmed")
    if evidence.get("operational_action_performed") is not False:
        reasons.append("ownership evidence action marker invalid")
    for key in (
        "falcon_central_only_pending_count",
        "falcon_ownership_uncertain_count",
        "central_bingx_critical_divergence_count",
        "manual_same_symbol_side_count",
        "manual_same_symbol_opposite_ambiguous_count",
    ):
        try:
            if int(evidence.get(key) or 0) != 0:
                reasons.append(f"{key} is not zero")
        except (TypeError, ValueError):
            reasons.append(f"{key} is invalid")
    symbol_key = _broker_rpg_v1_norm_symbol(symbol)
    side_key = _broker_rpg_v1_norm_side(side)
    if evidence.get("requested_symbol") != symbol_key:
        reasons.append("ownership evidence symbol mismatch")
    if evidence.get("requested_side") != side_key:
        reasons.append("ownership evidence side mismatch")
    try:
        age = time.time() - float(evidence.get("generated_epoch"))
        if age < -1.0 or age > FALCON_OWNERSHIP_EVIDENCE_MAX_AGE_SECONDS:
            reasons.append("ownership evidence expired")
    except (TypeError, ValueError):
        reasons.append("ownership evidence timestamp missing")
    try:
        falcon_count = int(evidence.get("falcon_owned_limit_count"))
        if falcon_count < 0 or falcon_count >= int(max_positions):
            reasons.append("Falcon own position limit reached or invalid")
    except (TypeError, ValueError):
        falcon_count = None
        reasons.append("Falcon own position count missing")

    position_snapshot = position_snapshot if isinstance(position_snapshot, dict) else {}
    actual_items = position_snapshot.get("open_items") if isinstance(position_snapshot.get("open_items"), list) else []
    actual_keys = sorted({
        f"{_broker_rpg_v1_norm_symbol(item.get('symbol'))}|{_broker_rpg_v1_norm_side(item.get('side'))}"
        for item in actual_items if isinstance(item, dict)
    })
    expected_keys = sorted({str(item) for item in (evidence.get("broker_position_keys") or [])})
    if not position_snapshot.get("ok"):
        reasons.append("Broker position snapshot unavailable")
    try:
        if int(position_snapshot.get("count") or 0) != int(evidence.get("broker_bingx_open_count") or 0):
            reasons.append("Broker position count changed after Central decision")
    except (TypeError, ValueError):
        reasons.append("Broker position count evidence is invalid")
    if actual_keys != expected_keys:
        reasons.append("Broker position keys changed after Central decision")
    return {
        "ok": not reasons,
        "allowed": not reasons,
        "status": "FALCON_OWNERSHIP_LIMIT_EVIDENCE_CONFIRMED" if not reasons else "FALCON_OWNERSHIP_LIMIT_EVIDENCE_BLOCKED",
        "version": FALCON_REAL_POSITION_OWNERSHIP_LIMIT_V1_VERSION,
        "reasons": reasons,
        "falcon_owned_limit_count": falcon_count,
        "broker_position_keys": actual_keys,
        "manual_external_ignored_for_falcon_own_limit": evidence.get("manual_external_ignored_for_falcon_own_limit") is True,
    }


def broker_real_pilot_guard_v1_validate(*, symbol, side, bot=None, notional_usdt=None, preview=None, reduce_only=False, live_send_enabled=False, client_tag=None, falcon_position_ownership_limit=None):
    pilot_enabled, pilot_source = _broker_rpg_v1_bool_env([
        "CENTRAL_REAL_PILOT_ENABLED", "REAL_PILOT_ENABLED", "EXECUTION_REAL_PILOT_ENABLED", "BINGX_REAL_PILOT_ENABLED"
    ], False)
    central_real_enabled, central_real_source = _broker_rpg_v1_bool_env([
        "CENTRAL_REAL_EXECUTION_ENABLED", "REAL_EXECUTION_ENABLED", "EXECUTION_REAL_ENABLED", "ENABLE_REAL_EXECUTION"
    ], False)
    bot_key = _infer_bot_for_audit(bot=bot, client_tag=client_tag)
    symbol_key = _broker_rpg_v1_norm_symbol(symbol)
    preview = preview if isinstance(preview, dict) else {}
    effective_notional = round_float(
        preview.get("actual_exposure_usdt")
        or preview.get("effective_notional_usdt")
        or preview.get("notional_usdt")
        or notional_usdt,
        8,
        None,
    )
    checks = []
    reasons = []

    def add(code, ok, message, details=None):
        item = {"code": code, "ok": bool(ok), "message": message, "details": details or {}}
        checks.append(item)
        if not ok:
            reasons.append(message)
        return item

    if not live_send_enabled:
        return {
            "ok": True,
            "allowed": True,
            "applies": False,
            "status": "BROKER_REAL_PILOT_GUARD_NOT_APPLICABLE",
            "version": "2026-07-08-BROKER-REAL-PILOT-GUARD-V1",
            "reason": "live_send_enabled=false; broker ficará em preview/dry-run",
        }

    if reduce_only and BROKER_REAL_PILOT_ALLOW_REDUCE_ONLY_ALWAYS:
        return {
            "ok": True,
            "allowed": True,
            "applies": True,
            "status": "BROKER_REAL_PILOT_REDUCE_ONLY_ALLOWED",
            "version": "2026-07-08-BROKER-REAL-PILOT-GUARD-V1",
            "bot": bot_key,
            "symbol": symbol_key,
            "reduce_only": True,
            "reasons": [],
            "checks": [],
        }

    add("BROKER_REAL_PILOT_GUARD_ENABLED", BROKER_REAL_PILOT_GUARD_ENABLED, "BROKER_REAL_PILOT_GUARD_ENABLED=false")
    add("CENTRAL_REAL_PILOT_ENABLED", pilot_enabled, "CENTRAL_REAL_PILOT_ENABLED/REAL_PILOT_ENABLED precisa estar true", {"source": pilot_source})
    add("CENTRAL_REAL_EXECUTION_ENABLED", central_real_enabled, "CENTRAL_REAL_EXECUTION_ENABLED precisa estar true", {"source": central_real_source})
    add("ENABLE_REAL_TRADING", ENABLE_REAL_TRADING is True, "ENABLE_REAL_TRADING precisa estar true")
    add("BROKER_DRY_RUN_FALSE", BROKER_DRY_RUN is False, "BROKER_DRY_RUN precisa estar false")
    add("EXECUTION_MODE_LIVE", EXECUTION_MODE == "LIVE", "EXECUTION_MODE precisa estar LIVE")
    add("BOT_ALLOWED", bot_key in BROKER_REAL_PILOT_ALLOWED_BOTS, f"Bot {bot_key} não está liberado no broker", {"allowed_bots": sorted(BROKER_REAL_PILOT_ALLOWED_BOTS)})
    symbol_allowed = "*" in BROKER_REAL_PILOT_ALLOWED_SYMBOLS or symbol_key in BROKER_REAL_PILOT_ALLOWED_SYMBOLS
    add("SYMBOL_ALLOWED", symbol_allowed, f"Símbolo {symbol_key} não está liberado no broker", {"allowed_symbols": sorted(BROKER_REAL_PILOT_ALLOWED_SYMBOLS)})
    add("NOTIONAL_LIMIT", effective_notional is not None and float(effective_notional) <= BROKER_REAL_PILOT_MAX_NOTIONAL_USDT, f"Notional {effective_notional} USDT acima do limite {BROKER_REAL_PILOT_MAX_NOTIONAL_USDT} USDT", {"notional_usdt": effective_notional, "max_notional_usdt": BROKER_REAL_PILOT_MAX_NOTIONAL_USDT})
    disk_space = _broker_rpg_v1_persistent_disk_space()
    disk_ok = bool(
        disk_space.get("ok") is True
        and int(disk_space.get("free_bytes") or 0) >= BROKER_REAL_PILOT_MIN_FREE_DISK_BYTES
    )
    add(
        "PERSISTENT_DISK_FREE_SPACE",
        disk_ok,
        "Espaço livre insuficiente ou não confirmado no disco persistente para uma nova entrada LIVE",
        {
            **disk_space,
            "minimum_free_bytes": BROKER_REAL_PILOT_MIN_FREE_DISK_BYTES,
        },
    )
    pos_count = _broker_rpg_v1_open_positions_count()
    ownership_validation = None
    if bot_key == "FALCON":
        ownership_validation = _broker_validate_falcon_ownership_limit(
            falcon_position_ownership_limit,
            symbol=symbol_key,
            side=side,
            position_snapshot=pos_count,
            max_positions=BROKER_REAL_PILOT_MAX_OPEN_POSITIONS,
        )
        open_ok = ownership_validation.get("allowed") is True
        add(
            "FALCON_OWN_REAL_POSITION_LIMIT",
            open_ok,
            (
                f"Limite próprio Falcon confirmado: {ownership_validation.get('falcon_owned_limit_count')} / {BROKER_REAL_PILOT_MAX_OPEN_POSITIONS}; posição manual/externa não consome o limite."
                if open_ok
                else "Ownership/limite próprio Falcon ausente, alterado ou não confirmado."
            ),
            {"position_snapshot": pos_count, "ownership_validation": ownership_validation},
        )
    else:
        open_ok = bool(pos_count.get("ok") and int(pos_count.get("count") or 0) < BROKER_REAL_PILOT_MAX_OPEN_POSITIONS)
        if not pos_count.get("ok") and BROKER_REAL_PILOT_FAIL_CLOSED:
            open_ok = False
        add("MAX_OPEN_REAL_POSITIONS", open_ok, f"Limite de posições reais atingido ou não confirmado: {pos_count.get('count')} / {BROKER_REAL_PILOT_MAX_OPEN_POSITIONS}", pos_count)

    allowed = len(reasons) == 0
    return {
        "ok": allowed,
        "allowed": allowed,
        "applies": True,
        "status": "BROKER_REAL_PILOT_GUARD_ALLOWED" if allowed else "BLOCKED_BY_BROKER_REAL_PILOT_GUARD",
        "version": "2026-07-08-BROKER-REAL-PILOT-GUARD-V1",
        "ts": agora_sp_str(),
        "bot": bot_key,
        "symbol": symbol_key,
        "side": str(side or "").upper(),
        "notional_usdt": effective_notional,
        "max_notional_usdt": BROKER_REAL_PILOT_MAX_NOTIONAL_USDT,
        "max_open_positions": BROKER_REAL_PILOT_MAX_OPEN_POSITIONS,
        "open_positions": pos_count,
        "falcon_position_ownership_limit": ownership_validation,
        "checks": checks,
        "reasons": reasons,
        "token_value_exposed": False,
    }

def _confirm_entry_margin_and_leverage(ex, symbol, leverage, position_side):
    """Fail closed unless the exchange reads back the requested entry setup."""
    result = {
        "ok": False,
        "margin_set": "NOT_CONFIRMED",
        "leverage_set": "NOT_CONFIRMED",
        "margin_mode_confirmed": None,
        "leverage_confirmed": None,
        "reason": None,
    }
    try:
        ex.set_margin_mode(BINGX_MARGIN_MODE, symbol)
        result["margin_set"] = "REQUEST_ACCEPTED"
    except Exception:
        # "Already configured" is not proof; a factual readback may still pass.
        result["margin_set"] = "REQUEST_FAILED"
    try:
        ex.set_leverage(leverage, symbol, {"side": position_side or "BOTH"})
        result["leverage_set"] = "REQUEST_ACCEPTED"
    except Exception:
        result["leverage_set"] = "REQUEST_FAILED"

    try:
        margin_read = ex.fetch_margin_mode(symbol)
        leverage_read = ex.fetch_leverage(symbol)
    except Exception:
        result["reason"] = "ENTRY_SETUP_READBACK_UNAVAILABLE"
        return result

    margin_read = margin_read if isinstance(margin_read, dict) else {}
    leverage_read = leverage_read if isinstance(leverage_read, dict) else {}
    margin_info = margin_read.get("info") if isinstance(margin_read.get("info"), dict) else {}
    leverage_info = leverage_read.get("info") if isinstance(leverage_read.get("info"), dict) else {}
    actual_mode = (
        margin_read.get("marginMode") or margin_read.get("margin_mode")
        or margin_info.get("marginMode") or margin_info.get("marginType")
    )
    actual_mode = str(actual_mode or "").lower().strip()
    requested_mode = str(BINGX_MARGIN_MODE or "").lower().strip()
    if actual_mode == "crossed":
        actual_mode = "cross"
    if requested_mode == "crossed":
        requested_mode = "cross"
    if position_side:
        leverage_field = "longLeverage" if position_side == "LONG" else "shortLeverage"
        actual_leverage = leverage_read.get(leverage_field) or leverage_info.get(leverage_field)
    else:
        actual_leverage = {
            "long": leverage_read.get("longLeverage") or leverage_info.get("longLeverage"),
            "short": leverage_read.get("shortLeverage") or leverage_info.get("shortLeverage"),
        }
    try:
        leverage_matches = (
            all(float(value) == float(leverage) for value in actual_leverage.values())
            if isinstance(actual_leverage, dict)
            else float(actual_leverage) == float(leverage)
        )
    except (TypeError, ValueError):
        leverage_matches = False
    result["margin_mode_confirmed"] = actual_mode or None
    result["leverage_confirmed"] = actual_leverage
    result["ok"] = bool(requested_mode and actual_mode == requested_mode and leverage_matches)
    if not result["ok"]:
        result["reason"] = "ENTRY_SETUP_READBACK_MISMATCH"
    return result


@guard_new_live_entries(RUNTIME_DRAIN, is_real_live_send_enabled)
def place_market_order(
    symbol,
    side,
    margin_usdt=None,
    reduce_only=False,
    client_tag=None,
    leverage=None,
    bot=None,
    notional_usdt=None,
    risk_pct=None,
    free_balance_usdt=None,
    execution_auth_token=None,
    stop_loss_price=None,
    falcon_position_ownership_limit=None,
    disaster_stop_client_order_id_factory=None,
    entry_client_order_id_unique=None,
    client_order_id_reservation=None,
    client_order_id_reservation_verifier=None,
):
    """
    Broker V2.6.1 — Preview Isolation.

    Regra de ouro:
    - VERIFY, PAPER, READY, BROKER_DRY_RUN=true ou ENABLE_REAL_TRADING=false:
      monta preview, assinatura e constraints, mas retorna ANTES de create_order().
    - create_order() só pode ser chamado quando:
      EXECUTION_MODE=LIVE + ENABLE_REAL_TRADING=true + BROKER_DRY_RUN=false.
    """
    started = time.perf_counter()
    disaster_stop_result = None  # V2.7.3: inicializada dentro de place_market_order
    sym = normalize_symbol(symbol)
    order_side = normalize_side(side)

    cfg = execution_config_for_bot(bot=bot, margin_usdt=margin_usdt, leverage=leverage)
    margin = cfg["margin_usdt"]
    lev = cfg["leverage"]
    planned_exposure = float(notional_usdt) if notional_usdt is not None else cfg["effective_notional_usdt"]

    if margin <= 0 or planned_exposure <= 0:
        result = {
            "ok": False,
            "status": "REJECTED",
            "sent": False,
            "error": "margin/planned_exposure inválido",
            "symbol": sym,
            "margin_usdt": margin,
            "leverage": lev,
            "notional_usdt": planned_exposure,
        }
        log_execution_audit_event({"event": "BROKER_REJECTED_INVALID_SIZE", **result})
        return result

    live_send_enabled = is_real_live_send_enabled()
    audit_bot = _infer_bot_for_audit(bot=bot, client_tag=client_tag)

    # PAPER/VERIFY previews still write execution and audit records to /data.
    # Do not label a preview as successful if durable logging is already below
    # the safety margin (or cannot be measured). This guard never blocks the
    # reduce-only LIVE close path because it applies only while real sending is off.
    if not live_send_enabled:
        paper_persistence = broker_paper_persistence_guard_v1_validate()
        if paper_persistence.get("allowed") is not True:
            print(
                "PAPER_PREVIEW_BLOCKED_PERSISTENT_DISK "
                f"status={paper_persistence.get('status')} "
                f"free_bytes={paper_persistence.get('free_bytes')}"
            )
            return {
                "ok": False,
                "status": "PAPER_PERSISTENCE_BLOCKED",
                "sent": False,
                "order_attempted": False,
                "no_order_sent": True,
                "symbol": sym,
                "side": order_side,
                "bot": audit_bot,
                "reason": "Persistent audit storage is below the required margin or cannot be measured.",
                "persistence_guard": paper_persistence,
                "live_send_enabled": False,
            }

    preview_firewall = _automatic_broker_preview_firewall(
        sym=sym,
        side=order_side,
        bot=audit_bot,
        client_tag=client_tag,
        live_send_enabled=live_send_enabled,
    )
    if preview_firewall.get("blocked"):
        result = {
            "ok": False,
            "status": BROKER_AUTO_PREVIEW_FIREWALL_STATUS,
            "sent": False,
            "symbol": sym,
            "side": order_side,
            "bot": audit_bot,
            "execution_classification": _classify_preview_audit(bot=audit_bot, client_tag=client_tag, status=BROKER_AUTO_PREVIEW_FIREWALL_STATUS, sent=False, live_send_enabled=live_send_enabled),
            "margin_usdt": margin,
            "leverage": lev,
            "notional_usdt": planned_exposure,
            "client_order_id": client_tag,
            "reason": preview_firewall.get("reason"),
            "preview_firewall": preview_firewall,
            "preview_isolation": True,
            "live_send_enabled": False,
            "latency_ms": round((time.perf_counter() - started) * 1000, 2),
        }
        log_execution_event({
            "event": "place_market_order",
            "mode": EXECUTION_MODE,
            "status": result.get("status"),
            "sent": False,
            "symbol": result.get("symbol"),
            "side": result.get("side"),
            "bot": result.get("bot"),
            "execution_classification": result.get("execution_classification"),
            "client_order_id": result.get("client_order_id"),
            "reason": result.get("reason"),
            "preview_firewall": preview_firewall,
        })
        log_execution_audit_event({
            "event": BROKER_AUTO_PREVIEW_FIREWALL_STATUS,
            **result,
        })
        return result

    # SEMPRE monta preview antes, tanto para validação quanto para a ordem real.
    try:
        preview = build_order_preview(
            sym,
            side,
            margin_usdt=margin,
            reduce_only=reduce_only,
            client_tag=client_tag,
            leverage=lev,
            bot=bot,
            notional_usdt=planned_exposure,
            risk_pct=risk_pct,
            free_balance_usdt=free_balance_usdt,
        )
    except Exception as exc:
        result = {
            "ok": False,
            "status": "PREVIEW_ERROR",
            "sent": False,
            "symbol": sym,
            "side": order_side,
            "margin_usdt": margin,
            "leverage": lev,
            "notional_usdt": planned_exposure,
            "error": str(exc),
            "latency_ms": round((time.perf_counter() - started) * 1000, 2),
        }
        log_execution_event({"event": "place_market_order", **result})
        log_execution_audit_event({"event": "BROKER_PREVIEW_ERROR", **result})
        return result

    # Se constraints existirem e falharem, nunca envia.
    if preview.get("constraints_ok") is False:
        result = dict(preview)
        result.update({
            "ok": False,
            "status": "CONSTRAINTS_BLOCKED",
            "sent": False,
            "reason": "Exchange constraints bloquearam a ordem antes do envio.",
            "preview_isolation": True,
            "live_send_enabled": live_send_enabled,
        })
        log_execution_event({
            "event": "place_market_order",
            "mode": EXECUTION_MODE,
            "status": result.get("status"),
            "sent": False,
            "symbol": result.get("symbol"),
            "side": result.get("side"),
            "position_side": result.get("position_side"),
            "margin_usdt": result.get("margin_usdt"),
            "leverage": result.get("leverage"),
            "notional_usdt": result.get("notional_usdt"),
            "amount": result.get("amount"),
            "price_ref": result.get("price_ref"),
            "client_order_id": result.get("client_order_id"),
            "constraint_reasons": result.get("constraint_reasons"),
        })
        log_execution_audit_event({
            "event": "BROKER_CONSTRAINTS_BLOCKED",
            "sent": False,
            "symbol": result.get("symbol"),
            "side": result.get("side"),
            "position_side": result.get("position_side"),
            "margin_usdt": result.get("margin_usdt"),
            "leverage": result.get("leverage"),
            "notional_usdt": result.get("notional_usdt"),
            "amount": result.get("amount"),
            "price_ref": result.get("price_ref"),
            "client_order_id": result.get("client_order_id"),
            "constraint_reasons": result.get("constraint_reasons"),
            "preview_isolation": True,
        })
        return result

    # PREVIEW ISOLATION: se não está 100% LIVE real, retorna aqui.
    # NUNCA chama create_order() neste bloco.
    if not live_send_enabled:
        result = dict(preview)
        result.update({
            "ok": bool(preview.get("ok")),
            "status": "VERIFY" if EXECUTION_MODE == "VERIFY" else "DRY_RUN",
            "sent": False,
            "bot": audit_bot,
            "execution_classification": _classify_preview_audit(
                bot=audit_bot,
                client_tag=client_tag,
                status=("VERIFY" if EXECUTION_MODE == "VERIFY" else "DRY_RUN"),
                sent=False,
                live_send_enabled=live_send_enabled,
            ),
            "reason": "PREVIEW_ISOLATION: EXECUTION_MODE não LIVE ou ENABLE_REAL_TRADING=false ou BROKER_DRY_RUN=true",
            "preview_isolation": True,
            "live_send_enabled": False,
        })
        execution_log_ok = log_execution_event({
            "event": "place_market_order",
            "mode": EXECUTION_MODE,
            "status": result.get("status"),
            "sent": False,
            "symbol": result.get("symbol"),
            "side": result.get("side"),
            "bot": result.get("bot"),
            "execution_classification": result.get("execution_classification"),
            "position_side": result.get("position_side"),
            "margin_usdt": result.get("margin_usdt"),
            "leverage": result.get("leverage"),
            "notional_usdt": result.get("notional_usdt"),
            "planned_exposure_usdt": result.get("planned_exposure_usdt"),
            "actual_exposure_usdt": result.get("actual_exposure_usdt"),
            "amount": result.get("amount"),
            "price_ref": result.get("price_ref"),
            "client_order_id": result.get("client_order_id"),
            "latency_ms": result.get("latency_ms"),
            "payload": result.get("payload"),
            "precision": result.get("precision"),
            "market_id": result.get("market_id"),
            "market_symbol": result.get("market_symbol"),
            "effective_notional_usdt": result.get("effective_notional_usdt"),
            "signature_ok": result.get("signature_ok"),
            "risk_pct": result.get("risk_pct"),
            "estimated_max_loss_usdt": result.get("estimated_max_loss_usdt"),
            "preview_isolation": True,
        })
        audit_log_ok = log_execution_audit_event({
            "event": "BROKER_PREVIEW_ISOLATED",
            "status": result.get("status"),
            "sent": False,
            "symbol": result.get("symbol"),
            "side": result.get("side"),
            "bot": result.get("bot"),
            "execution_classification": result.get("execution_classification"),
            "position_side": result.get("position_side"),
            "margin_usdt": result.get("margin_usdt"),
            "leverage": result.get("leverage"),
            "notional_usdt": result.get("notional_usdt"),
            "planned_exposure_usdt": result.get("planned_exposure_usdt"),
            "actual_exposure_usdt": result.get("actual_exposure_usdt"),
            "amount": result.get("amount"),
            "price_ref": result.get("price_ref"),
            "client_order_id": result.get("client_order_id"),
            "constraints_ok": result.get("constraints_ok"),
            "signature_ok": result.get("signature_ok"),
            "risk_pct": result.get("risk_pct"),
            "estimated_max_loss_usdt": result.get("estimated_max_loss_usdt"),
            "payload": result.get("payload"),
            "preview_isolation": True,
            "live_send_enabled": False,
        })
        if execution_log_ok is not True or audit_log_ok is not True:
            result.update({
                "ok": False,
                "status": "PAPER_PERSISTENCE_BLOCKED",
                "sent": False,
                "order_attempted": False,
                "no_order_sent": True,
                "reason": "PAPER preview audit records could not be persisted.",
                "persistence_guard": {
                    "allowed": False,
                    "status": "PAPER_PERSISTENCE_BLOCKED",
                    "execution_log_ok": execution_log_ok is True,
                    "audit_log_ok": audit_log_ok is True,
                },
            })
        return result

    # A partir daqui é LIVE real autorizado pelas envs, mas ainda precisa passar pelo Real Pilot Guard do broker.
    try:
        exact_entry_client_order_id = validate_broker_client_order_id(
            preview.get("client_order_id") if isinstance(preview, dict) else client_tag,
            required=True,
        )
    except Exception as exc:
        result = {
            "ok": False,
            "status": str(exc)
            if str(exc).startswith("CLIENT_ORDER_ID_")
            else "CLIENT_ORDER_ID_REQUIRED",
            "sent": False,
            "send_attempted": False,
            "send_outcome_unknown": False,
            "symbol": sym,
            "side": order_side,
            "bot": audit_bot,
            "client_order_id": None,
            "preview_isolation": True,
            "live_send_enabled": live_send_enabled,
        }
        log_execution_audit_event({
            "event": "BROKER_CLIENT_ORDER_ID_RESERVATION_BLOCKED", **result
        })
        return result
    entry_reservation_verification = _broker_account_reservation_verification(
        client_order_id_reservation,
        exact_entry_client_order_id,
        reservation_verifier=client_order_id_reservation_verifier,
    )
    if not entry_reservation_verification.get("ok"):
        result = {
            "ok": False,
            "status": entry_reservation_verification.get("status")
            or "CLIENT_ORDER_ID_RESERVATION_REQUIRED",
            "sent": False,
            "send_attempted": False,
            "send_outcome_unknown": False,
            "symbol": sym,
            "side": order_side,
            "bot": audit_bot,
            "client_order_id": exact_entry_client_order_id,
            "reservation_verification": entry_reservation_verification,
            "preview_isolation": True,
            "live_send_enabled": live_send_enabled,
        }
        log_execution_audit_event({
            "event": "BROKER_CLIENT_ORDER_ID_RESERVATION_BLOCKED", **result
        })
        return result

    real_pilot_guard = broker_real_pilot_guard_v1_validate(
        symbol=sym,
        side=order_side,
        bot=audit_bot,
        notional_usdt=planned_exposure,
        preview=preview,
        reduce_only=reduce_only,
        live_send_enabled=live_send_enabled,
        client_tag=client_tag,
        falcon_position_ownership_limit=falcon_position_ownership_limit,
    )
    if not real_pilot_guard.get("allowed"):
        result = {
            "ok": False,
            "status": "BLOCKED_BY_BROKER_REAL_PILOT_GUARD",
            "sent": False,
            "symbol": sym,
            "side": order_side,
            "bot": audit_bot,
            "position_side": bingx_position_side(side),
            "margin_usdt": margin,
            "leverage": lev,
            "notional_usdt": planned_exposure,
            "preview": preview,
            "real_pilot_guard_v1": real_pilot_guard,
            "preview_isolation": True,
            "live_send_enabled": live_send_enabled,
            "error": "; ".join(real_pilot_guard.get("reasons") or ["Real Pilot Guard bloqueou envio real"]),
            "latency_ms": round((time.perf_counter() - started) * 1000, 2),
        }
        log_execution_event({"event": "place_market_order", **result})
        log_execution_audit_event({"event": "BROKER_REAL_PILOT_GUARD_BLOCKED", **result})
        return result

    # LIVE real autorizado pelas envs e pelo piloto, mas ainda exige token efêmero do Execution Engine.
    auth_payload = validate_execution_auth_token(
        execution_auth_token,
        context={
            "symbol": sym,
            "side": order_side,
            "position_side": bingx_position_side(side),
            "margin_usdt": margin,
            "leverage": lev,
            "planned_exposure": planned_exposure,
            "client_tag": client_tag,
        },
        consume=True,
    )
    if not auth_payload.get("ok"):
        result = {
            "ok": False,
            "status": "EXECUTION_AUTH_DENIED",
            "sent": False,
            "symbol": sym,
            "side": order_side,
            "position_side": bingx_position_side(side),
            "margin_usdt": margin,
            "leverage": lev,
            "notional_usdt": planned_exposure,
            "preview": preview,
            "disaster_stop": disaster_stop_result,
            "preview_isolation": True,
            "live_send_enabled": live_send_enabled,
            "auth": auth_payload,
            "error": auth_payload.get("reason"),
            "latency_ms": round((time.perf_counter() - started) * 1000, 2),
        }
        log_execution_event({"event": "place_market_order", **result})
        log_execution_audit_event({"event": "BROKER_EXECUTION_AUTH_DENIED", **result})
        return result

    stop_validation = _live_disaster_stop_preflight(
        side,
        preview.get("price_ref") if isinstance(preview, dict) else None,
        stop_loss_price,
    )
    if not stop_validation.get("ok"):
        result = {
            "ok": False,
            "status": "DISASTER_STOP_REQUIRED_BLOCKED",
            "sent": False,
            "symbol": sym,
            "side": order_side,
            "position_side": bingx_position_side(side),
            "margin_usdt": margin,
            "leverage": lev,
            "notional_usdt": planned_exposure,
            "preview": preview,
            "preview_isolation": True,
            "live_send_enabled": live_send_enabled,
            "stop_validation": stop_validation,
            "error": stop_validation.get("reason"),
            "latency_ms": round((time.perf_counter() - started) * 1000, 2),
        }
        log_execution_event({"event": "place_market_order", **result})
        log_execution_audit_event({"event": "BROKER_DISASTER_STOP_REQUIRED_BLOCKED", **result})
        return result

    ready = ready_check(cache_seconds=0)
    if not ready.get("ok"):
        result = {
            "ok": False,
            "status": "NOT_READY",
            "sent": False,
            "symbol": sym,
            "error": ready.get("error"),
            "ready": ready,
            "preview_isolation": True,
            "live_send_enabled": live_send_enabled,
        }
        log_execution_event({"event": "place_market_order", **result})
        log_execution_audit_event({"event": "BROKER_NOT_READY", **result})
        return result

    amount = preview["amount"]
    price = preview["price_ref"]

    params = {}
    if reduce_only:
        params["reduceOnly"] = True
    position_side = bingx_position_side(side)
    if position_side:
        params["positionSide"] = position_side
    if client_tag:
        params["clientOrderId"] = validate_broker_client_order_id(
            client_tag, required=True
        )

    entry_send_state = {
        "phase": "PRE_SEND_SETUP",
        "send_attempted": False,
        "create_returned": False,
    }
    entry_send_attempted = False
    entry_create_returned = False
    entry_order_id = None
    ex = exchange()
    try:
        setup_confirmation = (
            {"ok": True, "margin_set": "SKIPPED_REDUCE_ONLY", "leverage_set": "SKIPPED_REDUCE_ONLY"}
            if reduce_only else _confirm_entry_margin_and_leverage(ex, sym, lev, position_side)
        )
        margin_set = setup_confirmation.get("margin_set")
        leverage_set = setup_confirmation.get("leverage_set")
        if not setup_confirmation.get("ok"):
            result = {
                "ok": False,
                "status": "BROKER_ENTRY_SETUP_UNCONFIRMED",
                "sent": False,
                "send_attempted": False,
                "symbol": sym,
                "side": order_side,
                "margin_usdt": margin,
                "leverage": lev,
                "notional_usdt": planned_exposure,
                "setup_confirmation": setup_confirmation,
            }
            log_execution_event({"event": "place_market_order", **result})
            log_execution_audit_event({"event": "BROKER_ENTRY_SETUP_UNCONFIRMED", **result})
            return result

        entry_create_result = _create_order_with_reserved_attempt(
            ex,
            sym,
            "market",
            order_side,
            amount,
            None,
            params,
            client_order_id_reservation=client_order_id_reservation,
            expected_reservation_roles={ROLE_ENTRY},
            client_order_id_reservation_verifier=client_order_id_reservation_verifier,
            send_state=entry_send_state,
        )
        entry_sent = entry_create_result.get("sent")
        entry_send_attempted = bool(
            entry_create_result.get("send_attempted")
        )
        entry_outcome_unknown = bool(
            entry_create_result.get("send_outcome_unknown")
        )
        entry_order = (
            entry_create_result.get("order")
            if isinstance(entry_create_result.get("order"), dict)
            else {}
        )
        entry_acknowledged = bool(
            entry_sent is True
            and entry_send_attempted
            and not entry_outcome_unknown
            and entry_order.get("id")
            and entry_create_result.get("returned_client_order_id_matches")
            is True
        )
        entry_outcome_persistence_ok = (
            entry_create_result.get("attempt_outcome_persistence_ok") is True
        )
        entry_ack_persistence_degraded = bool(
            entry_acknowledged and not entry_outcome_persistence_ok
        )
        entry_capacity_persistence_degraded = (
            entry_create_result.get("entry_capacity_persistence_degraded") is True
        )
        # A falha em persistir o ACK não desfaz o fato de que a entrada já
        # foi enviada.  Nesse caso, continuar exclusivamente para armar o
        # disaster stop; nunca repetir a entrada.  O resultado final permanece
        # degradado e exige reconciliação.
        if not entry_create_result.get("ok") and not entry_acknowledged:
            result = {
                "ok": False,
                "status": entry_create_result.get("status")
                or "CLIENT_ORDER_ID_RESERVATION_REQUIRED",
                "sent": entry_sent,
                "send_attempted": bool(
                    entry_create_result.get("send_attempted")
                ),
                "send_outcome_unknown": entry_outcome_unknown,
                "attempt_outcome_persistence": entry_create_result.get(
                    "attempt_outcome_persistence"
                ),
                "attempt_outcome_persistence_ok": entry_create_result.get(
                    "attempt_outcome_persistence_ok"
                ) is True,
                "reconciliation_required": bool(
                    entry_create_result.get("reconciliation_required")
                    or entry_sent is True
                    or entry_outcome_unknown
                ),
                "symbol": sym,
                "side": order_side,
                "bot": audit_bot,
                "client_order_id": exact_entry_client_order_id,
                "order_id": entry_order.get("id"),
                "returned_client_order_id": entry_create_result.get(
                    "returned_client_order_id"
                ),
                "returned_client_order_id_matches": entry_create_result.get(
                    "returned_client_order_id_matches"
                ) is True,
                "entry_acknowledged": entry_acknowledged,
                "reservation_verification": entry_create_result.get(
                    "reservation_verification"
                ),
            }
            log_execution_audit_event({
                "event": "BROKER_CLIENT_ORDER_ID_RESERVATION_BLOCKED", **result
            })
            return result
        order = entry_order
        entry_create_returned = True
        entry_order_id = (order or {}).get("id")

        disaster_stop_result = None
        if DISASTER_STOP_ENABLED:
            reservation = None
            entry_fill_source = "CREATE_ORDER_RESPONSE"
            entry_fill_evidence = validate_entry_fill_for_disaster_stop(
                order,
                expected_order_id=entry_order_id,
                expected_client_order_id=exact_entry_client_order_id,
                expected_symbol=sym,
                expected_side=order_side,
                expected_amount=amount,
            )
            entry_fill_readback = None
            if entry_fill_evidence.get("ok") is not True and entry_order_id:
                try:
                    # An acknowledged order may omit final fill facts. Read the
                    # exact order once through the already authenticated client
                    # before deciding that safe stop sizing is impossible.
                    # This is read-only; missing/conflicting facts still follow
                    # the existing fail-closed containment path.
                    readback_raw = ex.fetch_order(str(entry_order_id), sym)
                    entry_fill_readback = {
                        **_normalize_managed_order_payload(
                            readback_raw,
                            requested_symbol=sym,
                            requested_order_id=entry_order_id,
                        ),
                        "ok": True,
                        "read_only": True,
                        "sent": False,
                    }
                    readback_evidence = validate_entry_fill_for_disaster_stop(
                        entry_fill_readback,
                        expected_order_id=entry_order_id,
                        expected_client_order_id=exact_entry_client_order_id,
                        expected_symbol=sym,
                        expected_side=order_side,
                        expected_amount=amount,
                    )
                    if readback_evidence.get("ok") is True:
                        entry_fill_evidence = readback_evidence
                        entry_fill_source = "READ_ONLY_ORDER_SNAPSHOT"
                    else:
                        entry_fill_evidence = {
                            **readback_evidence,
                            "initial_ack_failed_checks": entry_fill_evidence.get(
                                "failed_checks", []
                            ),
                        }
                except Exception as exc:
                    entry_fill_readback = {
                        "ok": False,
                        "read_only": True,
                        "sent": False,
                        **_managed_exception_details(exc),
                    }
                    entry_fill_evidence = {
                        **entry_fill_evidence,
                        "readback_status": "ENTRY_FILL_READBACK_FAILED",
                    }
            entry_fill_evidence["source"] = entry_fill_source
            if entry_fill_evidence.get("ok") is not True:
                reservation = {
                    "ok": False,
                    "send_allowed": False,
                    "client_order_id_unique": False,
                    "status": "ENTRY_FILL_EVIDENCE_UNVERIFIED",
                    "entry_fill_evidence": entry_fill_evidence,
                    "entry_fill_readback": _managed_sanitize_snapshot_value(
                        entry_fill_readback
                    ) if isinstance(entry_fill_readback, dict) else None,
                }
            elif callable(disaster_stop_client_order_id_factory):
                try:
                    reservation = disaster_stop_client_order_id_factory(
                        entry_order_id=(order or {}).get("id"),
                        entry_client_order_id=preview.get("client_order_id")
                        if isinstance(preview, dict)
                        else client_tag,
                        symbol=sym,
                        side=position_side or side,
                        revision=0,
                        attempt=0,
                    )
                except Exception as exc:
                    reservation = {
                        "ok": False,
                        "send_allowed": False,
                        "client_order_id_unique": False,
                        "status": "CLIENT_ORDER_ID_RESERVATION_ERROR",
                        "error": str(exc),
                    }
            elif audit_bot == "FALCON":
                reservation = {
                    "ok": False,
                    "send_allowed": False,
                    "client_order_id_unique": (
                        (reservation or {}).get("client_order_id_unique") is True
                    ),
                    "status": "CLIENT_ORDER_ID_RESERVATION_FACTORY_REQUIRED",
                }
            else:
                reservation = {
                    "ok": False,
                    "send_allowed": False,
                    "client_order_id_unique": False,
                    "status": "CLIENT_ORDER_ID_RESERVATION_REQUIRED",
                }

            if not (
                isinstance(reservation, dict)
                and reservation.get("send_allowed") is True
                and reservation.get("client_order_id_unique") is True
                and reservation.get("client_order_id")
            ):
                disaster_stop_result = {
                    "ok": False,
                    "enabled": True,
                    "created": False,
                    "sent": False,
                    "send_attempted": False,
                    "send_outcome_unknown": False,
                    "status": (reservation or {}).get("status")
                    or "CLIENT_ORDER_ID_RESERVATION_BLOCKED",
                    "client_order_id": (reservation or {}).get("client_order_id"),
                    "client_order_id_unique": False,
                    "client_order_id_reservation_status": (reservation or {}).get("status"),
                    "collision_detected": bool(
                        (reservation or {}).get("collision_detected")
                    ),
                    "entry_fill_evidence": entry_fill_evidence,
                    "entry_fill_readback": _managed_sanitize_snapshot_value(
                        entry_fill_readback
                    ) if isinstance(entry_fill_readback, dict) else None,
                }
            else:
                # Persistable identity projection for the mutable stop call.
                # If the process dies inside create_order, the outer LIVE
                # result still carries the exact expected clientOrderID and
                # reservation; it never fabricates an exchange order ID.
                disaster_stop_result = {
                    "ok": False,
                    "enabled": True,
                    "created": None,
                    "sent": None,
                    "confirmed": None,
                    "send_attempted": False,
                    "send_outcome_unknown": True,
                    "status": "DISASTER_STOP_CALL_PENDING",
                    "client_order_id": reservation.get("client_order_id"),
                    "client_order_id_reserved": reservation.get(
                        "client_order_id_reserved"
                    ) is True,
                    "client_order_id_unique": reservation.get(
                        "client_order_id_unique"
                    ) is True,
                    "client_order_id_reservation_status": reservation.get("status"),
                    "client_order_id_reservation": reservation,
                    "reconciliation_required": True,
                    "entry_fill_evidence": entry_fill_evidence,
                    "entry_fill_readback": _managed_sanitize_snapshot_value(
                        entry_fill_readback
                    ) if isinstance(entry_fill_readback, dict) else None,
                }
                disaster_stop_result = create_disaster_stop_order(
                    symbol=sym,
                    side=side,
                    amount=entry_fill_evidence["filled"],
                    stop_loss_price=stop_loss_price,
                    client_tag=client_tag,
                    entry_price=entry_fill_evidence["average"],
                    client_order_id=reservation.get("client_order_id"),
                    client_order_id_unique=True,
                    client_order_id_reservation_status=reservation.get("status"),
                    client_order_id_reservation=reservation,
                    client_order_id_reservation_verifier=client_order_id_reservation_verifier,
                )
                if isinstance(disaster_stop_result, dict):
                    disaster_stop_result["entry_fill_evidence"] = entry_fill_evidence
                    disaster_stop_result["entry_fill_readback"] = (
                        _managed_sanitize_snapshot_value(entry_fill_readback)
                        if isinstance(entry_fill_readback, dict)
                        else None
                    )
            if DISASTER_STOP_REQUIRE_FOR_LIVE and not (
                isinstance(disaster_stop_result, dict)
                and disaster_stop_result.get("stop_operationally_armed") is True
            ):
                latency_ms = round((time.perf_counter() - started) * 1000, 2)
                result = {
                    "ok": False,
                    "status": "LIVE_SENT_BUT_DISASTER_STOP_FAILED",
                    "sent": True,
                    "requires_manual_attention": True,
                    "ts": agora_sp_str(),
                    "latency_ms": latency_ms,
                    "id": order.get("id"),
                    "order_id": order.get("id"),
                    "symbol": sym,
                    "bingx_symbol": bingx_api_symbol(sym),
                    "side": order_side,
                    "api_side": bingx_api_side(side),
                    "position_side": position_side,
                    "margin_usdt": margin,
                    "leverage": lev,
                    "notional_usdt": preview.get("notional_usdt"),
                    "amount": amount,
                    "price_ref": preview.get("price_ref") if isinstance(preview, dict) else None,
                    "client_tag": client_tag,
                    "client_order_id": preview.get("client_order_id") if isinstance(preview, dict) else None,
                    "returned_client_order_id": entry_create_result.get(
                        "returned_client_order_id"
                    ),
                    "returned_client_order_id_matches": entry_create_result.get(
                        "returned_client_order_id_matches"
                    ),
                    "attempt_outcome_persistence": entry_create_result.get(
                        "attempt_outcome_persistence"
                    ),
                    "attempt_outcome_persistence_ok": entry_create_result.get(
                        "attempt_outcome_persistence_ok"
                    ) is True,
                    "entry_acknowledged": entry_acknowledged,
                    "entry_ack_persistence_degraded": (
                        entry_ack_persistence_degraded
                    ),
                    "entry_capacity_persistence_degraded": (
                        entry_capacity_persistence_degraded
                    ),
                    "reconciliation_required": True,
                    "preview": preview,
                    "disaster_stop": disaster_stop_result,
                    "raw": order,
                    "error": "Entrada enviada, mas stop de desastre falhou. Verifique/feche manualmente ou crie stop imediatamente.",
                }
                log_execution_event({"event": "place_market_order", **{k: v for k, v in result.items() if k != "raw"}})
                log_execution_audit_event({"event": "BROKER_LIVE_SENT_BUT_DISASTER_STOP_FAILED", **{k: v for k, v in result.items() if k != "raw"}})
                return result

        latency_ms = round((time.perf_counter() - started) * 1000, 2)
        entry_state_persistence_degraded = bool(
            entry_ack_persistence_degraded
            or entry_capacity_persistence_degraded
        )
        result = {
            "ok": not entry_state_persistence_degraded,
            "status": (
                "LIVE_SENT_PROTECTED_CAPACITY_RECONCILIATION_REQUIRED"
                if entry_capacity_persistence_degraded
                and not entry_ack_persistence_degraded
                and isinstance(disaster_stop_result, dict)
                and disaster_stop_result.get("stop_operationally_armed") is True
                else "LIVE_SENT_CAPACITY_RECONCILIATION_REQUIRED"
                if entry_capacity_persistence_degraded
                and not entry_ack_persistence_degraded
                else
                "LIVE_SENT_PROTECTED_ENTRY_ACK_PERSISTENCE_ERROR"
                if entry_ack_persistence_degraded
                and isinstance(disaster_stop_result, dict)
                and disaster_stop_result.get("stop_operationally_armed") is True
                else "LIVE_SENT_ENTRY_ACK_PERSISTENCE_ERROR"
                if entry_ack_persistence_degraded
                else "SENT"
            ),
            "sent": True,
            "send_attempted": True,
            "send_outcome_unknown": False,
            "entry_acknowledged": entry_acknowledged,
            "entry_ack_persistence_degraded": entry_ack_persistence_degraded,
            "entry_capacity_persistence_degraded": (
                entry_capacity_persistence_degraded
            ),
            "ts": agora_sp_str(),
            "latency_ms": latency_ms,
            "id": order.get("id"),
            "order_id": order.get("id"),
            "symbol": sym,
            "bingx_symbol": bingx_api_symbol(sym),
            "side": order_side,
            "api_side": bingx_api_side(side),
            "position_side": position_side,
            "hedge_mode_enabled": BINGX_HEDGE_MODE_ENABLED,
            "position_mode": BINGX_POSITION_MODE,
            "margin_usdt": margin,
            "leverage": lev,
            "notional_usdt": preview.get("notional_usdt"),
            "planned_exposure_usdt": preview.get("planned_exposure_usdt"),
            "actual_exposure_usdt": preview.get("actual_exposure_usdt"),
            "amount": amount,
            "price_ref": price,
            "margin_mode": BINGX_MARGIN_MODE,
            "reduce_only": bool(reduce_only),
            "client_tag": client_tag,
            "client_order_id": preview.get("client_order_id"),
            "returned_client_order_id": entry_create_result.get(
                "returned_client_order_id"
            ),
            "returned_client_order_id_matches": entry_create_result.get(
                "returned_client_order_id_matches"
            ),
            "attempt_outcome_persistence": entry_create_result.get(
                "attempt_outcome_persistence"
            ),
            "attempt_outcome_persistence_ok": entry_create_result.get(
                "attempt_outcome_persistence_ok"
            ) is True,
            "reconciliation_required": bool(
                entry_ack_persistence_degraded
                or entry_capacity_persistence_degraded
                or entry_create_result.get("reconciliation_required")
            ),
            "preview": preview,
            "disaster_stop": disaster_stop_result,
            "preview_isolation": True,
            "live_send_enabled": True,
            "margin_set": margin_set,
            "leverage_set": leverage_set,
            "raw": order,
        }
        log_execution_event({"event": "place_market_order", **{k: v for k, v in result.items() if k != "raw"}})
        log_execution_audit_event({"event": "BROKER_LIVE_SENT", **{k: v for k, v in result.items() if k != "raw"}})
        return result
    except Exception as exc:
        entry_send_attempted = bool(entry_send_state.get("send_attempted"))
        entry_create_returned = bool(entry_send_state.get("create_returned"))
        if entry_create_returned:
            sent = True
            send_outcome_unknown = False
        elif entry_send_attempted:
            sent = None
            send_outcome_unknown = True
        else:
            sent = False
            send_outcome_unknown = False
        result = {
            "ok": False,
            "status": "ERROR",
            "sent": sent,
            "send_attempted": bool(entry_send_attempted),
            "send_outcome_unknown": send_outcome_unknown,
            "attempt_outcome_persistence": entry_send_state.get(
                "attempt_outcome_persistence"
            ),
            "attempt_outcome_persistence_ok": entry_send_state.get(
                "attempt_outcome_persistence_ok"
            ) is True,
            "reconciliation_required": bool(
                entry_send_state.get("reconciliation_required")
                or sent is True
                or send_outcome_unknown
            ),
            "order_id": entry_order_id,
            "symbol": sym,
            "bingx_symbol": bingx_api_symbol(sym),
            "side": order_side,
            "position_side": position_side,
            "margin_usdt": margin,
            "leverage": lev,
            "notional_usdt": planned_exposure,
            "amount": preview.get("amount") if isinstance(preview, dict) else None,
            "price_ref": preview.get("price_ref") if isinstance(preview, dict) else None,
            "preview": preview if isinstance(preview, dict) else None,
            "disaster_stop": disaster_stop_result,
            "preview_isolation": True,
            "live_send_enabled": True,
            "error": str(exc),
            "latency_ms": round((time.perf_counter() - started) * 1000, 2),
        }
        log_execution_event({"event": "place_market_order", **result})
        log_execution_audit_event({"event": "BROKER_LIVE_ERROR", **result})
        return result

def close_position_market(symbol, side, amount=None, notional_usdt=None):
    """Fechamento simples. side deve ser lado da posição: LONG fecha vendendo; SHORT fecha comprando."""
    close_side = "sell" if str(side).upper() in {"LONG", "BUY"} else "buy"
    close_position_side = bingx_position_side(side)
    sym = normalize_symbol(symbol)

    if amount is None:
        if notional_usdt is None:
            return {"ok": False, "status": "REJECTED", "sent": False, "error": "amount ou notional_usdt obrigatório"}
        amount, _price = amount_from_notional(sym, float(notional_usdt))

    if EXECUTION_MODE != "LIVE" or not ENABLE_REAL_TRADING or BROKER_DRY_RUN:
        result = {
            "ok": True,
            "status": "DRY_RUN",
            "sent": False,
            "symbol": sym,
            "bingx_symbol": bingx_api_symbol(sym),
            "side": close_side,
            "position_side": close_position_side,
            "amount": amount,
            "reduce_only": True,
            "reason": "EXECUTION_MODE não LIVE ou ENABLE_REAL_TRADING=false ou BROKER_DRY_RUN=true",
        }
        log_execution_event({"event": "close_position_market", **result})
        log_execution_audit_event({"event": "BROKER_CLOSE_DRY_RUN", **result})
        return result

    started = time.perf_counter()
    send_state = {
        "phase": "PRE_SEND_SETUP",
        "send_attempted": False,
        "create_returned": False,
        "send_outcome_unknown": False,
    }
    try:
        ex = exchange()
        params = {"reduceOnly": True}
        if close_position_side:
            params["positionSide"] = close_position_side
        return {
            "ok": False,
            "status": "DEPRECATED_UNRESERVED_CLOSE_BLOCKED",
            "sent": False,
            "send_attempted": False,
            "send_outcome_unknown": False,
            "symbol": sym,
            "side": close_side,
            "amount": amount,
            "client_order_id_reserved": False,
            "client_order_id_unique": False,
        }
        result = {
            "ok": True,
            "status": "SENT",
            "sent": True,
            "id": order.get("id"),
            "order_id": order.get("id"),
            "symbol": sym,
            "bingx_symbol": bingx_api_symbol(sym),
            "side": close_side,
            "position_side": close_position_side,
            "amount": amount,
            "reduce_only": True,
            "latency_ms": round((time.perf_counter() - started) * 1000, 2),
            "raw": order,
        }
        log_execution_event({"event": "close_position_market", **{k: v for k, v in result.items() if k != "raw"}})
        log_execution_audit_event({"event": "BROKER_CLOSE_SENT", **{k: v for k, v in result.items() if k != "raw"}})
        return result
    except Exception as exc:
        result = {
            "ok": False,
            "status": "ERROR",
            "sent": False,
            "symbol": sym,
            "side": close_side,
            "position_side": close_position_side,
            "amount": amount,
            "reduce_only": True,
            "latency_ms": round((time.perf_counter() - started) * 1000, 2),
            "error": str(exc),
        }
        log_execution_event({"event": "close_position_market", **result})
        log_execution_audit_event({"event": "BROKER_CLOSE_ERROR", **result})
        return result



# ==============================================================================
# PATCH 2026-07-11 — FALCON LIVE PARTIAL / REAL RECON HELPERS V1
# ==============================================================================
# Objetivo:
# - Permitir sizing parcial-capaz: entrada >= 2x minQty para TP50 real.
# - Expor auditoria de TP50 real possível/impossível.
# - Fornecer busca defensiva de ordens/trades reais para reconciliação PnL/R.
# - Corrigir fechamento parcial em Hedge Mode removendo reduceOnly se necessário.
# Não altera env, não rearma LIVE e não envia ordem fora das travas já existentes.

FALCON_PARTIAL_CAPABLE_SIZING_VERSION = "2026-07-11-FALCON-PARTIAL-CAPABLE-SIZING-V1"
BINGX_REAL_RECONCILIATION_HELPERS_VERSION = "2026-07-11-BINGX-REAL-RECONCILIATION-HELPERS-V1"
BROKER_CLOSE_MARKET_HEDGE_SAFE_VERSION = "2026-07-11-BROKER-CLOSE-MARKET-HEDGE-SAFE-V1"


def _cq_patch_safe_float(value, default=None):
    try:
        if value is None:
            return default
        if isinstance(value, str):
            value = value.replace(",", ".").replace("%", "").strip()
            if not value:
                return default
        number = float(value)
        return number if math.isfinite(number) else default
    except Exception:
        return default


def broker_market_limits(symbol):
    """Retorna limites/precisão do mercado em formato estável para auditoria."""
    try:
        info = market_info(symbol)
        limits = info.get("limits") or {}
        amount_limits = limits.get("amount") or {}
        cost_limits = limits.get("cost") or {}
        precision = info.get("precision") or {}
        min_amount = _cq_patch_safe_float(info.get("min_amount") or amount_limits.get("min"), None)
        min_cost = _cq_patch_safe_float(info.get("min_cost") or cost_limits.get("min"), None)
        return {
            "ok": True,
            "version": FALCON_PARTIAL_CAPABLE_SIZING_VERSION,
            "symbol": normalize_symbol(symbol),
            "bingx_symbol": bingx_api_symbol(symbol),
            "min_amount": min_amount,
            "min_cost": min_cost,
            "amount_precision": info.get("amount_precision") or precision.get("amount"),
            "price_precision": info.get("price_precision") or precision.get("price"),
            "limits": limits,
            "precision": precision,
        }
    except Exception as exc:
        return {"ok": False, "version": FALCON_PARTIAL_CAPABLE_SIZING_VERSION, "symbol": normalize_symbol(symbol), "error": str(exc)}


def partial_capability_from_notional(symbol, notional_usdt, max_notional_usdt=None, min_parts=2):
    """
    Audita se uma ordem permite TP50 real.
    Regra: amount_total >= 2 * min_amount, de modo que TP50 e runner fiquem >= minQty.
    """
    sym = normalize_symbol(symbol)
    max_notional = _cq_patch_safe_float(max_notional_usdt, None)
    planned_notional = _cq_patch_safe_float(notional_usdt, 0.0) or 0.0
    try:
        details = amount_details(sym, planned_notional)
        limits = broker_market_limits(sym)
        min_amount = _cq_patch_safe_float((limits or {}).get("min_amount"), None)
        price_ref = _cq_patch_safe_float(details.get("price_ref"), None)
        amount = _cq_patch_safe_float(details.get("amount") or details.get("amount_final"), 0.0) or 0.0
        required_amount = (float(min_amount) * float(min_parts)) if min_amount else None
        required_notional = (required_amount * price_ref) if required_amount and price_ref else None
        partial_amount = (amount / 2.0) if amount else 0.0
        partial_capable = bool(min_amount and amount >= required_amount and partial_amount >= min_amount and (amount - partial_amount) >= min_amount)
        required_fits_max = True if max_notional is None or required_notional is None else required_notional <= max_notional + 1e-12
        return {
            "ok": True,
            "version": FALCON_PARTIAL_CAPABLE_SIZING_VERSION,
            "symbol": sym,
            "planned_notional_usdt": planned_notional,
            "max_notional_usdt": max_notional,
            "price_ref": price_ref,
            "amount": amount,
            "min_amount": min_amount,
            "min_parts": min_parts,
            "required_amount_for_real_tp50": required_amount,
            "required_notional_for_real_tp50": required_notional,
            "tp50_amount_if_half": partial_amount,
            "runner_amount_if_half": amount - partial_amount,
            "partial_capable": partial_capable,
            "required_fits_max_notional": required_fits_max,
            "status": "PARTIAL_CAPABLE" if partial_capable else ("NEEDS_NOTIONAL_UPSIZE" if required_fits_max else "BLOCKED_BY_MAX_NOTIONAL"),
            "amount_details": details,
            "market_limits": limits,
        }
    except Exception as exc:
        return {
            "ok": False,
            "version": FALCON_PARTIAL_CAPABLE_SIZING_VERSION,
            "symbol": sym,
            "planned_notional_usdt": planned_notional,
            "max_notional_usdt": max_notional,
            "partial_capable": False,
            "status": "PARTIAL_CAPABILITY_ERROR",
            "error": str(exc),
        }


def ensure_partial_capable_notional(symbol, planned_notional_usdt, max_notional_usdt=None, min_parts=2, safety_buffer_pct=0.25):
    """
    Se o notional planejado não permite TP50 real, sugere/retorna o menor notional
    que permita amount >= 2x minQty, desde que caiba no teto configurado.
    """
    audit = partial_capability_from_notional(symbol, planned_notional_usdt, max_notional_usdt=max_notional_usdt, min_parts=min_parts)
    if not audit.get("ok"):
        audit["allowed"] = False
        audit["notional_usdt"] = planned_notional_usdt
        return audit
    if audit.get("partial_capable"):
        audit["allowed"] = True
        audit["adjusted"] = False
        audit["notional_usdt"] = planned_notional_usdt
        return audit

    required = _cq_patch_safe_float(audit.get("required_notional_for_real_tp50"), None)
    max_notional = _cq_patch_safe_float(max_notional_usdt, None)
    if required is None or required <= 0:
        audit.update({"allowed": False, "adjusted": False, "notional_usdt": planned_notional_usdt, "reason": "required_notional_unavailable"})
        return audit
    adjusted = required * (1.0 + float(safety_buffer_pct or 0.0) / 100.0)
    if max_notional is not None and adjusted > max_notional + 1e-12:
        audit.update({
            "allowed": False,
            "adjusted": False,
            "notional_usdt": planned_notional_usdt,
            "suggested_notional_usdt": adjusted,
            "reason": f"notional necessário para TP50 real ({adjusted:.8f}) excede máximo ({max_notional:.8f})",
        })
        return audit
    # reaudita com o notional ajustado
    adjusted_audit = partial_capability_from_notional(symbol, adjusted, max_notional_usdt=max_notional_usdt, min_parts=min_parts)
    adjusted_audit.update({
        "allowed": bool(adjusted_audit.get("partial_capable")),
        "adjusted": True,
        "original_notional_usdt": planned_notional_usdt,
        "notional_usdt": adjusted,
        "adjustment_reason": "planned_notional_below_2x_min_qty_for_real_tp50",
    })
    return adjusted_audit


def tp50_partial_amount(symbol, total_amount):
    """Calcula quantidade real de TP50 respeitando minQty."""
    limits = broker_market_limits(symbol)
    min_amount = _cq_patch_safe_float((limits or {}).get("min_amount"), None)
    amount = _cq_patch_safe_float(total_amount, 0.0) or 0.0
    half = amount / 2.0
    ok = bool(min_amount and amount >= 2 * min_amount and half >= min_amount and (amount - half) >= min_amount)
    # Para BTC atual, se total=0.0002 e min=0.0001, retorna 0.0001.
    partial = min_amount if ok and half <= min_amount * 1.0000001 else half
    return {
        "ok": ok,
        "version": FALCON_PARTIAL_CAPABLE_SIZING_VERSION,
        "symbol": normalize_symbol(symbol),
        "total_amount": amount,
        "min_amount": min_amount,
        "tp50_amount": partial if ok else None,
        "runner_amount": (amount - partial) if ok else None,
        "status": "TP50_REAL_AMOUNT_OK" if ok else "TP50_REAL_AMOUNT_TOO_SMALL",
    }


# Mantém uma referência do fechamento antigo para fallback interno.
try:
    _ORIGINAL_CLOSE_POSITION_MARKET_BEFORE_20260711_PATCH = close_position_market
except Exception:
    _ORIGINAL_CLOSE_POSITION_MARKET_BEFORE_20260711_PATCH = None


def close_position_market(
    symbol,
    side,
    amount=None,
    notional_usdt=None,
    client_tag=None,
    reason="MANUAL_OR_TP50",
    allow_hedge_without_reduce_only=True,
    client_order_id_reservation=None,
    client_order_id_reservation_verifier=None,
):
    """
    Fechamento market seguro para parcial/TP50.
    Em Hedge Mode, remove reduceOnly por padrão porque a BingX pode rejeitar reduceOnly em algumas ordens;
    positionSide + lado oposto + quantidade exata fazem o fechamento da perna correta.
    """
    close_side = "sell" if str(side).upper() in {"LONG", "BUY"} else "buy"
    close_position_side = bingx_position_side(side)
    sym = normalize_symbol(symbol)

    if amount is None:
        if notional_usdt is None:
            return {"ok": False, "status": "REJECTED", "sent": False, "error": "amount ou notional_usdt obrigatório", "version": BROKER_CLOSE_MARKET_HEDGE_SAFE_VERSION}
        amount, _price = amount_from_notional(sym, float(notional_usdt))

    amount = float(amount)
    if amount <= 0:
        return {"ok": False, "status": "REJECTED", "sent": False, "error": "amount inválido", "amount": amount, "version": BROKER_CLOSE_MARKET_HEDGE_SAFE_VERSION}

    hedge_mode = _disaster_stop_hedge_mode_detected()
    reduce_only_sent = not (hedge_mode and allow_hedge_without_reduce_only)

    if EXECUTION_MODE != "LIVE" or not ENABLE_REAL_TRADING or BROKER_DRY_RUN:
        result = {
            "ok": True,
            "status": "DRY_RUN",
            "sent": False,
            "symbol": sym,
            "bingx_symbol": bingx_api_symbol(sym),
            "side": close_side,
            "position_side": close_position_side,
            "amount": amount,
            "reduce_only_requested": True,
            "reduce_only_sent": bool(reduce_only_sent),
            "reduce_only_removed_for_hedge_mode": bool(hedge_mode and not reduce_only_sent),
            "reason": "EXECUTION_MODE não LIVE ou ENABLE_REAL_TRADING=false ou BROKER_DRY_RUN=true",
            "close_reason": reason,
            "version": BROKER_CLOSE_MARKET_HEDGE_SAFE_VERSION,
        }
        log_execution_event({"event": "close_position_market", **result})
        log_execution_audit_event({"event": "BROKER_CLOSE_DRY_RUN", **result})
        return result

    ex = exchange()
    started = time.perf_counter()
    send_state = {
        "phase": "PRE_SEND_SETUP",
        "send_attempted": False,
        "create_returned": False,
        "send_outcome_unknown": False,
    }
    try:
        params = {}
        if reduce_only_sent:
            params["reduceOnly"] = True
        if close_position_side:
            params["positionSide"] = close_position_side
        params["clientOrderId"] = client_tag
        create_result = _create_order_with_reserved_attempt(
            ex,
            sym,
            "market",
            close_side,
            amount,
            None,
            params,
            client_order_id_reservation=client_order_id_reservation,
            expected_reservation_roles={
                ROLE_TP50_CLOSE,
                ROLE_EMERGENCY_TERMINAL_STOP_CLOSE,
                ROLE_MANAGED_CLOSE,
            },
            client_order_id_reservation_verifier=client_order_id_reservation_verifier,
            send_state=send_state,
        )
        if not create_result.get("ok"):
            create_sent = create_result.get("sent")
            create_outcome_unknown = bool(
                create_result.get("send_outcome_unknown")
            )
            return {
                "ok": False,
                "status": create_result.get("status")
                or "CLIENT_ORDER_ID_RESERVATION_REQUIRED",
                "sent": create_sent,
                "send_attempted": bool(create_result.get("send_attempted")),
                "send_outcome_unknown": create_outcome_unknown,
                "attempt_outcome_persistence": create_result.get(
                    "attempt_outcome_persistence"
                ),
                "attempt_outcome_persistence_ok": create_result.get(
                    "attempt_outcome_persistence_ok"
                ) is True,
                "reconciliation_required": bool(
                    create_result.get("reconciliation_required")
                    or create_sent is True
                    or create_outcome_unknown
                ),
                "symbol": sym,
                "side": close_side,
                "amount": amount,
                "client_order_id": create_result.get("client_order_id"),
                "reservation_verification": create_result.get(
                    "reservation_verification"
                ),
                "version": BROKER_CLOSE_MARKET_HEDGE_SAFE_VERSION,
            }
        order = create_result.get("order") or {}
        result = {
            "ok": True,
            "status": "SENT",
            "sent": True,
            "id": order.get("id"),
            "order_id": order.get("id"),
            "symbol": sym,
            "bingx_symbol": bingx_api_symbol(sym),
            "side": close_side,
            "position_side": close_position_side,
            "amount": amount,
            "reduce_only_requested": True,
            "reduce_only_sent": bool(reduce_only_sent),
            "reduce_only_removed_for_hedge_mode": bool(hedge_mode and not reduce_only_sent),
            "close_reason": reason,
            "client_tag": client_tag,
            "client_order_id": create_result.get("client_order_id"),
            "client_order_id_reserved": create_result.get(
                "client_order_id_reserved"
            ),
            "client_order_id_unique": create_result.get(
                "client_order_id_unique"
            ),
            "returned_client_order_id": create_result.get(
                "returned_client_order_id"
            ),
            "returned_client_order_id_matches": create_result.get(
                "returned_client_order_id_matches"
            ),
            "attempt_outcome_persistence": create_result.get(
                "attempt_outcome_persistence"
            ),
            "attempt_outcome_persistence_ok": create_result.get(
                "attempt_outcome_persistence_ok"
            ) is True,
            "reconciliation_required": bool(
                create_result.get("reconciliation_required")
            ),
            "latency_ms": round((time.perf_counter() - started) * 1000, 2),
            "version": BROKER_CLOSE_MARKET_HEDGE_SAFE_VERSION,
            "raw": order,
        }
        log_execution_event({"event": "close_position_market", **{k: v for k, v in result.items() if k != "raw"}})
        log_execution_audit_event({"event": "BROKER_CLOSE_SENT", **{k: v for k, v in result.items() if k != "raw"}})
        return result
    except Exception as exc:
        send_attempted = bool(send_state.get("send_attempted"))
        create_returned = bool(send_state.get("create_returned"))
        result = {
            "ok": False,
            "status": "ERROR",
            "sent": True if create_returned else (None if send_attempted else False),
            "send_attempted": send_attempted,
            "send_outcome_unknown": bool(send_attempted and not create_returned),
            "attempt_outcome_persistence": send_state.get(
                "attempt_outcome_persistence"
            ),
            "attempt_outcome_persistence_ok": send_state.get(
                "attempt_outcome_persistence_ok"
            ) is True,
            "reconciliation_required": bool(
                send_state.get("reconciliation_required")
                or create_returned
                or (send_attempted and not create_returned)
            ),
            "reconcile_by_client_order_id": send_state.get("client_order_id"),
            "symbol": sym,
            "side": close_side,
            "position_side": close_position_side,
            "amount": amount,
            "reduce_only_requested": True,
            "reduce_only_sent": bool(reduce_only_sent),
            "reduce_only_removed_for_hedge_mode": bool(hedge_mode and not reduce_only_sent),
            "close_reason": reason,
            "latency_ms": round((time.perf_counter() - started) * 1000, 2),
            "error": str(exc),
            "version": BROKER_CLOSE_MARKET_HEDGE_SAFE_VERSION,
        }
        log_execution_event({"event": "close_position_market", **result})
        log_execution_audit_event({"event": "BROKER_CLOSE_ERROR", **result})
        return result


def fetch_recent_orders(symbol=None, since=None, limit=100):
    """Busca defensiva de ordens recentes via CCXT para reconciliação. Não envia ordens."""
    sym = normalize_symbol(symbol) if symbol else None
    ex = exchange()
    rows = []
    errors = []
    successful_methods = []
    for method_name in ["fetch_orders", "fetch_closed_orders", "fetch_open_orders"]:
        method = getattr(ex, method_name, None)
        if not callable(method):
            errors.append({"method": method_name, "error": "reader_unavailable"})
            continue
        try:
            try:
                data = method(sym, since, limit) if sym else method(None, since, limit)
            except TypeError:
                data = method(sym) if sym else method()
            if not isinstance(data, list):
                raise TypeError("order reader returned a non-list payload")
            successful_methods.append(method_name)
            for item in data:
                if isinstance(item, dict):
                    item = dict(item)
                    item.setdefault("_source_method", method_name)
                    rows.append(item)
        except Exception as exc:
            errors.append({"method": method_name, "error": str(exc)})
    complete = bool(successful_methods) and not errors
    return {
        "ok": complete,
        "complete": complete,
        "version": BINGX_REAL_RECONCILIATION_HELPERS_VERSION,
        "symbol": sym,
        "count": len(rows),
        "orders": rows[-int(limit or 100):],
        "successful_methods": successful_methods,
        "errors": errors,
    }


def fetch_recent_my_trades(symbol=None, since=None, limit=100):
    """Busca defensiva de trades/fills recentes via CCXT para reconciliação. Não envia ordens."""
    sym = normalize_symbol(symbol) if symbol else None
    ex = exchange()
    try:
        try:
            data = ex.fetch_my_trades(sym, since, limit) if sym else ex.fetch_my_trades(None, since, limit)
        except TypeError:
            data = ex.fetch_my_trades(sym) if sym else ex.fetch_my_trades()
        if not isinstance(data, list):
            raise TypeError("trade reader returned a non-list payload")
        return {
            "ok": True,
            "complete": True,
            "version": BINGX_REAL_RECONCILIATION_HELPERS_VERSION,
            "symbol": sym,
            "count": len(data),
            "trades": data,
        }
    except Exception as exc:
        return {
            "ok": False,
            "complete": False,
            "version": BINGX_REAL_RECONCILIATION_HELPERS_VERSION,
            "symbol": sym,
            "error": str(exc),
            "trades": [],
        }


def reconcile_order_from_bingx(symbol=None, order_id=None, client_order_id=None, since=None, limit=150):
    """Tenta localizar ordem/trades/fills relacionados para alimentar Real PnL/R."""
    orders_payload = fetch_recent_orders(symbol=symbol, since=since, limit=limit)
    trades_payload = fetch_recent_my_trades(symbol=symbol, since=since, limit=limit)
    oid = str(order_id or "").strip().lower()
    cid = str(client_order_id or "").strip().lower()

    def match_item(item):
        if not isinstance(item, dict):
            return False
        values = [item.get("id"), item.get("order"), item.get("orderId"), item.get("clientOrderId"), item.get("client_order_id")]
        info = item.get("info") if isinstance(item.get("info"), dict) else {}
        values += [info.get("orderId"), info.get("orderID"), info.get("clientOrderId"), info.get("clientOrderID")]
        vals = [str(x or "").strip().lower() for x in values]
        return bool((oid and oid in vals) or (cid and cid in vals))

    matched_orders = [o for o in (orders_payload.get("orders") or []) if match_item(o)]
    matched_trades = [t for t in (trades_payload.get("trades") or []) if match_item(t)]
    complete = bool(
        orders_payload.get("complete", orders_payload.get("ok")) is True
        and trades_payload.get("complete", trades_payload.get("ok")) is True
    )
    return {
        "ok": complete,
        "complete": complete,
        "version": BINGX_REAL_RECONCILIATION_HELPERS_VERSION,
        "symbol": normalize_symbol(symbol) if symbol else None,
        "order_id": order_id,
        "client_order_id": client_order_id,
        "matched_orders_count": len(matched_orders),
        "matched_trades_count": len(matched_trades),
        "matched_orders": matched_orders,
        "matched_trades": matched_trades,
        "orders_errors": orders_payload.get("errors"),
        "successful_order_methods": orders_payload.get("successful_methods"),
        "trades_error": trades_payload.get("error") if not trades_payload.get("ok") else None,
    }

# ==============================================================================
# PATCH 2026-07-11 — DISASTER STOP CLOSE-POSITION PREVIEW V1
# ==============================================================================
DISASTER_STOP_CLOSE_POSITION_PREVIEW_VERSION = "2026-07-11-DISASTER-STOP-CLOSE-POSITION-PREVIEW-V1"


def build_disaster_stop_close_position_preview(symbol, side, stop_loss_price, client_tag=None, entry_price=None):
    """
    Preview observacional de payload para testar hipótese de stop 'posição inteira'.
    Não envia ordem. A execução real desse modo só deve ser habilitada depois de teste controlado.
    """
    sym = normalize_symbol(symbol)
    normalized = normalize_side(side)
    position_side = bingx_position_side(side)
    stop_preparation = _prepare_buffered_disaster_stop(
        side, entry_price, stop_loss_price
    )
    validation = stop_preparation.get("validation") or {
        "ok": False,
        "reason": stop_preparation.get("reason"),
    }
    stop_price = stop_preparation.get("stop_price")
    close_side = "sell" if normalized == "buy" else "buy"
    client_order_id = validate_broker_client_order_id(
        client_tag or f"CQ-CPDS-{int(time.time())}", required=True
    )
    payload = {
        "symbol": bingx_api_symbol(sym),
        "side": close_side.upper(),
        "type": "STOP_MARKET",
        "stopPrice": float(stop_price) if _cq_patch_safe_float(stop_price) else None,
        "workingType": DISASTER_STOP_WORKING_TYPE,
        "closePosition": True,
        "clientOrderId": client_order_id,
    }
    if position_side:
        payload["positionSide"] = position_side
    return {
        "ok": bool(stop_preparation.get("ok")),
        "version": DISASTER_STOP_CLOSE_POSITION_PREVIEW_VERSION,
        "mode": "PREVIEW_ONLY_NO_ORDER_SENT",
        "symbol": sym,
        "side": close_side,
        "position_side": position_side,
        "stop_price": stop_price,
        "client_order_id": client_order_id,
        "validation": validation,
        "stop_preparation_status": stop_preparation.get("status"),
        "payload_preview": payload,
        "notes": [
            "Este preview não confirma que a BingX aceitará closePosition via CCXT/API.",
            "Só habilitar envio real depois de teste controlado em tamanho mínimo e com Falcon desarmado.",
        ],
    }

# ==============================================================================
# REAL CLOSE RECONCILIATION V1 — READ-ONLY BINGX ORDER/FILL/PNL
# ==============================================================================
# Segurança:
# - Estas funções apenas consultam a BingX.
# - Nenhuma função chama create_order, cancel_order ou close_position_market.
# - O resultado só é considerado completo quando existe fill de fechamento
#   suficiente para a quantidade original e a posição não está mais aberta.
REAL_CLOSE_RECONCILIATION_V1_VERSION = "2026-07-22-REAL-CLOSE-RECONCILIATION-V1.1-REVIEW3-FEE-TIME-CONFLICT"


def _rcr_v1_epoch(value, default=None):
    if value is None or value == "":
        return default
    try:
        number = float(value)
        if number > 10_000_000_000:
            return number / 1000.0
        if number > 1_000_000_000:
            return number
    except Exception:
        pass
    text = str(value).strip()
    for fmt in ("%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d %H:%M:%S"):
        try:
            dt = datetime.strptime(text, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=TIMEZONE_BR if fmt.startswith("%d/%m") else timezone.utc)
            return dt.timestamp()
        except Exception:
            continue
    return default


def _rcr_v1_list_from_response(payload):
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if not isinstance(payload, dict):
        return []
    for key in ("data", "orders", "order", "fillOrders", "fill_orders", "fills", "trades", "items", "list", "records", "income"):
        value = payload.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
        if isinstance(value, dict):
            nested = _rcr_v1_list_from_response(value)
            if nested:
                return nested
            if key == "order":
                return [value]
    return []


def _rcr_v1_info(item):
    return item.get("info") if isinstance(item, dict) and isinstance(item.get("info"), dict) else {}


def _rcr_v1_first(item, *keys, default=None):
    if not isinstance(item, dict):
        return default
    info = _rcr_v1_info(item)
    for key in keys:
        value = item.get(key)
        if value is None or value == "":
            value = info.get(key)
        if value is not None and value != "":
            return value
    return default


def _rcr_v1_order_id(item):
    value = _rcr_v1_first(item, "order_id", "orderId", "orderID", "id", "order")
    return str(value or "").strip()


def _rcr_v1_client_id(item):
    value = _rcr_v1_first(item, "client_order_id", "clientOrderId", "clientOrderID", "clientOid")
    return str(value or "").strip()


def _rcr_v1_item_timestamp(item):
    return _rcr_v1_epoch(_rcr_v1_first(item, "timestamp", "time", "transactTime", "updateTime", "createdTime", "created_at"), None)


def _rcr_v1_side(item):
    side = str(_rcr_v1_first(item, "side", default="") or "").lower().strip()
    if side in {"buy", "long"}:
        return "buy"
    if side in {"sell", "short"}:
        return "sell"
    return side


def _rcr_v1_position_side(item):
    side = str(_rcr_v1_first(item, "positionSide", "position_side", default="") or "").upper().strip()
    return side


def _rcr_v1_position_amount(item):
    """Return a verified position size, rejecting conflicting zero/nonzero fields."""
    if not isinstance(item, dict):
        return None
    info = _rcr_v1_info(item)
    keys = (
        "contracts", "positionAmt", "positionAmount", "positionQty",
        "positionQuantity", "positionSize", "amount", "size",
    )
    parsed_values = []
    for source in (item, info):
        for key in keys:
            value = source.get(key)
            if value in (None, ""):
                continue
            parsed = safe_float(value, None)
            if parsed is None or not math.isfinite(parsed):
                return None
            parsed_values.append(abs(parsed))
    if not parsed_values:
        return None
    if any(value == 0 for value in parsed_values) and any(value > 0 for value in parsed_values):
        return None
    return parsed_values[0]


def _rcr_v1_price(item):
    return safe_float(_rcr_v1_first(item, "price", "average", "avgPrice", "filledPrice", "tradePrice", "executionPrice"), None)


def _rcr_v1_amount(item):
    if not isinstance(item, dict):
        return 0.0
    info = _rcr_v1_info(item)
    raw_volume = info.get("volume")
    if raw_volume not in (None, ""):
        return abs(safe_float(raw_volume, 0.0) or 0.0)

    # info.amount may be quote notional on raw BingX payloads.  It must never
    # be interpreted as contracts.  Standardized CCXT amount remains the last
    # fallback only when no factual quantity/volume field exists.
    for source, keys in (
        (item, ("qty", "quantity", "filled", "executedQty", "volume", "size")),
        (info, ("qty", "quantity", "filled", "executedQty", "size")),
        (item, ("amount",)),
    ):
        for key in keys:
            value = source.get(key)
            if value not in (None, ""):
                return abs(safe_float(value, 0.0) or 0.0)
    return 0.0


def _rcr_v1_reference_ids(item):
    if not isinstance(item, dict):
        return set()
    info = _rcr_v1_info(item)
    keys = (
        "order_id",
        "orderId",
        "orderID",
        "order",
        "tradeId",
        "trade_id",
        "id",
        "client_order_id",
        "clientOrderId",
        "clientOrderID",
    )
    values = set()
    for source in (item, info):
        for key in keys:
            value = source.get(key)
            text = str(value or "").strip()
            if text:
                values.add(text)
    return values


def _rcr_v11_income_symbol_matches(item, symbol):
    """Income financeiro exige simbolo factual; simbolo ausente nunca associa fee."""
    raw_symbol = str(
        _rcr_v1_first(item, "symbol", default="") or ""
    ).strip()
    return bool(raw_symbol) and _rcr_v1_symbol_matches(item, symbol)


def _rcr_v11_time_window(timestamps, padding_seconds=300.0):
    values = [float(value) for value in (timestamps or []) if value is not None]
    if not values:
        return None
    return (
        min(values) - float(padding_seconds),
        max(values) + float(padding_seconds),
    )


def _rcr_v11_in_time_window(timestamp, window):
    return bool(
        timestamp is not None
        and window
        and window[0] <= float(timestamp) <= window[1]
    )


def _rcr_v11_fee_income_role(
    item,
    symbol,
    opening_reference_ids,
    closing_reference_ids,
    opening_window,
    closing_window,
):
    """Classifica fee factual sem depender de orderId inexistente no income BingX."""
    type_text = str(
        _rcr_v1_first(item, "incomeType", "type", "category", default="") or ""
    ).upper().strip()
    raw_info = item.get("info") if isinstance(item, dict) else None
    info_text = raw_info if isinstance(raw_info, str) else ""
    info_key = "".join(character for character in info_text.upper() if character.isalnum())
    is_fee = bool(
        "FEE" in type_text
        or "COMMISSION" in type_text
        or "OPENINGFEE" in info_key
        or "CLOSINGFEE" in info_key
    )
    result = {
        "is_fee": is_fee,
        "role": None,
        "ambiguous": False,
        "reason": None,
        "semantic_roles": [],
        "reference_roles": [],
        "time_roles": [],
    }
    if not is_fee:
        return result

    # Texto isolado nao comprova associacao: simbolo e horario factuais sao
    # obrigatorios antes de considerar a semantica do campo info.
    item_ts = _rcr_v1_item_timestamp(item)
    if not _rcr_v11_income_symbol_matches(item, symbol) or item_ts is None:
        return result

    semantic_roles = set()
    if "OPENINGFEE" in info_key:
        semantic_roles.add("OPENING")
    if "CLOSINGFEE" in info_key:
        semantic_roles.add("CLOSING")

    references = _rcr_v1_reference_ids(item)
    reference_roles = set()
    if references & set(opening_reference_ids or set()):
        reference_roles.add("OPENING")
    if references & set(closing_reference_ids or set()):
        reference_roles.add("CLOSING")

    time_roles = set()
    if _rcr_v11_in_time_window(item_ts, opening_window):
        time_roles.add("OPENING")
    if _rcr_v11_in_time_window(item_ts, closing_window):
        time_roles.add("CLOSING")

    result.update(
        {
            "semantic_roles": sorted(semantic_roles),
            "reference_roles": sorted(reference_roles),
            "time_roles": sorted(time_roles),
        }
    )

    if len(semantic_roles) > 1 or len(reference_roles) > 1:
        result.update(ambiguous=True, reason="MULTIPLE_FEE_ASSOCIATIONS")
        return result
    if semantic_roles and reference_roles and semantic_roles != reference_roles:
        result.update(ambiguous=True, reason="CONFLICTING_FEE_ASSOCIATION_EVIDENCE")
        return result

    evidence_roles = semantic_roles or reference_roles
    candidates = evidence_roles & time_roles if evidence_roles else time_roles
    if evidence_roles and time_roles and not candidates:
        result.update(
            ambiguous=True,
            reason="CONFLICTING_FEE_ASSOCIATION_EVIDENCE",
        )
    elif len(candidates) > 1:
        result.update(ambiguous=True, reason="MULTIPLE_FEE_ASSOCIATIONS")
    elif len(candidates) == 1:
        result["role"] = next(iter(candidates))
    return result


def _rcr_v1_fee(item):
    if not isinstance(item, dict):
        return 0.0
    fee = item.get("fee")
    if isinstance(fee, dict):
        return abs(safe_float(fee.get("cost"), 0.0) or 0.0)
    value = _rcr_v1_first(item, "fee", "commission", "tradeFee", "feeAmount")
    return abs(safe_float(value, 0.0) or 0.0)


def _rcr_v1_realized(item):
    return safe_float(_rcr_v1_first(item, "realizedPnl", "realizedPNL", "realizedProfit", "profit", "closedPnl", "pnl"), None)


def _rcr_v1_symbol_matches(item, symbol):
    expected = bingx_api_symbol(symbol).replace("-", "").upper()
    raw = str(_rcr_v1_first(item, "symbol", default="") or "").replace("/", "").replace(":USDT", "").replace("-", "").upper()
    return not raw or raw == expected


def _rcr_v1_call_raw(method_names, params):
    ex = exchange()
    attempts = []
    rows = []
    for method_name in method_names:
        method = getattr(ex, method_name, None)
        if not callable(method):
            continue
        try:
            response = method(dict(params or {}))
            attempts.append({"method": method_name, "ok": True, "count": len(_rcr_v1_list_from_response(response))})
            rows.extend(_rcr_v1_list_from_response(response))
        except Exception as exc:
            attempts.append({"method": method_name, "ok": False, "error": str(exc)[:500]})
    return rows, attempts


def fetch_order_by_id(symbol, order_id=None, client_order_id=None):
    """Consulta read-only de uma ordem específica por orderId/clientOrderId."""
    sym = normalize_symbol(symbol)
    api_symbol = bingx_api_symbol(sym)
    ex = exchange()
    attempts = []
    matches = []
    oid = str(order_id or "").strip()
    cid = str(client_order_id or "").strip()

    if oid and callable(getattr(ex, "fetch_order", None)):
        try:
            item = ex.fetch_order(oid, sym)
            attempts.append({"method": "fetch_order", "ok": True})
            if isinstance(item, dict):
                matches.append(item)
        except Exception as exc:
            attempts.append({"method": "fetch_order", "ok": False, "error": str(exc)[:500]})

    params = {"symbol": api_symbol}
    if oid:
        params["orderId"] = oid
    if cid:
        params["clientOrderId"] = cid
    raw_rows, raw_attempts = _rcr_v1_call_raw(
        [
            "swapV2PrivateGetTradeOrder",
            "swap_v2_private_get_trade_order",
            "swapV2PrivateGetTradeOpenOrder",
            "swap_v2_private_get_trade_open_order",
        ],
        params,
    )
    attempts.extend(raw_attempts)
    matches.extend(raw_rows)

    # Fallback para listagem, sem executar nada.
    recent = fetch_recent_orders(symbol=sym, since=None, limit=200)
    attempts.extend(recent.get("errors") or [])
    matches.extend(recent.get("orders") or [])

    def is_match(item):
        item_oid = _rcr_v1_order_id(item)
        item_cid = _rcr_v1_client_id(item)
        # An exact match on one identifier must not override a contradiction
        # in another identifier returned by the exchange. Either identifier
        # may be omitted by a response, but any supplied identity must agree.
        if oid and item_oid and item_oid != oid:
            return False
        if cid and item_cid and item_cid != cid:
            return False
        return bool((oid and item_oid == oid) or (cid and item_cid == cid))

    matched = [item for item in matches if isinstance(item, dict) and is_match(item)]
    selected = matched[-1] if matched else None
    return {
        "ok": bool(selected),
        "version": REAL_CLOSE_RECONCILIATION_V1_VERSION,
        "symbol": sym,
        "order_id": oid or None,
        "client_order_id": cid or None,
        "order": selected,
        "matched_count": len(matched),
        "attempts": attempts,
        "read_only": True,
        "sent": False,
    }


def fetch_order_trades(symbol, order_id=None, client_order_id=None, since=None, limit=500):
    """Consulta todos os fills da janela por cursor; CCXT é apenas diagnóstico."""
    sym = normalize_symbol(symbol)
    since_ms = int(float(since) * 1000) if since and float(since) < 10_000_000_000 else (int(float(since)) if since else None)
    payload = fetch_recent_my_trades(symbol=sym, since=since_ms, limit=limit)
    fallback_rows = list(payload.get("trades") or [])
    raw_rows = []
    attempts = []
    fill_window_read_ok = False
    end_ms = int(time.time() * 1000)
    try:
        page_size = min(1000, max(1, int(limit or 500)))
    except (TypeError, ValueError, OverflowError):
        page_size = 500
    max_pages = 100
    if since_ms is None or since_ms < 0 or since_ms > end_ms:
        attempts.append({"method": "fillHistory", "ok": False, "error": "INVALID_OR_MISSING_HISTORY_WINDOW"})
    else:
        ex = exchange()
        method_name = "swapV2PrivateGetTradeFillHistory"
        method = getattr(ex, method_name, None)
        if not callable(method):
            attempts.append({"method": method_name, "ok": False, "error": "FILL_HISTORY_ENDPOINT_UNAVAILABLE"})
        else:
            cursor = "0"
            seen_cursors = {cursor}
            for page_index in range(1, max_pages + 1):
                params = {
                    "symbol": bingx_api_symbol(sym),
                    "startTs": since_ms,
                    "endTs": end_ms,
                    "lastFillId": cursor,
                    "pageIndex": page_index,
                    "pageSize": page_size,
                }
                try:
                    response = method(dict(params))
                    response_code = response.get("code") if isinstance(response, dict) else None
                    response_data = response.get("data") if isinstance(response, dict) else None
                    page_rows = (
                        response_data.get("fill_orders")
                        if isinstance(response_data, dict)
                        else None
                    )
                    def valid_fill_row(row):
                        trade_id = str(
                            _rcr_v1_first(row, "tradeId", "trade_id", default="") or ""
                        ).strip()
                        order_id_value = str(
                            _rcr_v1_first(row, "orderId", "orderID", "order_id", default="") or ""
                        ).strip()
                        row_symbol = str(_rcr_v1_first(row, "symbol", default="") or "").strip()
                        quantity_value = _rcr_v1_first(
                            row, "qty", "quantity", "filled", "executedQty", "volume", "size"
                        )
                        info = _rcr_v1_info(row)
                        if quantity_value in (None, ""):
                            quantity_value = next(
                                (
                                    info.get(key)
                                    for key in ("qty", "quantity", "filled", "executedQty", "volume", "size")
                                    if info.get(key) not in (None, "")
                                ),
                                None,
                            )
                        quantity = safe_float(quantity_value, None)
                        price = safe_float(_rcr_v1_first(row, "price", default=None), None)
                        timestamp = _rcr_v1_item_timestamp(row)
                        return bool(
                            trade_id.isdecimal()
                            and int(trade_id) > 0
                            and order_id_value
                            and row_symbol
                            and _rcr_v1_symbol_matches(row, sym)
                            and _rcr_v1_side(row) in {"buy", "sell"}
                            and price is not None
                            and math.isfinite(price)
                            and price > 0
                            and quantity is not None
                            and math.isfinite(quantity)
                            and quantity > 0
                            and timestamp is not None
                            and math.isfinite(timestamp)
                            and timestamp > 0
                        )

                    if (
                        str(response_code) != "0"
                        or not isinstance(page_rows, list)
                        or any(not isinstance(row, dict) for row in page_rows)
                        or len(page_rows) > page_size
                        or any(not valid_fill_row(row) for row in page_rows)
                    ):
                        attempts.append({
                            "method": method_name,
                            "ok": False,
                            "page_index": page_index,
                            "error": "INVALID_FILL_HISTORY_PAGE",
                        })
                        break
                    raw_rows.extend(page_rows)
                    attempts.append({
                        "method": method_name,
                        "ok": True,
                        "page_index": page_index,
                        "count": len(page_rows),
                    })
                    if len(page_rows) < page_size:
                        fill_window_read_ok = True
                        break
                    next_cursor = str(
                        _rcr_v1_first(page_rows[-1], "tradeId", "trade_id", default="")
                        or ""
                    ).strip()
                    if not next_cursor or next_cursor in seen_cursors:
                        attempts.append({
                            "method": method_name,
                            "ok": False,
                            "page_index": page_index,
                            "error": "FILL_HISTORY_CURSOR_MISSING_OR_REPEATED",
                        })
                        break
                    cursor = next_cursor
                    seen_cursors.add(cursor)
                except Exception as exc:
                    attempts.append({
                        "method": method_name,
                        "ok": False,
                        "page_index": page_index,
                        "error": str(exc)[:500],
                    })
                    break
            else:
                attempts.append({
                    "method": method_name,
                    "ok": False,
                    "page_index": max_pages,
                    "error": "FILL_HISTORY_PAGE_LIMIT_REACHED",
                })

    # CCXT's recent-trades result may be truncated or use a different history
    # window. Keep it for diagnosis only; never blend it into the verified raw
    # window that can support a close reconciliation.
    rows = raw_rows if fill_window_read_ok else fallback_rows
    oid = str(order_id or "").strip()
    cid = str(client_order_id or "").strip()
    matched = [
        item
        for item in rows
        if isinstance(item, dict)
        and _rcr_v1_symbol_matches(item, sym)
        and (
            not (oid or cid)
            or (
                (not oid or not _rcr_v1_order_id(item) or _rcr_v1_order_id(item) == oid)
                and (not cid or not _rcr_v1_client_id(item) or _rcr_v1_client_id(item) == cid)
                and (
                    (oid and _rcr_v1_order_id(item) == oid)
                    or (cid and _rcr_v1_client_id(item) == cid)
                )
            )
        )
    ]
    return {
        "ok": fill_window_read_ok,
        "fallback_ok": bool(payload.get("ok")),
        "fill_window_read_ok": fill_window_read_ok,
        "fill_window_start_ms": since_ms,
        "fill_window_end_ms": end_ms,
        "version": REAL_CLOSE_RECONCILIATION_V1_VERSION,
        "symbol": sym,
        "trades": matched,
        "all_trades": rows,
        "matched_count": len(matched),
        "attempts": attempts,
        "error": (
            None
            if fill_window_read_ok
            else (attempts[-1].get("error") if attempts else "FILL_HISTORY_READ_UNVERIFIED")
        ),
        "read_only": True,
        "sent": False,
    }




def _rcr_v1_income_identity(item):
    """Chave estável para deduplicar lançamentos financeiros retornados por aliases da API."""
    if not isinstance(item, dict):
        return None
    tran_id = str(_rcr_v1_first(item, "tranId", "transactionId", "transaction_id", default="") or "").strip()
    if tran_id:
        return f"TRAN:{tran_id}"
    trade_id = str(_rcr_v1_first(item, "tradeId", "trade_id", default="") or "").strip()
    income_type = str(_rcr_v1_first(item, "incomeType", "type", "category", default="") or "").upper().strip()
    ts = _rcr_v1_first(item, "time", "timestamp", "transactTime", "createdTime", "created_at", default="")
    amount = _rcr_v1_first(item, "income", "amount", "pnl", "profit", "change", default="")
    asset = str(_rcr_v1_first(item, "asset", "currency", "code", default="") or "").upper().strip()
    info_text = str(_rcr_v1_first(item, "info", default="") or "").strip()
    symbol = str(_rcr_v1_first(item, "symbol", default="") or "").upper().replace("/", "").replace("-", "")
    if trade_id or income_type or ts or amount not in (None, ""):
        return "COMPOSITE:" + "|".join(map(str, (trade_id, income_type, ts, amount, asset, info_text, symbol)))
    try:
        return "RAW:" + json.dumps(item, ensure_ascii=False, sort_keys=True, default=str)
    except Exception:
        return "RAW:" + str(item)


def _rcr_v1_income_fingerprint(item):
    """Fingerprint financeiro usado para detectar colisões ambíguas sob a mesma transação."""
    return (
        str(_rcr_v1_first(item, "tradeId", "trade_id", default="") or "").strip(),
        str(_rcr_v1_first(item, "incomeType", "type", "category", default="") or "").upper().strip(),
        str(_rcr_v1_first(item, "time", "timestamp", "transactTime", "createdTime", "created_at", default="") or "").strip(),
        str(_rcr_v1_first(item, "income", "amount", "pnl", "profit", "change", default="") or "").strip(),
        str(_rcr_v1_first(item, "asset", "currency", "code", default="") or "").upper().strip(),
        str(_rcr_v1_first(item, "symbol", default="") or "").upper().strip(),
    )


def _rcr_v1_dedupe_income(rows):
    """Remove duplicatas exatas e sinaliza colisões financeiras ambíguas."""
    unique = []
    seen = {}
    duplicates_removed = 0
    conflicts = []
    for item in rows or []:
        if not isinstance(item, dict):
            continue
        key = _rcr_v1_income_identity(item)
        fp = _rcr_v1_income_fingerprint(item)
        if key in seen:
            duplicates_removed += 1
            if seen[key] != fp:
                conflicts.append({"key": key, "first": list(seen[key]), "duplicate": list(fp)})
            continue
        seen[key] = fp
        unique.append(item)
    return {
        "items": unique,
        "raw_count": len([x for x in (rows or []) if isinstance(x, dict)]),
        "deduped_count": len(unique),
        "duplicates_removed": duplicates_removed,
        "conflicts": conflicts,
        "dedup_ok": not conflicts,
    }

def fetch_realized_income(symbol, since=None, limit=500):
    """Consulta ledger/income read-only para PnL realizado, taxas e funding, com deduplicação."""
    sym = normalize_symbol(symbol)
    since_ms = int(float(since) * 1000) if since and float(since) < 10_000_000_000 else (int(float(since)) if since else None)
    ex = exchange()
    rows = []
    attempts = []
    fetch_ledger = getattr(ex, "fetch_ledger", None)
    if callable(fetch_ledger):
        try:
            try:
                data = fetch_ledger(None, since_ms, limit, {"type": BINGX_DEFAULT_TYPE})
            except TypeError:
                data = fetch_ledger(None, since_ms, limit)
            rows.extend([item for item in data or [] if isinstance(item, dict)])
            attempts.append({"method": "fetch_ledger", "ok": True, "count": len(data or [])})
        except Exception as exc:
            attempts.append({"method": "fetch_ledger", "ok": False, "error": str(exc)[:500]})

    raw_rows, raw_attempts = _rcr_v1_call_raw(
        [
            "swapV2PrivateGetUserIncome",
            "swap_v2_private_get_user_income",
            "swapV3PrivateGetUserIncome",
            "swap_v3_private_get_user_income",
        ],
        {
            "symbol": bingx_api_symbol(sym),
            "startTime": since_ms,
            "limit": min(max(int(limit or 500), 1), 1000),
        },
    )
    rows.extend(raw_rows)
    attempts.extend(raw_attempts)
    rows = [item for item in rows if _rcr_v1_symbol_matches(item, sym)]
    dedup = _rcr_v1_dedupe_income(rows)
    return {
        "ok": bool(dedup.get("items")) or any(item.get("ok") for item in attempts),
        "version": REAL_CLOSE_RECONCILIATION_V1_VERSION,
        "symbol": sym,
        "items": dedup.get("items") or [],
        "count": dedup.get("deduped_count", 0),
        "raw_count": dedup.get("raw_count", 0),
        "deduped_count": dedup.get("deduped_count", 0),
        "duplicates_removed": dedup.get("duplicates_removed", 0),
        "duplicate_conflicts": dedup.get("conflicts") or [],
        "dedup_ok": bool(dedup.get("dedup_ok")),
        "attempts": attempts,
        "read_only": True,
        "sent": False,
    }


def reconcile_closed_trade(symbol, side, open_order_id=None, client_order_id=None, opened_at=None, opened_epoch=None, qty=None, entry_price=None):
    """
    Reconcilia um trade já fechado usando ordem de entrada + fills opostos.

    Prioridade de preço de entrada:
    1) média ponderada dos fills reais de abertura;
    2) preço médio da ordem real na BingX;
    3) preço planejado/Registry apenas como fallback.
    """
    sym = normalize_symbol(symbol)
    side_n = str(side or "").upper().strip()
    open_side = "sell" if side_n in {"SHORT", "SELL"} else "buy"
    close_side = "buy" if open_side == "sell" else "sell"
    position_side = "SHORT" if open_side == "sell" else "LONG"
    start_epoch = _rcr_v1_epoch(opened_epoch, None) or _rcr_v1_epoch(opened_at, None)
    if start_epoch:
        start_epoch = max(0.0, start_epoch - 300.0)

    order_payload = fetch_order_by_id(sym, order_id=open_order_id, client_order_id=client_order_id)
    order = order_payload.get("order") if isinstance(order_payload.get("order"), dict) else {}
    order_ts = _rcr_v1_item_timestamp(order) or start_epoch
    registry_entry = safe_float(entry_price, None)
    order_entry = _rcr_v1_price(order)
    expected_qty = abs(safe_float(qty, 0.0) or 0.0) or _rcr_v1_amount(order)

    all_trades_payload = fetch_order_trades(
        sym,
        order_id=open_order_id,
        client_order_id=client_order_id,
        since=order_ts or start_epoch,
        limit=800,
    )
    all_trades = [item for item in (all_trades_payload.get("all_trades") or []) if isinstance(item, dict)]
    all_trades.sort(key=lambda item: _rcr_v1_item_timestamp(item) or 0.0)

    opening_fills = []
    closing_candidates = []
    oid = str(open_order_id or "").strip()
    cid = str(client_order_id or "").strip()
    for item in all_trades:
        if not _rcr_v1_symbol_matches(item, sym):
            continue
        item_side = _rcr_v1_side(item)
        item_position_side = _rcr_v1_position_side(item)
        item_ts = _rcr_v1_item_timestamp(item)
        item_oid = _rcr_v1_order_id(item)
        item_cid = _rcr_v1_client_id(item)
        identity_conflict = bool(
            (oid and item_oid and item_oid != oid)
            or (cid and item_cid and item_cid != cid)
        )
        is_open_id = bool(
            not identity_conflict
            and (
                (oid and item_oid == oid)
                or (cid and item_cid == cid)
            )
        )
        if is_open_id or (item_side == open_side and order_ts and item_ts and abs(item_ts - order_ts) <= 180):
            opening_fills.append(item)
            continue
        if item_side != close_side:
            continue
        if item_position_side and item_position_side != position_side:
            continue
        if order_ts and item_ts and item_ts < order_ts:
            continue
        closing_candidates.append(item)

    selected_closing = []
    selected_qty = 0.0
    target_qty = expected_qty
    for item in closing_candidates:
        amount = _rcr_v1_amount(item)
        if amount <= 0:
            continue
        selected_closing.append(item)
        selected_qty += amount
        if target_qty and selected_qty >= target_qty * 0.999:
            break

    open_qty = sum(_rcr_v1_amount(item) for item in opening_fills)
    open_cost = sum((_rcr_v1_price(item) or 0.0) * _rcr_v1_amount(item) for item in opening_fills)
    opening_fill_entry = open_cost / open_qty if open_qty else None
    entry = opening_fill_entry or order_entry or registry_entry
    entry_source = "BROKER_OPENING_FILLS" if opening_fill_entry is not None else (
        "BROKER_ORDER_AVERAGE" if order_entry is not None else "REGISTRY_FALLBACK"
    )
    if not expected_qty and open_qty:
        expected_qty = open_qty

    weighted_cost = sum((_rcr_v1_price(item) or 0.0) * _rcr_v1_amount(item) for item in selected_closing)
    exit_price = weighted_cost / selected_qty if selected_qty > 0 else None

    opening_fill_fee = sum(_rcr_v1_fee(item) for item in opening_fills)
    closing_fill_fee = sum(_rcr_v1_fee(item) for item in selected_closing)
    order_opening_fee = _rcr_v1_fee(order)
    realized_values = [_rcr_v1_realized(item) for item in selected_closing]
    realized_values = [value for value in realized_values if value is not None]
    realized_gross = sum(realized_values) if realized_values else None
    if realized_gross is None and entry is not None and exit_price is not None and selected_qty > 0:
        realized_gross = ((entry - exit_price) if position_side == "SHORT" else (exit_price - entry)) * selected_qty

    income_payload = fetch_realized_income(sym, since=order_ts or start_epoch, limit=800)
    funding = 0.0
    ledger_realized = 0.0
    ledger_realized_found = False
    ledger_opening_fee = 0.0
    ledger_closing_fee = 0.0
    ledger_opening_fee_found = False
    ledger_closing_fee_found = False
    fee_income_tran_ids = []
    close_order_ids = sorted({value for value in (_rcr_v1_order_id(item) for item in selected_closing) if value})
    opening_reference_ids = {str(value) for value in (oid, cid) if value}
    closing_reference_ids = set(close_order_ids)
    for item in opening_fills:
        opening_reference_ids.update(_rcr_v1_reference_ids(item))
    opening_reference_ids.update(_rcr_v1_reference_ids(order))
    for item in selected_closing:
        closing_reference_ids.update(_rcr_v1_reference_ids(item))
    opening_window = _rcr_v11_time_window(
        [order_ts]
        + [_rcr_v1_item_timestamp(item) for item in opening_fills]
    )
    closing_window = _rcr_v11_time_window(
        [_rcr_v1_item_timestamp(item) for item in selected_closing]
    )
    fee_association_ambiguities = []
    for item in income_payload.get("items") or []:
        item_ts = _rcr_v1_item_timestamp(item)
        if order_ts and item_ts and item_ts < order_ts:
            continue
        type_text = str(_rcr_v1_first(item, "type", "incomeType", "category", default="") or "").upper()
        amount = safe_float(_rcr_v1_first(item, "amount", "income", "pnl", "profit", "change"), None)
        if amount is None:
            continue
        if "FUND" in type_text:
            funding += amount
        elif "FEE" in type_text or "COMMISSION" in type_text:
            fee_value = abs(amount)
            tran_id = str(
                _rcr_v1_first(
                    item,
                    "tranId",
                    "transactionId",
                    "transaction_id",
                    default="",
                )
                or ""
            ).strip()
            association = _rcr_v11_fee_income_role(
                item,
                sym,
                opening_reference_ids,
                closing_reference_ids,
                opening_window,
                closing_window,
            )
            if association.get("ambiguous"):
                fee_association_ambiguities.append(
                    {
                        "tran_id": tran_id or None,
                        "trade_id": str(
                            _rcr_v1_first(item, "tradeId", "trade_id", default="")
                            or ""
                        ).strip()
                        or None,
                        "reason": association.get("reason"),
                        "semantic_roles": association.get("semantic_roles") or [],
                        "reference_roles": association.get("reference_roles") or [],
                        "time_roles": association.get("time_roles") or [],
                    }
                )
                continue
            if association.get("role") == "OPENING":
                ledger_opening_fee += fee_value
                ledger_opening_fee_found = True
                if tran_id:
                    fee_income_tran_ids.append(tran_id)
            elif association.get("role") == "CLOSING":
                ledger_closing_fee += fee_value
                ledger_closing_fee_found = True
                if tran_id:
                    fee_income_tran_ids.append(tran_id)
        elif any(token in type_text for token in ("REALIZED", "PNL", "CLOSE")):
            ledger_realized += amount
            ledger_realized_found = True

    if ledger_realized_found:
        realized_gross = ledger_realized

    opening_fee = (
        ledger_opening_fee
        if ledger_opening_fee_found
        else (opening_fill_fee if opening_fill_fee > 0 else order_opening_fee)
    )
    closing_fee = ledger_closing_fee if ledger_closing_fee_found else closing_fill_fee
    fee_total = opening_fee + closing_fee

    positions = []
    position_error = None
    position_read_ok = False
    try:
        positions_result = get_positions([sym])
        if not isinstance(positions_result, list) or any(
            not isinstance(item, dict) for item in positions_result
        ):
            raise ValueError("INVALID_POSITION_READ_RESPONSE")
        positions = positions_result
        position_read_ok = True
    except Exception as exc:
        position_error = str(exc)
    relevant_open = []
    for pos in positions or []:
        if not isinstance(pos, dict) or not _rcr_v1_symbol_matches(pos, sym):
            continue
        pside = _rcr_v1_position_side(pos)
        if pside and pside != position_side:
            continue
        contracts = _rcr_v1_position_amount(pos)
        if contracts is None or not math.isfinite(contracts):
            position_read_ok = False
            position_error = "POSITION_AMOUNT_UNVERIFIED"
            break
        contracts = abs(contracts)
        if contracts > 0:
            relevant_open.append(pos)

    qty_tolerance = max(abs(expected_qty) * 0.001, 1e-12) if expected_qty else 0.0
    qty_exceeds_expected = bool(
        expected_qty and selected_qty > expected_qty + qty_tolerance
    )
    qty_complete = bool(
        expected_qty
        and abs(selected_qty - expected_qty) <= qty_tolerance
        and not qty_exceeds_expected
    )
    position_closed = position_read_ok and len(relevant_open) == 0
    fee_association_ok = not fee_association_ambiguities
    financial_dedup_ok = bool(
        income_payload.get("dedup_ok", True) and fee_association_ok
    )
    fill_window_read_ok = bool(all_trades_payload.get("fill_window_read_ok"))
    complete = bool(entry is not None and exit_price is not None and selected_qty > 0 and qty_complete and position_closed and financial_dedup_ok and fill_window_read_ok)
    net_pnl = (realized_gross or 0.0) - fee_total + funding if realized_gross is not None else None
    closed_at_epoch = max([_rcr_v1_item_timestamp(item) or 0.0 for item in selected_closing], default=0.0) or None
    closed_at = datetime.fromtimestamp(closed_at_epoch, TIMEZONE_BR).strftime("%d/%m/%Y %H:%M:%S") if closed_at_epoch else None

    issues = []
    if not order_payload.get("ok") and not opening_fills:
        issues.append("OPEN_ORDER_OR_FILL_NOT_FOUND")
    if entry is None:
        issues.append("ENTRY_PRICE_MISSING")
    if not selected_closing:
        issues.append("CLOSING_FILL_NOT_FOUND")
    if qty_exceeds_expected:
        issues.append("CLOSING_QTY_EXCEEDS_EXPECTED")
    elif expected_qty and not qty_complete:
        issues.append("CLOSING_QTY_INCOMPLETE")
    if not position_read_ok:
        issues.append("POSITION_READ_UNVERIFIED")
    elif not position_closed:
        issues.append("POSITION_STILL_OPEN")
    if not fill_window_read_ok:
        issues.append("FILL_HISTORY_WINDOW_UNVERIFIED")
    if realized_gross is None:
        issues.append("REALIZED_PNL_MISSING")
    if not financial_dedup_ok:
        if income_payload.get("dedup_ok", True):
            issues.append("AMBIGUOUS_FEE_ASSOCIATION")
        else:
            issues.append("AMBIGUOUS_INCOME_DUPLICATES")

    return {
        "ok": True,
        "complete": complete,
        "status": (
            "BROKER_CLOSE_RECONCILED"
            if complete
            else (
                "CLOSING_QTY_EXCEEDS_EXPECTED"
                if qty_exceeds_expected
                else (
                    "FEE_ASSOCIATION_INCONCLUSIVE"
                    if not fee_association_ok
                    else "BROKER_CLOSE_RECONCILIATION_INCOMPLETE"
                )
            )
        ),
        "version": REAL_CLOSE_RECONCILIATION_V1_VERSION,
        "generated_at": agora_sp_str(),
        "read_only": True,
        "sent": False,
        "would_send_order": False,
        "symbol": sym,
        "side": position_side,
        "open_order_id": open_order_id,
        "client_order_id": client_order_id,
        "close_order_ids": close_order_ids,
        "entry_price": entry,
        "entry_price_source": entry_source,
        "opening_fill_entry_price": opening_fill_entry,
        "order_entry_price": order_entry,
        "registry_entry_price": registry_entry,
        "exit_price": exit_price,
        "expected_qty": expected_qty,
        "closed_qty": selected_qty,
        "qty_tolerance": qty_tolerance,
        "qty_exceeds_expected": qty_exceeds_expected,
        "qty_complete": qty_complete,
        "position_closed": position_closed,
        "position_read_ok": position_read_ok,
        "closed_at": closed_at,
        "closed_at_epoch": closed_at_epoch,
        "realized_pnl_gross": realized_gross,
        "opening_fee": opening_fee,
        "closing_fee": closing_fee,
        "fee_total": fee_total,
        "opening_fee_source": (
            "INCOME_LEDGER_DEDUPED"
            if ledger_opening_fee_found
            else ("OPENING_FILLS" if opening_fill_fee > 0 else "ORDER")
        ),
        "closing_fee_source": (
            "INCOME_LEDGER_DEDUPED"
            if ledger_closing_fee_found
            else "CLOSING_FILLS"
        ),
        "fee_income_tran_ids": sorted(set(fee_income_tran_ids)),
        "fee_association_ok": fee_association_ok,
        "fee_association_ambiguities": fee_association_ambiguities,
        "funding": funding,
        "net_pnl": net_pnl,
        "financial_dedup_ok": financial_dedup_ok,
        "income_raw_count": income_payload.get("raw_count"),
        "income_deduped_count": income_payload.get("deduped_count"),
        "income_duplicates_removed": income_payload.get("duplicates_removed"),
        "income_duplicate_conflicts": income_payload.get("duplicate_conflicts") or [],
        "opening_fills": opening_fills,
        "closing_fills": selected_closing,
        "income_items": income_payload.get("items") or [],
        "open_positions": relevant_open,
        "position_fetch_error": position_error,
        "issues": issues,
        "data_quality": "HIGH_BROKER_RECONCILED_DEDUPED" if complete else "LOW_INCOMPLETE",
        "order_lookup": order_payload,
        "trade_lookup": {
            "ok": all_trades_payload.get("ok"),
            "fallback_ok": all_trades_payload.get("fallback_ok"),
            "fill_window_read_ok": fill_window_read_ok,
            "fill_window_start_ms": all_trades_payload.get("fill_window_start_ms"),
            "fill_window_end_ms": all_trades_payload.get("fill_window_end_ms"),
            "error": all_trades_payload.get("error"),
            "attempts": all_trades_payload.get("attempts") or [],
            "total_count": len(all_trades),
        },
        "income_lookup": {
            "ok": income_payload.get("ok"),
            "count": income_payload.get("count"),
            "raw_count": income_payload.get("raw_count"),
            "deduped_count": income_payload.get("deduped_count"),
            "duplicates_removed": income_payload.get("duplicates_removed"),
            "duplicate_conflicts": income_payload.get("duplicate_conflicts") or [],
            "dedup_ok": income_payload.get("dedup_ok"),
            "attempts": income_payload.get("attempts"),
        },
    }



# ==============================================================================
# PATCH 2026-07-11 — REAL POSITION MANAGEMENT HARDENING V1
# ==============================================================================
# Gestão protetiva read/write para posições reais já abertas.
# - Confirma quantidade da perna correta antes de reduzir ou trocar stop.
# - Exige token efêmero para cada escrita LIVE.
# - Redimensiona stop após TP50 para evitar reversão em Hedge Mode.
# - BE/trailing só são confirmados após atualização real do stop na BingX.
# - Em falha de troca, tenta rollback para o stop anterior com a quantidade atual.

REAL_POSITION_MANAGEMENT_HARDENING_VERSION = "2026-07-11-REAL-POSITION-MANAGEMENT-HARDENING-V1"
BROKER_MANAGEMENT_CONFIRM_RETRIES = int(os.environ.get("BROKER_MANAGEMENT_CONFIRM_RETRIES", "3"))
BROKER_MANAGEMENT_CONFIRM_DELAY_SECONDS = float(os.environ.get("BROKER_MANAGEMENT_CONFIRM_DELAY_SECONDS", "0.35"))
BROKER_MANAGEMENT_AMOUNT_TOLERANCE = float(os.environ.get("BROKER_MANAGEMENT_AMOUNT_TOLERANCE", "0.0000000001"))


def _rpm_norm_side(value):
    value = str(value or "").upper().strip()
    if value in {"LONG", "BUY"}:
        return "LONG"
    if value in {"SHORT", "SELL"}:
        return "SHORT"
    return value


def _rpm_symbol_key(value):
    return str(value or "").upper().replace("/USDT:USDT", "USDT").replace("/USDT", "USDT").replace(":USDT", "").replace("-", "")


def _rpm_position_amount(item):
    return _rcr_v1_position_amount(item)


def _rpm_position_side(item):
    info = item.get("info") if isinstance(item, dict) and isinstance(item.get("info"), dict) else {}
    value = item.get("side") if isinstance(item, dict) else None
    value = value or info.get("positionSide") or info.get("side")
    return _rpm_norm_side(value)


def _rpm_position_symbol(item):
    info = item.get("info") if isinstance(item, dict) and isinstance(item.get("info"), dict) else {}
    return _rpm_symbol_key((item.get("symbol") if isinstance(item, dict) else None) or info.get("symbol"))


def managed_position_snapshot(symbol, side, expected_amount=None):
    """Lê apenas a perna symbol+side e valida propriedade pela quantidade esperada."""
    sym = normalize_symbol(symbol)
    wanted_symbol = _rpm_symbol_key(sym)
    wanted_side = _rpm_norm_side(side)
    expected = _cq_patch_safe_float(expected_amount, None)
    try:
        rows = get_positions([sym])
        matched = []
        total = 0.0
        for item in rows or []:
            if not isinstance(item, dict):
                continue
            if _rpm_position_symbol(item) != wanted_symbol:
                continue
            item_side = _rpm_position_side(item)
            if item_side and item_side != wanted_side:
                continue
            amount = _rpm_position_amount(item)
            if amount is None or not math.isfinite(amount):
                raise ValueError("POSITION_AMOUNT_INVALID")
            if amount <= BROKER_MANAGEMENT_AMOUNT_TOLERANCE:
                continue
            total += amount
            matched.append({
                "symbol": item.get("symbol"),
                "side": item_side,
                "amount": amount,
                "entry_price": _cq_patch_safe_float(item.get("entryPrice") or (item.get("info") or {}).get("avgPrice"), None),
                "mark_price": _cq_patch_safe_float(item.get("markPrice") or (item.get("info") or {}).get("markPrice"), None),
            })
        mismatch = False
        if expected is not None:
            mismatch = abs(total - expected) > max(BROKER_MANAGEMENT_AMOUNT_TOLERANCE, abs(expected) * 1e-6)
        return {
            "ok": True,
            "version": REAL_POSITION_MANAGEMENT_HARDENING_VERSION,
            "symbol": sym,
            "side": wanted_side,
            "amount": total,
            "expected_amount": expected,
            "position_closed": total <= BROKER_MANAGEMENT_AMOUNT_TOLERANCE,
            "ownership_safe": not mismatch,
            "amount_mismatch": mismatch,
            "matched_count": len(matched),
            "positions": matched,
            "status": "POSITION_CLOSED" if total <= BROKER_MANAGEMENT_AMOUNT_TOLERANCE else ("POSITION_AMOUNT_MISMATCH" if mismatch else "POSITION_MATCHED"),
            "read_only": True,
            "sent": False,
        }
    except Exception as exc:
        return {
            "ok": False,
            "version": REAL_POSITION_MANAGEMENT_HARDENING_VERSION,
            "symbol": sym,
            "side": wanted_side,
            "amount": None,
            "expected_amount": expected,
            "ownership_safe": False,
            "status": "POSITION_SNAPSHOT_ERROR",
            **_managed_exception_details(exc),
            "read_only": True,
            "sent": False,
        }


def _managed_sanitize_exception_text(value, limit=240):
    """Return bounded diagnostics without credentials, signed URLs, or host paths."""
    if value in (None, ""):
        return "ERROR_DETAILS_UNAVAILABLE"
    text = str(value).replace("\r", " ").replace("\n", " ").strip()
    # URLs can carry credentials in either the authority or query string.  The
    # diagnostic does not need the endpoint, so redact the complete URL.
    text = re.sub(r"(?i)https?://[^\s,;]+", "[REDACTED_URL]", text)
    # Do not disclose host filesystem layout through exchange/client errors.
    text = re.sub(r"(?i)(?<![a-z0-9_])[a-z]:[\\/][^\s,;]*", "[REDACTED_PATH]", text)
    text = re.sub(r"(?<![\w:])/(?:[^/\s]+/)*[^/\s,;]+", "[REDACTED_PATH]", text)
    credential = r"(?:api[_-]?key|apikey|token|secret|authorization|signature|cookie)"
    text = re.sub(
        rf"(?i)\b{credential}\b\s*[:=]\s*(?:bearer\s+)?[^\s,;&]+",
        "[REDACTED_CREDENTIAL]",
        text,
    )
    text = re.sub(r"(?i)\bbearer\s+[^\s,;&]+", "[REDACTED_CREDENTIAL]", text)
    # Remove even field names left without a value; they are not operationally
    # useful and their absence makes the public contract easy to verify.
    text = re.sub(rf"(?i)\b{credential}\b", "[REDACTED_FIELD]", text)
    bounded_limit = max(1, min(500, int(limit)))
    return (text or "ERROR_DETAILS_REDACTED")[:bounded_limit]


def _managed_exception_details(exc, limit=240):
    return {
        "error_type": str(type(exc).__name__ or "Exception")[:120],
        "error": _managed_sanitize_exception_text(exc, limit=limit),
    }


def _managed_sanitize_snapshot_value(value, depth=0):
    """Bound recursively normalized read-only evidence; never project raw payloads."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _managed_sanitize_exception_text(value, limit=240)
    if depth >= 4:
        return "[REDACTED_NESTING_LIMIT]"
    if isinstance(value, list):
        return [
            _managed_sanitize_snapshot_value(item, depth=depth + 1)
            for item in value[:20]
        ]
    if isinstance(value, dict):
        return {
            str(key)[:80]: _managed_sanitize_snapshot_value(item, depth=depth + 1)
            for key, item in list(value.items())[:60]
        }
    return _managed_sanitize_exception_text(value, limit=240)


def _managed_symbol_identity(value):
    normalized = str(normalize_symbol(value) or "").upper().strip()
    return (
        normalized.replace(":USDT", "")
        .replace("/", "")
        .replace("-", "")
        .replace("_", "")
    )


def _normalize_managed_order_payload(order, requested_symbol=None, requested_order_id=None):
    """Normalize factual order evidence without exposing the raw exchange payload."""
    payload = order if isinstance(order, dict) else {}
    info = payload.get("info") if isinstance(payload.get("info"), dict) else {}

    def first_present(*candidates):
        for candidate in candidates:
            if candidate is not None and candidate != "":
                return candidate
        return None

    def typed_value(field_name, *candidates):
        selected = None
        for source, candidate in candidates:
            if candidate is not None and candidate != "":
                value = str(candidate).upper().strip()
                type_sources.append({
                    "field": field_name,
                    "source": source,
                    "value": value,
                })
                if selected is None:
                    selected = value
        return selected

    def numeric_aliases_well_formed(keys):
        for source in (payload, info):
            for key in keys:
                value = source.get(key)
                if value in (None, ""):
                    continue
                if isinstance(value, bool):
                    return False
                try:
                    if not math.isfinite(float(value)):
                        return False
                except (TypeError, ValueError, OverflowError):
                    return False
        return True

    def safe_diagnostic_text(value, limit=240):
        if value in (None, ""):
            return None
        text = str(value).replace("\r", " ").replace("\n", " ").strip()
        lowered = text.lower()
        if any(token in lowered for token in (
            "api_key", "apikey", "secret", "signature=", "authorization",
            "bearer ", "token=", "cookie:", "c:\\", "c:/", "/data/", "/home/",
        )):
            return "REDACTED_SENSITIVE_VALUE"
        return text[:max(1, int(limit))]

    type_sources = []

    factual_order_id = first_present(
        payload.get("id"),
        info.get("orderId"),
        info.get("order_id"),
    )
    factual_symbol = first_present(
        payload.get("symbol"),
        info.get("symbol"),
        info.get("contract"),
        info.get("instrument"),
    )
    execution_type = typed_value(
        "execution_type",
        ("payload.type", payload.get("type")),
        ("info.type", info.get("type")),
    )
    order_type = typed_value(
        "order_type",
        ("payload.orderType", payload.get("orderType")),
        ("info.orderType", info.get("orderType")),
    )
    plan_type = typed_value(
        "plan_type",
        ("payload.planType", payload.get("planType")),
        ("info.planType", info.get("planType")),
    )
    trigger_order_type = typed_value(
        "trigger_order_type",
        ("payload.triggerOrderType", payload.get("triggerOrderType")),
        ("info.triggerOrderType", info.get("triggerOrderType")),
    )
    legacy_type = first_present(execution_type, order_type, plan_type, trigger_order_type)
    order_side = first_present(payload.get("side"), info.get("side"), info.get("orderSide"))
    position_side = first_present(
        info.get("positionSide"),
        info.get("position_side"),
        info.get("posSide"),
        payload.get("positionSide"),
        payload.get("position_side"),
        payload.get("posSide"),
    )
    reduce_only = first_present(
        info.get("reduceOnly"),
        info.get("reduce_only"),
        payload.get("reduceOnly"),
        payload.get("reduce_only"),
    )
    close_position = first_present(
        info.get("closePosition"),
        info.get("close_position"),
        info.get("closeAll"),
        info.get("closeAllPosition"),
        payload.get("closePosition"),
        payload.get("close_position"),
    )
    close_semantic = first_present(
        payload.get("closeSide"),
        payload.get("positionAction"),
        payload.get("orderAction"),
        info.get("closeSide"),
        info.get("closeType"),
        info.get("positionAction"),
        info.get("orderAction"),
        info.get("tradeType"),
        info.get("intent"),
    )
    close_percent = first_present(
        payload.get("closePercent"),
        payload.get("closePercentage"),
        info.get("closePercent"),
        info.get("closePercentage"),
        info.get("closeRate"),
        info.get("percentage"),
    )
    stop_loss_price = first_present(
        payload.get("stopLossPrice"),
        info.get("stopLossPrice"),
    )
    take_profit_price = first_present(
        payload.get("takeProfitPrice"),
        info.get("takeProfitPrice"),
    )
    stop_price = first_present(
        stop_loss_price,
        payload.get("stopPrice"),
        payload.get("triggerPrice"),
        info.get("stopPrice"),
        info.get("triggerPrice"),
        payload.get("price"),
        info.get("price"),
    )
    working_type = first_present(
        payload.get("workingType"),
        payload.get("triggerType"),
        payload.get("triggerPriceType"),
        info.get("workingType"),
        info.get("triggerType"),
        info.get("triggerPriceType"),
    )
    raw_status = first_present(
        payload.get("raw_status"),
        payload.get("rawStatus"),
        info.get("status"),
        info.get("orderStatus"),
        info.get("planStatus"),
        info.get("executeStatus"),
    )
    failure_code = first_present(
        payload.get("failure_code"), payload.get("errorCode"), payload.get("code"),
        info.get("failureCode"), info.get("errorCode"), info.get("code"),
    )
    failure_reason = first_present(
        payload.get("failure_reason"), payload.get("errorMessage"), payload.get("message"),
        info.get("failureReason"), info.get("errorMessage"), info.get("msg"), info.get("message"),
    )
    executed_quantity = first_present(
        payload.get("executed_quantity"), payload.get("executedQty"), payload.get("filled"),
        info.get("executedQty"), info.get("filledQty"),
    )
    remaining_quantity = first_present(
        payload.get("remaining_quantity"), payload.get("remaining"),
        info.get("remainingQty"), info.get("leftQty"),
    )
    derived_order_id = first_present(
        payload.get("derived_order_id"), payload.get("triggeredOrderId"),
        info.get("derivedOrderId"), info.get("triggeredOrderId"), info.get("executeOrderId"),
    )
    raw_fills = first_present(payload.get("fills"), payload.get("trades"), info.get("fills"))
    sanitized_fills = []
    if isinstance(raw_fills, list):
        for fill in raw_fills[:20]:
            if not isinstance(fill, dict):
                continue
            fill_info = fill.get("info") if isinstance(fill.get("info"), dict) else {}
            sanitized_fills.append({
                "id": safe_diagnostic_text(first_present(fill.get("id"), fill.get("tradeId"), fill_info.get("tradeId")), 120),
                "order_id": safe_diagnostic_text(first_present(fill.get("order"), fill.get("orderId"), fill_info.get("orderId")), 120),
                "amount": _cq_patch_safe_float(first_present(fill.get("amount"), fill.get("qty"), fill_info.get("qty")), None),
                "price": _cq_patch_safe_float(first_present(fill.get("price"), fill_info.get("price")), None),
            })
    return {
        "status": str(first_present(payload.get("status"), info.get("status"), "UNKNOWN")).upper(),
        "raw_status": str(raw_status).upper().strip() if raw_status not in (None, "") else None,
        "order_id": str(factual_order_id) if factual_order_id is not None else None,
        "requested_order_id": str(requested_order_id) if requested_order_id not in (None, "") else None,
        "client_order_id": first_present(
            payload.get("clientOrderId"),
            payload.get("clientOrderID"),
            info.get("clientOrderId"),
            info.get("clientOrderID"),
            info.get("client_order_id"),
        ),
        "symbol": factual_symbol,
        "requested_symbol": requested_symbol,
        # ``type`` is retained for compatibility.  The independent fields below
        # prevent a generic execution type (for example MARKET) from hiding the
        # factual purpose of a BingX stop plan.
        "type": str(legacy_type or "UNKNOWN").upper(),
        "execution_type": execution_type,
        "order_type": order_type,
        "plan_type": plan_type,
        "trigger_order_type": trigger_order_type,
        "type_sources": type_sources,
        "side": str(order_side or "UNKNOWN").upper(),
        "position_side": position_side,
        "reduce_only": reduce_only,
        "close_position": close_position,
        "close_semantic": close_semantic,
        "close_percent": close_percent,
        "amount": _cq_patch_safe_float(first_present(
            payload.get("amount"),
            payload.get("quantity"),
            payload.get("origQty"),
            info.get("origQty"),
            info.get("quantity"),
            info.get("qty"),
            info.get("orderQty"),
        ), None),
        "filled": _cq_patch_safe_float(first_present(
            payload.get("filled"),
            payload.get("executedQty"),
            info.get("executedQty"),
            info.get("filledQty"),
        ), 0.0),
        "remaining": _cq_patch_safe_float(first_present(
            payload.get("remaining"),
            info.get("remainingQty"),
            info.get("leftQty"),
        ), None),
        "executed_quantity": _cq_patch_safe_float(executed_quantity, None),
        "remaining_quantity": _cq_patch_safe_float(remaining_quantity, None),
        "failure_code": safe_diagnostic_text(failure_code, 120),
        "failure_reason": safe_diagnostic_text(failure_reason),
        "derived_order_id": safe_diagnostic_text(derived_order_id, 120),
        "fills": sanitized_fills,
        "fills_count": len(raw_fills) if isinstance(raw_fills, list) else 0,
        "average": _cq_patch_safe_float(first_present(
            payload.get("average"),
            payload.get("avgPrice"),
            info.get("avgPrice"),
        ), None),
        # Keep only sanitized validity flags so a readback projection cannot
        # hide malformed numeric aliases from the entry-fill validator.
        "numeric_aliases_well_formed": {
            "amount": numeric_aliases_well_formed((
                "amount", "quantity", "origQty", "qty", "orderQty",
            )),
            "filled": numeric_aliases_well_formed((
                "filled", "executedQty", "filledQty", "executed_quantity",
                "cumExecQty", "z",
            )),
            "average": numeric_aliases_well_formed((
                "average", "avgPrice", "ap",
            )),
        },
        "timestamp": first_present(
            payload.get("datetime"),
            payload.get("timestamp"),
            info.get("updateTime"),
            info.get("time"),
        ),
        "stop_price": _cq_patch_safe_float(stop_price, None),
        "stop_loss_price": _cq_patch_safe_float(stop_loss_price, None),
        "take_profit_price": _cq_patch_safe_float(take_profit_price, None),
        "working_type": working_type,
        "raw_info_available": bool(info),
        "raw_info_exposed": False,
    }


def managed_open_orders_snapshot(symbol):
    """Read a bounded, exact-symbol projection of currently open broker orders."""
    max_orders = 100
    try:
        sym = normalize_symbol(symbol)
        if not sym:
            return {
                "ok": False,
                "status": "OPEN_ORDERS_SYMBOL_REQUIRED",
                "symbol": None,
                "orders": [],
                "count": 0,
                "read_only": True,
                "sent": False,
                "version": REAL_POSITION_MANAGEMENT_HARDENING_VERSION,
            }
        ex = exchange()
        raw_orders = ex.fetch_open_orders(sym)
        if raw_orders is None:
            raw_orders = []
        if not isinstance(raw_orders, list):
            raise TypeError("fetch_open_orders returned a non-list payload")

        expected_identity = _managed_symbol_identity(sym)
        projected = []
        mismatched_count = 0
        for raw_order in raw_orders[:max_orders]:
            normalized = _normalize_managed_order_payload(
                raw_order,
                requested_symbol=sym,
            )
            actual_identity = _managed_symbol_identity(normalized.get("symbol"))
            if not actual_identity or actual_identity != expected_identity:
                mismatched_count += 1
                continue
            normalized["symbol_matches_request"] = True
            projected.append(_managed_sanitize_snapshot_value(normalized))

        truncated = len(raw_orders) > max_orders
        complete = not truncated and mismatched_count == 0
        if truncated:
            status = "OPEN_ORDERS_SNAPSHOT_LIMIT_EXCEEDED"
        elif mismatched_count:
            status = "OPEN_ORDERS_SYMBOL_SCOPE_MISMATCH"
        else:
            status = "OPEN_ORDERS_SNAPSHOT_OK"
        return {
            "ok": complete,
            "status": status,
            "symbol": sym,
            "orders": projected,
            "count": len(projected),
            "source_count": len(raw_orders),
            "mismatched_count": mismatched_count,
            "truncated": truncated,
            "read_only": True,
            "sent": False,
            "version": REAL_POSITION_MANAGEMENT_HARDENING_VERSION,
        }
    except Exception as exc:
        safe_symbol = _managed_sanitize_exception_text(symbol, limit=120) if symbol else None
        return {
            "ok": False,
            "status": "OPEN_ORDERS_SNAPSHOT_ERROR",
            "symbol": safe_symbol,
            "orders": [],
            "count": 0,
            **_managed_exception_details(exc),
            "read_only": True,
            "sent": False,
            "version": REAL_POSITION_MANAGEMENT_HARDENING_VERSION,
        }


def managed_order_snapshot(symbol, order_id):
    """Read one managed order without mutating it or inferring lifecycle ownership."""
    if not order_id:
        return {"ok": False, "status": "ORDER_ID_MISSING", "sent": False, "read_only": True, "version": REAL_POSITION_MANAGEMENT_HARDENING_VERSION}
    try:
        ex = exchange()
        order = ex.fetch_order(str(order_id), normalize_symbol(symbol))
        normalized = _normalize_managed_order_payload(
            order,
            requested_symbol=normalize_symbol(symbol),
            requested_order_id=order_id,
        )
        return {
            **normalized,
            "ok": True,
            "read_only": True,
            "sent": False,
            "version": REAL_POSITION_MANAGEMENT_HARDENING_VERSION,
        }
    except Exception as exc:
        exc_name = type(exc).__name__
        order_not_found_type = getattr(ccxt, "OrderNotFound", None)
        status = "ORDER_NOT_FOUND" if (exc_name == "OrderNotFound" or (order_not_found_type is not None and isinstance(exc, order_not_found_type))) else "ORDER_SNAPSHOT_ERROR"
        return {
            "ok": False,
            "status": status,
            "order_id": str(order_id),
            **_managed_exception_details(exc),
            "read_only": True,
            "sent": False,
            "version": REAL_POSITION_MANAGEMENT_HARDENING_VERSION,
        }


def managed_historical_order_snapshot(symbol, order_id):
    """Locate exact historical terminal evidence after an open/exact lookup miss."""
    if not order_id:
        return {
            "ok": False,
            "status": "ORDER_ID_MISSING",
            "order_id": None,
            "read_only": True,
            "sent": False,
            "version": REAL_POSITION_MANAGEMENT_HARDENING_VERSION,
        }
    try:
        lookup = fetch_order_by_id(symbol, order_id=str(order_id))
        raw_order = lookup.get("order") if isinstance(lookup, dict) and isinstance(lookup.get("order"), dict) else None
        if not raw_order:
            return {
                "ok": False,
                "status": "HISTORICAL_ORDER_NOT_FOUND",
                "order_id": str(order_id),
                "historical_lookup_matched_count": int((lookup or {}).get("matched_count") or 0),
                "read_only": True,
                "sent": False,
                "version": REAL_POSITION_MANAGEMENT_HARDENING_VERSION,
            }
        normalized = _normalize_managed_order_payload(
            raw_order,
            requested_symbol=normalize_symbol(symbol),
            requested_order_id=order_id,
        )
        actual_id = str(normalized.get("order_id") or "").strip()
        if actual_id != str(order_id).strip():
            return {
                "ok": False,
                "status": "HISTORICAL_ORDER_IDENTITY_MISMATCH",
                "order_id": actual_id or None,
                "requested_order_id": str(order_id),
                "historical_lookup_matched_count": int((lookup or {}).get("matched_count") or 0),
                "read_only": True,
                "sent": False,
                "version": REAL_POSITION_MANAGEMENT_HARDENING_VERSION,
            }
        return {
            **normalized,
            "ok": True,
            "historical": True,
            "historical_lookup_matched_count": int((lookup or {}).get("matched_count") or 0),
            "read_only": True,
            "sent": False,
            "version": REAL_POSITION_MANAGEMENT_HARDENING_VERSION,
        }
    except Exception as exc:
        return {
            "ok": False,
            "status": "HISTORICAL_ORDER_SNAPSHOT_ERROR",
            "order_id": str(order_id),
            **_managed_exception_details(exc),
            "read_only": True,
            "sent": False,
            "version": REAL_POSITION_MANAGEMENT_HARDENING_VERSION,
        }


FALCON_DISASTER_STOP_FAILURE_FORENSICS_V1_VERSION = "2026-07-19-FALCON-DISASTER-STOP-FAILURE-FORENSICS-V1"


def _dsff_v1_first(payload, info, *keys):
    for key in keys:
        value = payload.get(key) if isinstance(payload, dict) else None
        if value in (None, "") and isinstance(info, dict):
            value = info.get(key)
        if value not in (None, ""):
            return value
    return None


def _dsff_v1_safe_text(value, max_length=500):
    if value in (None, ""):
        return None
    text = str(value).replace("\r", " ").replace("\n", " ").strip()
    lowered = text.lower()
    looks_like_absolute_path = bool(
        text.startswith(("/", "\\"))
        or (len(text) >= 3 and text[1] == ":" and text[2] in {"/", "\\"})
    )
    if looks_like_absolute_path or any(token in lowered for token in (
        "api_key", "apikey", "apisecret", "signature=", "x-bx-apikey",
        "authorization:", "authorization=", "bearer ", "secret=", "secret:",
        "token=", "token:", "access_token", "cookie:",
        "c:\\", "c:/", "/data/", "/home/", "/opt/", "/var/",
    )):
        return "REDACTED_SENSITIVE_VALUE"
    return text[:max(1, int(max_length))]


def _dsff_v1_safe_scalar(value, max_length=500):
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, (dict, list, tuple, set)):
        return None
    return _dsff_v1_safe_text(value, max_length=max_length)


def _dsff_v1_epoch(value):
    if value in (None, ""):
        return None
    try:
        number = float(value)
        return number / 1000.0 if number > 10_000_000_000 else number
    except (TypeError, ValueError):
        pass
    text = str(value).strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except (TypeError, ValueError):
        return None


def _dsff_v1_list_from_response(payload, limit=1000):
    """Extract bounded order/fill rows, including BingX's raw ``fill_orders`` key."""
    limit = max(1, min(int(limit or 1000), 1000))
    if isinstance(payload, list):
        return [item for item in payload[:limit] if isinstance(item, dict)]
    if not isinstance(payload, dict):
        return []
    for key in (
        "data", "orders", "order", "fill_orders", "fills", "trades",
        "items", "list", "records",
    ):
        value = payload.get(key)
        if isinstance(value, list):
            return [item for item in value[:limit] if isinstance(item, dict)]
        if isinstance(value, dict):
            nested = _dsff_v1_list_from_response(value, limit=limit)
            if nested:
                return nested
            if key == "order":
                return [value]
    # Some private GET aliases return the order directly under ``data`` rather
    # than under an additional ``order`` collection.  Accept only objects with
    # a factual order identity; never project an arbitrary response envelope.
    if any(payload.get(key) not in (None, "") for key in (
        "orderId", "orderID", "order_id", "id", "clientOrderId",
    )):
        return [payload]
    return []


def _dsff_v1_call_raw(method_names, params):
    """Call only explicitly supplied private GET readers and expose no response body."""
    send_state = {
        "phase": "PRE_SEND_SETUP",
        "send_attempted": False,
        "create_returned": False,
    }
    ex = exchange()
    rows = []
    attempts = []
    ccxt_pacing_enabled = bool(getattr(ex, "enableRateLimit", False))
    selected = next(
        (
            (method_name, getattr(ex, method_name, None))
            for method_name in method_names
            if callable(getattr(ex, method_name, None))
        ),
        None,
    )
    if selected is None:
        return rows, attempts
    method_name, method = selected
    try:
        response = method(dict(params or {}))
        response_limit = max(1, min(int((params or {}).get("limit") or 300), 1000))
        response_containers = [response]
        if isinstance(response, dict) and isinstance(response.get("data"), dict):
            response_containers.append(response.get("data"))
        response_code = None
        for container in response_containers:
            if not isinstance(container, dict):
                continue
            for key in ("code", "errorCode", "retCode"):
                if container.get(key) not in (None, ""):
                    response_code = container.get(key)
                    break
            if response_code not in (None, ""):
                break
        code_text = str(response_code or "0").strip().upper()
        response_code_ok = code_text in {"0", "000000", "SUCCESS", "OK"}
        if not response_code_ok:
            attempts.append({
                "method": method_name,
                "ok": False,
                "error_type": "RAW_RESPONSE_CODE_NON_ZERO",
                "response_code": _dsff_v1_safe_text(response_code, max_length=40),
                "rate_limit_pacing_applied": ccxt_pacing_enabled,
            })
            return rows, attempts

        extracted = _dsff_v1_list_from_response(response, limit=response_limit)
        rows.extend(extracted[:response_limit])
        has_more = False
        cursor_present = False
        total_count = None
        for container in response_containers:
            if not isinstance(container, dict):
                continue
            has_more = bool(has_more or container.get("hasMore") is True or container.get("has_more") is True)
            cursor_present = bool(cursor_present or any(
                container.get(key) not in (None, "")
                for key in ("nextPageCursor", "nextCursor", "cursor", "nextPageToken")
            ))
            for key in ("total", "totalCount", "total_count"):
                try:
                    if container.get(key) not in (None, ""):
                        total_count = int(container.get(key))
                        break
                except (TypeError, ValueError):
                    continue
        attempts.append({
            "method": method_name,
            "ok": True,
            "count": len(extracted),
            "has_more": has_more,
            "cursor_present": cursor_present,
            "total_count": total_count,
            "pagination_incomplete": bool(
                has_more or cursor_present
                or (total_count is not None and total_count > len(extracted))
            ),
            "rate_limit_pacing_applied": ccxt_pacing_enabled,
        })
    except Exception as exc:
        # Aliases name the same physical endpoint.  A failed request is never
        # retried through another alias because that would duplicate the
        # private call while making telemetry look like a harmless fallback.
        attempts.append({
            "method": method_name,
            "ok": False,
            "error_type": type(exc).__name__,
            "rate_limit_pacing_applied": ccxt_pacing_enabled,
        })
    return rows[:max(1, min(int((params or {}).get("limit") or 300), 1000))], attempts


def _dsff_v1_normalize_order(order, source, requested_order_id=None, record_kind="order"):
    """Project only safe terminal/trigger evidence from a broker reader response."""
    payload = order if isinstance(order, dict) else {}
    info = payload.get("info") if isinstance(payload.get("info"), dict) else {}
    is_trade = str(record_kind or "order").lower().strip() == "trade"
    # A trade/fill ``id`` identifies the fill, not the parent order.  Accept it
    # as an order identity only for order snapshots; fill records must carry a
    # factual orderId/order field before their own id can be projected.
    order_id = _dsff_v1_first(
        payload,
        info,
        *(("orderId", "orderID", "order_id", "order") if is_trade
          else ("orderId", "orderID", "order_id", "order", "id")),
    )

    def first_with_source(keys):
        for key in keys:
            for container_name, container in (("payload", payload), ("info", info)):
                value = container.get(key) if isinstance(container, dict) else None
                if value not in (None, ""):
                    return value, f"{container_name}.{key}"
        return None, None

    def unit_for(quantity_source):
        key = str(quantity_source or "").split(".")[-1]
        source_name = str(source or "").lower()
        if "all_fill_orders" in source_name or key == "volume":
            return "COIN"
        if "swap_v2.trade.order" in source_name or "swap_v2.trade.all_orders" in source_name:
            return "COIN"
        if key in {"amount", "filled", "remaining"}:
            return "CCXT_BASE_OR_CONTRACT"
        return "UNKNOWN"

    requested_keys = (
        ("requestedQty", "requestedSize", "requestedAmount")
        if is_trade
        else ("origQty", "orderQty", "quantity", "qty", "size", "amount")
    )
    executed_keys = (
        "executedQty", "filledQty", "executedQuantity", "dealSize", "filled",
        *(("volume", "qty", "quantity", "size", "amount") if is_trade else ()),
    )
    requested_raw, requested_quantity_source = first_with_source(requested_keys)
    executed_raw, executed_quantity_source = first_with_source(executed_keys)
    remaining_raw, remaining_quantity_source = first_with_source(("remaining", "remainingQty", "leftQty"))
    requested_quantity = _cq_patch_safe_float(requested_raw, None)
    executed_quantity = _cq_patch_safe_float(executed_raw, None)
    remaining_quantity = _cq_patch_safe_float(remaining_raw, None)
    requested_quantity_unit = unit_for(requested_quantity_source)
    executed_quantity_unit = unit_for(executed_quantity_source)
    remaining_quantity_unit = unit_for(remaining_quantity_source)
    quantity_units_compatible = bool(
        requested_quantity is not None
        and executed_quantity is not None
        and requested_quantity_unit != "UNKNOWN"
        and requested_quantity_unit == executed_quantity_unit
    )
    if remaining_quantity is None and quantity_units_compatible:
        remaining_quantity = max(0.0, requested_quantity - executed_quantity)
        remaining_quantity_source = "derived.requested_minus_executed"
        remaining_quantity_unit = requested_quantity_unit
    primary_quantity_source = executed_quantity_source if executed_quantity is not None else requested_quantity_source
    primary_quantity_unit = executed_quantity_unit if executed_quantity is not None else requested_quantity_unit
    raw_status = _dsff_v1_first(
        {}, info, "status", "orderStatus", "triggerStatus", "state",
    ) or payload.get("status")
    unified_status = payload.get("status")
    failure_reason = _dsff_v1_safe_text(_dsff_v1_first(
        payload,
        info,
        "failureReason",
        "failReason",
        "rejectReason",
        "errorMessage",
        "errorMsg",
        "reason",
        "msg",
        "message",
    ))
    failure_code = _dsff_v1_safe_text(_dsff_v1_first(
        payload, info, "failureCode", "failCode", "rejectCode", "errorCode", "code",
    ), max_length=120)
    raw_requested_order_id = _dsff_v1_first(
        payload, info, "requestedOrderId", "requestedOrderID", "requested_order_id",
    )
    fill_id = _dsff_v1_first(
        payload, info, "tradeId", "tradeID", "trade_id", "fillId", "fillID", "fill_id",
    )
    if is_trade and order_id not in (None, "") and fill_id in (None, ""):
        fill_id = _dsff_v1_first(payload, info, "id")
    fill_time = _dsff_v1_safe_scalar(_dsff_v1_first(
        payload, info, "tradeTime", "fillTime", "filledTime", "executedTime", "timestamp", "time", "datetime",
    )) if is_trade else None
    fill_quantity = executed_quantity if is_trade else None
    fill_price = _cq_patch_safe_float(_dsff_v1_first(
        payload, info, "fillPrice", "price", "avgPrice", "averagePrice", "average",
    ), None) if is_trade else None
    fill_fee = _cq_patch_safe_float(_dsff_v1_first(
        payload, info, "fee", "commission", "fillFee", "tradingFee",
    ), None) if is_trade else None
    fill_realized_pnl = _cq_patch_safe_float(_dsff_v1_first(
        payload, info, "realizedPnl", "realizedPNL", "realizedProfit", "pnl",
    ), None) if is_trade else None
    return {
        "source": str(source or "broker_read_only")[:120],
        "record_kind": "trade" if is_trade else "order",
        "order_id": str(order_id) if order_id not in (None, "") else None,
        "requested_order_id": _dsff_v1_safe_text(
            requested_order_id if requested_order_id not in (None, "") else raw_requested_order_id,
            max_length=128,
        ),
        "client_order_id": _dsff_v1_safe_text(_dsff_v1_first(
            payload, info, "clientOrderId", "clientOrderID", "client_order_id", "clientOid",
        ), max_length=128),
        "parent_order_id": _dsff_v1_safe_text(_dsff_v1_first(
            payload, info, "parentOrderId", "parentOrderID", "parent_order_id", "sourceOrderId",
        ), max_length=128),
        "plan_order_id": _dsff_v1_safe_text(_dsff_v1_first(
            payload, info, "planOrderId", "planOrderID", "plan_order_id",
        ), max_length=128),
        "trigger_order_id": _dsff_v1_safe_text(_dsff_v1_first(
            payload, info, "triggerOrderId", "triggerOrderID", "trigger_order_id",
        ), max_length=128),
        "derived_order_id": _dsff_v1_safe_text(_dsff_v1_first(
            payload, info, "derivedOrderId", "childOrderId", "executeOrderId", "executeOrderID",
        ), max_length=128),
        "symbol": _dsff_v1_safe_text(_dsff_v1_first(payload, info, "symbol", "contract", "instrument"), max_length=64),
        "side": _dsff_v1_safe_text(_dsff_v1_first(payload, info, "side", "orderSide"), max_length=16),
        "position_side": _dsff_v1_safe_text(_dsff_v1_first(
            payload, info, "positionSide", "position_side", "posSide",
        ), max_length=16),
        "type": _dsff_v1_safe_text(_dsff_v1_first(payload, info, "type"), max_length=64),
        "plan_type": _dsff_v1_safe_text(_dsff_v1_first(payload, info, "planType"), max_length=64),
        "order_type": _dsff_v1_safe_text(_dsff_v1_first(payload, info, "orderType"), max_length=64),
        "trigger_order_type": _dsff_v1_safe_text(_dsff_v1_first(payload, info, "triggerOrderType"), max_length=64),
        "trigger_type": _dsff_v1_safe_text(_dsff_v1_first(payload, info, "triggerType"), max_length=64),
        "working_type": _dsff_v1_safe_text(_dsff_v1_first(payload, info, "workingType", "triggerPriceType"), max_length=64),
        "status": _dsff_v1_safe_text(unified_status, max_length=64),
        "raw_status": _dsff_v1_safe_text(raw_status, max_length=64),
        "plan_status": _dsff_v1_safe_text(_dsff_v1_first(payload, info, "planStatus"), max_length=64),
        "execute_status": _dsff_v1_safe_text(_dsff_v1_first(payload, info, "executeStatus"), max_length=64),
        "failure_status": _dsff_v1_safe_text(_dsff_v1_first(payload, info, "failureStatus", "failStatus"), max_length=64),
        "failure_code": failure_code,
        "failure_reason": failure_reason,
        "trigger_price": _cq_patch_safe_float(_dsff_v1_first(
            payload, info, "triggerPrice", "stopPrice", "stopLossPrice",
        ), None),
        "stop_price": _cq_patch_safe_float(_dsff_v1_first(
            payload, info, "stopPrice", "stopLossPrice", "triggerPrice",
        ), None),
        "requested_quantity": requested_quantity,
        "executed_quantity": executed_quantity,
        "remaining_quantity": remaining_quantity,
        "quantity_unit": primary_quantity_unit,
        "quantity_source": primary_quantity_source,
        "requested_quantity_unit": requested_quantity_unit,
        "requested_quantity_source": requested_quantity_source,
        "executed_quantity_unit": executed_quantity_unit,
        "executed_quantity_source": executed_quantity_source,
        "fill_id": _dsff_v1_safe_text(fill_id, max_length=128) if is_trade else None,
        "fill_time": fill_time,
        "fill_quantity": fill_quantity,
        "fill_quantity_unit": executed_quantity_unit if is_trade else None,
        "fill_quantity_source": executed_quantity_source if is_trade else None,
        "fill_price": fill_price,
        "fill_fee": fill_fee,
        "fill_realized_pnl": fill_realized_pnl,
        "remaining_quantity_unit": remaining_quantity_unit,
        "remaining_quantity_source": remaining_quantity_source,
        "quantity_units_compatible": quantity_units_compatible,
        "average_fill_price": _cq_patch_safe_float(_dsff_v1_first(
            payload, info, "avgPrice", "averagePrice", "fillPrice", "average", "price",
        ), None),
        "close_position": _dsff_v1_safe_scalar(_dsff_v1_first(payload, info, "closePosition", "close_position", "closeAll")),
        "reduce_only": _dsff_v1_safe_scalar(_dsff_v1_first(payload, info, "reduceOnly", "reduce_only")),
        "created_at": _dsff_v1_safe_scalar(_dsff_v1_first(
            payload, info, "datetime", "createTime", "createdTime", "created_at", "time",
        )),
        "triggered_at": _dsff_v1_safe_scalar(_dsff_v1_first(payload, info, "triggerTime", "triggeredTime", "triggered_at")),
        "failed_at": _dsff_v1_safe_scalar(_dsff_v1_first(payload, info, "failTime", "failedTime", "failed_at")),
        "canceled_at": _dsff_v1_safe_scalar(_dsff_v1_first(
            payload, info, "cancelTime", "canceledTime", "cancelledTime", "canceled_at",
        )),
        "updated_at": _dsff_v1_safe_scalar(_dsff_v1_first(
            payload, info, "lastUpdateTimestamp", "updateTime", "updatedTime", "filledTime", "timestamp", "time",
        )),
        "raw_payload_exposed": False,
    }


def _dsff_v1_related_to_stop(record, stop_order_id):
    """Describe stop identity without silently collapsing plan and child IDs."""
    if not isinstance(record, dict) or not stop_order_id:
        return {
            "related": False,
            "conflict": False,
            "matched_fields": [],
            "conflicting_fields": [],
            "role": "UNRELATED",
        }
    wanted = str(stop_order_id)
    identity_fields = (
        "order_id", "requested_order_id", "plan_order_id",
        "trigger_order_id", "parent_order_id",
    )
    matched_fields = [
        field for field in identity_fields
        if str(record.get(field) or "") == wanted
    ]
    # ``trigger_order_id`` may legitimately point from the plan order to a
    # different child execution.  It is a match when equal to the stop ID, but
    # a different trigger ID is not by itself an identity conflict.  A
    # conflicting requested/plan identity remains fail-closed.
    order_id = str(record.get("order_id") or "")
    requested_value = str(record.get("requested_order_id") or "")
    plan_value = str(record.get("plan_order_id") or "")
    conflicting_fields = []
    if matched_fields:
        # Querying an already-discovered child by its own ID is consistent
        # with plan_order_id=stop.  It becomes conflicting only when the
        # requested ID differs from both the stop and the returned order.
        if requested_value and requested_value != wanted and requested_value != order_id:
            conflicting_fields.append("requested_order_id")
        if plan_value and plan_value != wanted:
            conflicting_fields.append("plan_order_id")
    conflict = bool(matched_fields and conflicting_fields)
    if conflict:
        role = "IDENTITY_CONFLICT"
    elif order_id == wanted:
        role = "STOP_ORDER"
    elif any(field in matched_fields for field in (
        "plan_order_id", "trigger_order_id", "parent_order_id",
    )):
        role = "DERIVED_ORDER"
    elif "requested_order_id" in matched_fields:
        # The exact lookup requested the plan ID but returned a different ID
        # without any factual parent/plan/trigger linkage.  Preserve this as
        # ambiguous evidence; never promote it to either plan or child.
        role = "REQUESTED_STOP_RESPONSE_ID_DIFFERENT"
    else:
        role = "UNRELATED"
    return {
        "related": bool(matched_fields),
        "conflict": conflict,
        "matched_fields": matched_fields,
        "conflicting_fields": conflicting_fields,
        "role": role,
    }


def disaster_stop_failure_forensics_read_only(
    symbol,
    side=None,
    stop_order_id=None,
    entry_order_id=None,
    manual_close_order_id=None,
    client_order_id=None,
    failure_timestamp=None,
    manual_close_timestamp=None,
    limit=1000,
):
    """Read bounded order/fill evidence without creating, cancelling or closing anything.

    Private readers are deliberately ordered: exact raw orders, one bounded
    ``allOrders`` call, exact derived orders, exact ``allFillOrders`` calls,
    CCXT fallbacks only for insufficient raw sources, and finally position
    exposure.  The shared CCXT instance provides ``enableRateLimit`` pacing.
    """
    sym = normalize_symbol(symbol)
    api_symbol = bingx_api_symbol(sym)
    limit = max(20, min(int(limit or 1000), 1000))
    reported_anchor_timestamp = failure_timestamp or manual_close_timestamp
    reported_anchor_epoch = _dsff_v1_epoch(reported_anchor_timestamp)
    factual_anchor_timestamp = None
    factual_anchor_epoch = None
    history_window_basis = "UNAVAILABLE"
    history_window_anchor_conflict = False
    history_window_complete = False
    since_ms = None
    end_ms = None
    reader_calls_attempted = []
    reader_calls_completed = []
    reader_calls_skipped_as_redundant = []
    reader_errors = []
    identity_filters = []
    normalized = []
    rate_limit_pacing_applied = False
    raw_reader_metadata = {}

    def compact_symbol(value):
        return str(value or "").upper().replace("/", "").replace("-", "").replace(":USDT", "").strip()

    expected_symbol = compact_symbol(sym)

    def add_order(value, source, requested_id=None, record_kind="order", exact_fill_id=None):
        if not isinstance(value, dict):
            return None
        row = _dsff_v1_normalize_order(
            value,
            source,
            requested_order_id=requested_id,
            record_kind=record_kind,
        )
        row_symbol = compact_symbol(row.get("symbol"))
        if row_symbol and expected_symbol and row_symbol != expected_symbol:
            identity_filters.append({
                "source": str(source or "reader")[:120],
                "reason": "SYMBOL_MISMATCH_FILTERED",
            })
            return None
        if exact_fill_id and str(row.get("order_id") or "") != str(exact_fill_id):
            identity_filters.append({
                "source": str(source or "reader")[:120],
                "reason": "ORDER_ID_MISMATCH_FILTERED",
            })
            return None
        normalized.append(row)
        return row

    def raw_read(label, method_names, params):
        nonlocal rate_limit_pacing_applied
        try:
            rows, attempts = _dsff_v1_call_raw(method_names, params)
        except Exception as exc:
            reader_errors.append({"source": label[:120], "error_type": type(exc).__name__})
            return [], False
        raw_reader_metadata[label] = [dict(item) for item in attempts if isinstance(item, dict)]
        if not attempts:
            reader_errors.append({"source": label[:120], "error_type": "RAW_GET_ALIAS_UNAVAILABLE"})
            return [], False
        successful = False
        for attempt in attempts:
            method = str(attempt.get("method") or "private_get")[:120]
            call_label = f"{label}:{method}"[:240]
            reader_calls_attempted.append(call_label)
            rate_limit_pacing_applied = bool(
                rate_limit_pacing_applied or attempt.get("rate_limit_pacing_applied")
            )
            if attempt.get("ok"):
                successful = True
                reader_calls_completed.append(call_label)
            else:
                error_record = {
                    "source": call_label,
                    "error_type": str(attempt.get("error_type") or "READER_ERROR")[:120],
                }
                if attempt.get("response_code") not in (None, ""):
                    error_record["response_code"] = _dsff_v1_safe_text(
                        attempt.get("response_code"), max_length=40
                    )
                reader_errors.append(error_record)
        return rows, successful

    def direct_ccxt_read(label, method_names, method_args):
        """Invoke exactly one public CCXT reader and account for that call."""
        nonlocal rate_limit_pacing_applied
        try:
            ex = exchange()
        except Exception as exc:
            reader_errors.append({"source": label[:120], "error_type": type(exc).__name__})
            return None, False
        selected = next(
            (
                (method_name, getattr(ex, method_name, None))
                for method_name in method_names
                if callable(getattr(ex, method_name, None))
            ),
            None,
        )
        if selected is None:
            reader_errors.append({"source": label[:120], "error_type": "CCXT_READER_UNAVAILABLE"})
            return None, False
        method_name, method = selected
        call_label = f"{label}:{method_name}"[:240]
        reader_calls_attempted.append(call_label)
        rate_limit_pacing_applied = bool(
            rate_limit_pacing_applied or getattr(ex, "enableRateLimit", False)
        )
        try:
            result = method(*tuple(method_args or ()))
            reader_calls_completed.append(call_label)
            return result, True
        except Exception as exc:
            reader_errors.append({"source": call_label, "error_type": type(exc).__name__})
            return None, False

    known_order_requests = []
    for role, order_id in (
        ("stop", stop_order_id),
        ("entry", entry_order_id),
        ("manual_close", manual_close_order_id),
    ):
        clean_id = str(order_id or "").strip()
        if clean_id:
            known_order_requests.append((role, clean_id))

    exact_raw_sufficient = {}
    exact_order_ids_seen = set()
    for role, order_id in known_order_requests:
        if order_id in exact_order_ids_seen:
            reader_calls_skipped_as_redundant.append(f"exact_raw_order:{role}:duplicate_order_id")
            continue
        exact_order_ids_seen.add(order_id)
        rows, successful = raw_read(
            f"exact_raw_order:{role}",
            ["swapV2PrivateGetTradeOrder", "swap_v2_private_get_trade_order"],
            {"symbol": api_symbol, "orderId": order_id},
        )
        added = [
            add_order(
                item,
                f"bingx.swap_v2.trade.order.{role}",
                requested_id=order_id,
            )
            for item in rows
        ]
        exact_raw_sufficient[order_id] = bool(successful and any(added))

    # The exact stop reader is the authoritative source for the historical
    # anchor.  If the raw alias did not return a usable row, try one bounded
    # exact CCXT lookup before considering any time-window reader.
    wanted_stop = str(stop_order_id or "").strip()
    if wanted_stop and not exact_raw_sufficient.get(wanted_stop):
        payload, successful = direct_ccxt_read(
            "ccxt_fetch_order:stop_anchor",
            ("fetch_order",),
            (wanted_stop, sym),
        )
        if successful:
            added = add_order(
                payload,
                "bingx.ccxt.fetch_order.stop_anchor",
                requested_id=wanted_stop,
            )
            exact_raw_sufficient[wanted_stop] = bool(added)

    exact_stop_rows = [
        row for row in normalized
        if wanted_stop and str(row.get("order_id") or "").strip() == wanted_stop
    ]
    for field in ("failed_at", "canceled_at", "triggered_at", "updated_at", "created_at"):
        for row in exact_stop_rows:
            value = row.get(field)
            epoch = _dsff_v1_epoch(value)
            if epoch is not None:
                factual_anchor_timestamp = value
                factual_anchor_epoch = epoch
                break
        if factual_anchor_epoch is not None:
            break
    if factual_anchor_epoch is not None:
        anchor = factual_anchor_epoch
        history_window_basis = "FACTUAL_STOP_ORDER_TIMESTAMP"
    elif reported_anchor_epoch is not None:
        anchor = reported_anchor_epoch
        history_window_basis = "REPORTED_OPERATOR_TIMESTAMP"
    else:
        anchor = None
    history_window_anchor_conflict = bool(
        factual_anchor_epoch is not None
        and reported_anchor_epoch is not None
        and abs(factual_anchor_epoch - reported_anchor_epoch) > 1.0
    )
    if anchor is not None:
        since_ms = int(max(0.0, anchor - 86_400.0) * 1000)
        end_ms = int((anchor + 86_400.0) * 1000)
        history_window_complete = True
    else:
        reader_errors.append({
            "source": "history_window",
            "error_type": "HISTORY_WINDOW_ANCHOR_UNAVAILABLE",
        })

    all_orders_requested_limit = limit
    if history_window_complete:
        raw_orders, all_orders_successful = raw_read(
            "bounded_raw_all_orders",
            ["swapV2PrivateGetTradeAllOrders", "swap_v2_private_get_trade_all_orders"],
            {
                "symbol": api_symbol,
                "limit": all_orders_requested_limit,
                "startTime": since_ms,
                "endTime": end_ms,
            },
        )
    else:
        raw_orders, all_orders_successful = [], False
        reader_calls_skipped_as_redundant.append(
            "bounded_raw_all_orders:history_window_unavailable"
        )
    all_orders_returned_count = len(raw_orders)
    all_orders_saturated = bool(
        history_window_complete
        and all_orders_returned_count >= all_orders_requested_limit
    )
    all_orders_pagination_incomplete = any(
        item.get("pagination_incomplete") is True
        for item in raw_reader_metadata.get("bounded_raw_all_orders", [])
    )
    if all_orders_saturated:
        reader_errors.append({
            "source": "bounded_raw_all_orders",
            "error_type": "ALL_ORDERS_RESULT_SATURATED",
        })
        all_orders_successful = False
    if all_orders_pagination_incomplete:
        reader_errors.append({
            "source": "bounded_raw_all_orders",
            "error_type": "ALL_ORDERS_PAGINATION_INCOMPLETE",
        })
        all_orders_successful = False
    all_order_rows = []
    for item in raw_orders:
        row = add_order(item, "bingx.swap_v2.trade.all_orders")
        if row is not None:
            all_order_rows.append(row)

    def exact_detail_is_sufficient(row, order_id):
        return bool(
            isinstance(row, dict)
            and str(row.get("order_id") or "") == str(order_id or "")
            and any(row.get(field) not in (None, "") for field in (
                "status", "raw_status", "plan_status", "execute_status",
                "requested_quantity", "executed_quantity", "created_at", "updated_at",
            ))
        )

    for _role, known_id in known_order_requests:
        if any(exact_detail_is_sufficient(row, known_id) for row in all_order_rows):
            exact_raw_sufficient[known_id] = True

    def collect_derived_ids():
        found = []
        seen_ids = set()
        for row in normalized:
            relation = _dsff_v1_related_to_stop(row, wanted_stop)
            if relation.get("conflict"):
                continue
            row_id = str(row.get("order_id") or "").strip()
            if row_id == wanted_stop:
                candidates = (row.get("derived_order_id"), row.get("trigger_order_id"))
            elif (
                str(row.get("parent_order_id") or "") == wanted_stop
                or str(row.get("plan_order_id") or "") == wanted_stop
                or str(row.get("trigger_order_id") or "") == wanted_stop
            ):
                candidates = (row_id,)
            else:
                candidates = ()
            for candidate in candidates:
                clean = str(candidate or "").strip()
                if clean and clean != wanted_stop and clean not in seen_ids:
                    seen_ids.add(clean)
                    found.append(clean)
        return found

    derived_order_ids = collect_derived_ids()
    for derived_id in derived_order_ids:
        if any(exact_detail_is_sufficient(row, derived_id) for row in all_order_rows):
            exact_raw_sufficient[derived_id] = True
        if derived_id in exact_order_ids_seen:
            reader_calls_skipped_as_redundant.append("exact_raw_order:derived:duplicate_order_id")
            continue
        exact_order_ids_seen.add(derived_id)
        rows, successful = raw_read(
            "exact_raw_order:derived",
            ["swapV2PrivateGetTradeOrder", "swap_v2_private_get_trade_order"],
            {"symbol": api_symbol, "orderId": derived_id},
        )
        added = [
            add_order(
                item,
                "bingx.swap_v2.trade.order.derived",
                requested_id=derived_id,
            )
            for item in rows
        ]
        exact_raw_sufficient[derived_id] = bool(
            exact_raw_sufficient.get(derived_id) or (successful and any(added))
        )

    # A derived detail may expose a factual child ID not present in allOrders.
    for derived_id in collect_derived_ids():
        if derived_id not in derived_order_ids:
            derived_order_ids.append(derived_id)

    fill_order_ids = []
    fill_ids_seen = set()
    for order_id in [
        str(stop_order_id or "").strip(),
        str(manual_close_order_id or "").strip(),
        str(entry_order_id or "").strip(),
        *derived_order_ids,
    ]:
        if not order_id:
            continue
        if order_id in fill_ids_seen:
            reader_calls_skipped_as_redundant.append("exact_raw_fill:duplicate_order_id")
            continue
        fill_ids_seen.add(order_id)
        fill_order_ids.append(order_id)

    exact_fill_sources_sufficient = True
    if not fill_order_ids:
        reader_calls_skipped_as_redundant.append("all_fill_orders_without_order_id:security_skip")
        exact_fill_sources_sufficient = False
    if fill_order_ids and not history_window_complete:
        reader_calls_skipped_as_redundant.append(
            "all_fill_orders:history_window_unavailable"
        )
        exact_fill_sources_sufficient = False
    for order_id in (fill_order_ids if history_window_complete else []):
        rows, successful = raw_read(
            "exact_raw_fill",
            [
                "swapV2PrivateGetTradeAllFillOrders",
                "swap_v2_private_get_trade_all_fill_orders",
                "swapV2PrivateGetTradeAllfillorders",
            ],
            {
                "tradingUnit": "COIN",
                "startTs": since_ms,
                "endTs": end_ms,
                "orderId": order_id,
            },
        )
        exact_fill_sources_sufficient = bool(exact_fill_sources_sufficient and successful)
        for item in rows:
            add_order(
                item,
                "bingx.swap_v2.trade.all_fill_orders",
                requested_id=order_id,
                record_kind="trade",
                exact_fill_id=order_id,
            )

    # Raw exact detail is preferred.  Fallbacks call one public CCXT method
    # directly; the legacy fetch_order_by_id helper is intentionally not used
    # because it fans out to fetch_order, another raw order request and three
    # recent-order readers internally.
    fallback_order_requests = list(known_order_requests)
    fallback_order_requests.extend(("derived", item) for item in derived_order_ids)
    fallback_seen = set()
    for role, order_id in fallback_order_requests:
        if order_id in fallback_seen:
            reader_calls_skipped_as_redundant.append(f"ccxt_fetch_order:{role}:duplicate_order_id")
            continue
        fallback_seen.add(order_id)
        if exact_raw_sufficient.get(order_id):
            reader_calls_skipped_as_redundant.append(f"ccxt_fetch_order:{role}:raw_source_sufficient")
            continue
        payload, successful = direct_ccxt_read(
            f"ccxt_fetch_order:{role}",
            ("fetch_order",),
            (order_id, sym),
        )
        if successful:
            add_order(
                payload,
                f"bingx.ccxt.fetch_order.{role}",
                requested_id=order_id,
            )

    if all_orders_successful:
        reader_calls_skipped_as_redundant.append("fetch_recent_orders:raw_all_orders_sufficient")
    elif history_window_complete:
        recent_orders, successful = direct_ccxt_read(
            "ccxt_orders_fallback",
            ("fetch_orders", "fetch_closed_orders", "fetch_open_orders"),
            (sym, since_ms, limit),
        )
        if successful:
            for item in recent_orders or []:
                add_order(item, "bingx.ccxt.orders_fallback")
    else:
        reader_calls_skipped_as_redundant.append(
            "ccxt_orders_fallback:history_window_unavailable"
        )

    if client_order_id and not entry_order_id:
        client_match_found = any(
            str(row.get("client_order_id") or "") == str(client_order_id)
            for row in normalized
        )
        reader_calls_skipped_as_redundant.append(
            "entry_client:bounded_order_source_match"
            if client_match_found
            else "entry_client:no_match_no_additional_reader"
        )

    if fill_order_ids and exact_fill_sources_sufficient:
        reader_calls_skipped_as_redundant.append("ccxt_fetch_my_trades:raw_exact_fills_sufficient")
    elif fill_order_ids and history_window_complete:
        recent_trades, successful = direct_ccxt_read(
            "ccxt_fetch_my_trades",
            ("fetch_my_trades",),
            (sym, since_ms, limit),
        )
        if successful:
            for item in recent_trades or []:
                row = _dsff_v1_normalize_order(item, "bingx.fetch_my_trades", record_kind="trade")
                if str(row.get("order_id") or "") in fill_ids_seen:
                    add_order(item, "bingx.fetch_my_trades", record_kind="trade")
                else:
                    identity_filters.append({
                        "source": "bingx.fetch_my_trades",
                        "reason": "ORDER_ID_MISMATCH_FILTERED",
                    })
    elif fill_order_ids:
        reader_calls_skipped_as_redundant.append(
            "ccxt_fetch_my_trades:history_window_unavailable"
        )

    position = None
    if sym and side:
        position_rows, successful = direct_ccxt_read(
            "ccxt_fetch_positions",
            ("fetch_positions",),
            ([sym],),
        )
        if successful:
            wanted_side = str(side or "").upper().strip()
            wanted_side = "LONG" if wanted_side in {"BUY", "LONG"} else "SHORT"
            matched_count = 0
            total_amount = 0.0
            for item in position_rows or []:
                if not isinstance(item, dict):
                    continue
                info = item.get("info") if isinstance(item.get("info"), dict) else {}
                row_symbol = _dsff_v1_first(item, info, "symbol", "contract")
                if row_symbol and compact_symbol(row_symbol) != expected_symbol:
                    continue
                row_side = str(_dsff_v1_first(
                    item, info, "positionSide", "position_side", "side", "posSide",
                ) or "").upper().strip()
                row_side = "LONG" if row_side in {"BUY", "LONG"} else ("SHORT" if row_side in {"SELL", "SHORT"} else "")
                if row_side and row_side != wanted_side:
                    continue
                amount = _cq_patch_safe_float(_dsff_v1_first(
                    item, info, "contracts", "positionAmt", "positionAmount", "amount", "availableAmt",
                ), 0.0)
                amount = abs(float(amount or 0.0))
                if amount <= 0:
                    continue
                matched_count += 1
                total_amount += amount
            position = {
                "ok": True,
                "status": "POSITION_CLOSED" if total_amount <= 0 else "POSITION_MATCHED",
                "symbol": sym,
                "side": wanted_side,
                "amount": total_amount,
                "position_closed": total_amount <= 0,
                "matched_count": matched_count,
                "read_only": True,
                "sent": False,
                "ownership_safe": False,
                "ownership_basis": "SYMBOL_SIDE_EXPOSURE_ONLY",
            }

    # Fallback evidence can reveal a relationship omitted by the raw source
    # (for example, a triggerOrderId retained only in the unified payload).
    # Recompute the bounded identity set for classification, but do not launch
    # a second reader cascade.
    for derived_id in collect_derived_ids():
        if derived_id not in derived_order_ids:
            derived_order_ids.append(derived_id)

    deduplicated = []
    seen = set()
    for row in normalized:
        key = (
            row.get("source"), row.get("order_id"), row.get("requested_order_id"),
            row.get("plan_order_id"), row.get("raw_status"), row.get("status"),
            row.get("fill_id"), row.get("fill_time"), row.get("executed_quantity"),
            row.get("updated_at"),
        )
        if key in seen:
            continue
        seen.add(key)
        deduplicated.append(row)

    def with_relation(row, relation):
        projected = dict(row)
        projected["stop_identity_related"] = bool(relation.get("related"))
        projected["stop_identity_conflict"] = bool(relation.get("conflict"))
        projected["stop_identity_matched_fields"] = list(relation.get("matched_fields") or [])
        projected["stop_identity_conflicting_fields"] = list(relation.get("conflicting_fields") or [])
        projected["stop_identity_role"] = relation.get("role")
        return projected

    stop_rows = []
    derived_rows = []
    identity_conflicts = []
    identity_ambiguous = []
    derived_id_set = set(derived_order_ids)
    for row in deduplicated:
        relation = _dsff_v1_related_to_stop(row, wanted_stop)
        row_id = str(row.get("order_id") or "")
        role_collision = (
            relation.get("role") == "DERIVED_ORDER"
            and row_id != wanted_stop
            and (
                (manual_close_order_id and row_id == str(manual_close_order_id))
                or (entry_order_id and row_id == str(entry_order_id))
            )
        )
        if role_collision:
            relation = dict(relation)
            relation["conflict"] = True
            relation["role"] = "IDENTITY_CONFLICT"
            relation["conflicting_fields"] = list(relation.get("conflicting_fields") or []) + [
                "manual_close_order_id"
                if manual_close_order_id and row_id == str(manual_close_order_id)
                else "entry_order_id"
            ]
        if relation.get("conflict"):
            identity_conflicts.append(with_relation(row, relation))
            # Conflicting identity is preserved only as diagnostic evidence.
            # It must never become a factual plan/child row or drive outcome.
            continue
        if relation.get("role") == "REQUESTED_STOP_RESPONSE_ID_DIFFERENT":
            identity_ambiguous.append(with_relation(row, relation))
        if relation.get("role") == "STOP_ORDER" and row_id == wanted_stop:
            stop_rows.append(with_relation(row, relation))
            continue
        factual_derived = bool(
            row_id
            and row_id != wanted_stop
            and (
                relation.get("role") == "DERIVED_ORDER"
                or row_id in derived_id_set
                or str(row.get("parent_order_id") or "") == wanted_stop
                or str(row.get("plan_order_id") or "") == wanted_stop
                or str(row.get("trigger_order_id") or "") == wanted_stop
            )
        )
        if factual_derived:
            derived_rows.append(with_relation(row, relation))

    factual_stop_ids = {
        str(row.get("order_id")) for row in stop_rows if row.get("order_id") not in (None, "")
    }
    if factual_stop_ids:
        derived_rows = [
            row for row in derived_rows
            if str(row.get("order_id") or "") not in factual_stop_ids
        ]
    factual_derived_ids = {
        str(row.get("order_id")) for row in derived_rows if row.get("order_id") not in (None, "")
    }

    entry_rows = [
        row for row in deduplicated
        if (entry_order_id and str(row.get("order_id") or "") == str(entry_order_id))
        or (client_order_id and str(row.get("client_order_id") or "") == str(client_order_id))
    ]
    manual_close_rows = [
        row for row in deduplicated
        if manual_close_order_id and str(row.get("order_id") or "") == str(manual_close_order_id)
    ]
    return {
        "ok": bool(stop_rows or derived_rows or entry_rows or manual_close_rows or (isinstance(position, dict) and position.get("ok"))),
        "status": "READ_ONLY_LOOKUP_COMPLETE" if not reader_errors else "READ_ONLY_LOOKUP_PARTIAL",
        "version": FALCON_DISASTER_STOP_FAILURE_FORENSICS_V1_VERSION,
        "read_only": True,
        "sent": False,
        "cancel_called": False,
        "close_called": False,
        "position_modified": False,
        "symbol": sym,
        "stop_order_id": str(stop_order_id) if stop_order_id not in (None, "") else None,
        "entry_order_id": str(entry_order_id) if entry_order_id not in (None, "") else None,
        "manual_close_order_id": str(manual_close_order_id) if manual_close_order_id not in (None, "") else None,
        "all_orders_params_contract": ["symbol", "limit", "startTime", "endTime"],
        "all_orders_requested_limit": all_orders_requested_limit,
        "all_orders_returned_count": all_orders_returned_count,
        "all_orders_saturated": all_orders_saturated,
        "all_orders_pagination_incomplete": all_orders_pagination_incomplete,
        "all_fill_orders_params_contract": ["tradingUnit", "startTs", "endTs", "orderId"],
        "all_fill_orders_trading_unit": "COIN",
        "history_window_basis": history_window_basis,
        "history_window_start": since_ms,
        "history_window_end": end_ms,
        "factual_anchor_timestamp": _dsff_v1_safe_scalar(factual_anchor_timestamp),
        "reported_anchor_timestamp": _dsff_v1_safe_scalar(reported_anchor_timestamp),
        "history_window_anchor_conflict": history_window_anchor_conflict,
        "history_window_complete": history_window_complete,
        "reader_calls": list(reader_calls_attempted),
        "reader_calls_attempted": reader_calls_attempted,
        "reader_calls_completed": reader_calls_completed,
        "reader_calls_skipped_as_redundant": reader_calls_skipped_as_redundant,
        "reader_calls_attempted_count": len(reader_calls_attempted),
        "reader_calls_completed_count": len(reader_calls_completed),
        "reader_calls_skipped_as_redundant_count": len(reader_calls_skipped_as_redundant),
        "rate_limit_pacing_applied": rate_limit_pacing_applied,
        "rate_limit_pacing_source": "CCXT_ENABLE_RATE_LIMIT_SHARED_EXCHANGE",
        "reader_errors": reader_errors[:100],
        "identity_filters": identity_filters[:100],
        "stop_orders": stop_rows,
        "plan_orders": list(stop_rows),
        "derived_orders": derived_rows,
        "stop_order_ids": sorted(factual_stop_ids),
        "derived_order_ids": sorted(factual_derived_ids),
        "stop_derived_order_ids_disjoint": factual_stop_ids.isdisjoint(factual_derived_ids),
        "entry_orders": entry_rows,
        "manual_close_orders": manual_close_rows,
        "identity_conflicts": identity_conflicts,
        "identity_ambiguous": identity_ambiguous,
        "position": position,
        "raw_payload_exposed": False,
    }


def _rpm_live_write_enabled():
    return EXECUTION_MODE == "LIVE" and ENABLE_REAL_TRADING is True and BROKER_DRY_RUN is False


def _rpm_validate_auth(token, context):
    return validate_execution_auth_token(token, context=context, consume=True)


def _rpm_amount_to_precision(ex, symbol, amount):
    raw_amount = float(amount)
    if not math.isfinite(raw_amount) or raw_amount <= 0:
        raise ValueError("MANAGED_AMOUNT_INVALID")
    try:
        precise_amount = float(ex.amount_to_precision(symbol, raw_amount))
    except Exception as exc:
        raise ValueError("MANAGED_AMOUNT_PRECISION_UNAVAILABLE") from exc
    if not math.isfinite(precise_amount) or precise_amount <= 0:
        raise ValueError("MANAGED_AMOUNT_PRECISION_INVALID")
    tolerance = max(BROKER_MANAGEMENT_AMOUNT_TOLERANCE, abs(raw_amount) * 1e-12)
    if precise_amount > raw_amount + tolerance:
        raise ValueError("MANAGED_AMOUNT_PRECISION_EXCEEDS_POSITION")
    return precise_amount


def _rpm_create_stop_live(
    ex,
    symbol,
    side,
    amount,
    stop_price,
    client_tag,
    send_state=None,
    client_order_id_reservation=None,
    client_order_id_reservation_verifier=None,
):
    send_state = send_state if isinstance(send_state, dict) else {}
    send_state.update({
        "phase": "PRE_SEND_SETUP",
        "send_attempted": False,
        "create_returned": False,
    })
    sym = normalize_symbol(symbol)
    position_side = bingx_position_side(side)
    close_side = "sell" if _rpm_norm_side(side) == "LONG" else "buy"
    params = {
        "stopPrice": float(stop_price),
        "workingType": DISASTER_STOP_WORKING_TYPE,
        "clientOrderId": validate_broker_client_order_id(
            client_tag, required=True
        ),
    }
    hedge_mode = _disaster_stop_hedge_mode_detected()
    if not hedge_mode:
        params["reduceOnly"] = True
    if position_side:
        params["positionSide"] = position_side
    amount = _rpm_amount_to_precision(ex, sym, amount)
    return _create_order_with_reserved_attempt(
        ex,
        sym,
        "stop_market",
        close_side,
        amount,
        None,
        params,
        client_order_id_reservation=client_order_id_reservation,
        expected_reservation_roles={
            ROLE_REPLACEMENT_STOP,
            ROLE_ROLLBACK_STOP,
            ROLE_BREAK_EVEN_STOP,
            ROLE_TRAILING_STOP,
        },
        client_order_id_reservation_verifier=client_order_id_reservation_verifier,
        send_state=send_state,
        exchange_client_order_id_supported=False,
    )


def _rpm_stop_create_confirmation(
    create_result,
    *,
    symbol,
    side,
    amount,
    stop_price,
    current_price,
    exchange_client_order_id_supported=False,
):
    """Confirm a replacement/rollback stop from factual returned material."""

    create_result = create_result if isinstance(create_result, dict) else {}
    order = create_result.get("order") if isinstance(create_result.get("order"), dict) else {}
    info = order.get("info") if isinstance(order.get("info"), dict) else {}
    status_values = {
        str(value).upper().strip()
        for value in (order.get("status"), info.get("status"))
        if value not in (None, "")
    }
    active_statuses = {
        "OPEN", "NEW", "PENDING", "ACTIVE", "TRIGGER_PENDING", "NOT_TRIGGERED",
    }
    side_norm = _rpm_norm_side(side)
    close_side = "sell" if side_norm == "LONG" else "buy"
    material = _broker_material_disaster_stop_confirmation(
        order,
        expected_symbol=normalize_symbol(symbol),
        expected_close_side=close_side,
        expected_position_side=bingx_position_side(side),
        expected_amount=amount,
        expected_stop_price=stop_price,
        entry_price=current_price,
    )
    returned_client_order_id = create_result.get("returned_client_order_id")
    returned_client_order_id_matches = (
        create_result.get("returned_client_order_id_matches") is True
    )
    returned_client_order_id_consistent = bool(
        returned_client_order_id_matches
        or (
            not exchange_client_order_id_supported
            and returned_client_order_id in (None, "")
        )
    )
    armed = bool(
        create_result.get("ok") is True
        and create_result.get("client_order_id_unique") is True
        and returned_client_order_id_consistent
        and order.get("id")
        and status_values
        and status_values <= active_statuses
        and material.get("materially_valid") is True
    )
    return {
        "operationally_armed": armed,
        "order_id": order.get("id"),
        "status_values": sorted(status_values),
        "status_active": bool(status_values and status_values <= active_statuses),
        "returned_client_order_id": returned_client_order_id,
        "returned_client_order_id_matches": returned_client_order_id_matches,
        "exchange_client_order_id_supported": bool(
            exchange_client_order_id_supported
        ),
        "returned_client_order_id_consistent": returned_client_order_id_consistent,
        "material_confirmation": material,
    }


def replace_position_stop_order(
    symbol,
    side,
    old_order_id,
    old_stop_price,
    new_stop_price,
    amount,
    expected_position_amount=None,
    client_tag=None,
    reason="BE_OR_TRAILING",
    execution_auth_token=None,
    allow_same_price=False,
    rollback_client_tag=None,
    client_order_id_unique=None,
    rollback_client_order_id_unique=None,
    client_order_id_reservation=None,
    rollback_client_order_id_reservation=None,
    client_order_id_reservation_verifier=None,
):
    """Troca o stop real da perna correta. Fail-closed com rollback do stop anterior."""
    sym = normalize_symbol(symbol)
    side_norm = _rpm_norm_side(side)
    old_stop = _cq_patch_safe_float(old_stop_price, None)
    new_stop = _cq_patch_safe_float(new_stop_price, None)
    amount = _cq_patch_safe_float(amount, 0.0) or 0.0
    expected = _cq_patch_safe_float(expected_position_amount, amount)
    base = {
        "version": REAL_POSITION_MANAGEMENT_HARDENING_VERSION,
        "symbol": sym,
        "side": side_norm,
        "old_order_id": str(old_order_id) if old_order_id else None,
        "old_stop_price": old_stop,
        "new_stop_price": new_stop,
        "amount": amount,
        "expected_position_amount": expected,
        "reason": reason,
        "sent": False,
        "confirmed": False,
        "send_attempted": False,
        "send_outcome_unknown": False,
        "would_send_order": False,
    }
    if amount <= 0 or new_stop is None or new_stop <= 0:
        return {**base, "ok": False, "status": "STOP_REPLACE_INVALID_INPUT"}
    try:
        new_tag = validate_broker_client_order_id(client_tag, required=True)
        rollback_tag = validate_broker_client_order_id(
            rollback_client_tag, required=True
        )
    except Exception as exc:
        return {
            **base,
            "ok": False,
            "status": (
                str(exc)
                if str(exc).startswith("CLIENT_ORDER_ID_")
                else "STOP_REPLACE_CLIENT_ORDER_ID_REQUIRED"
            ),
            **_managed_exception_details(exc),
        }
    if new_tag == rollback_tag:
        return {
            **base,
            "ok": False,
            "status": "STOP_REPLACE_CLIENT_ORDER_ID_COLLISION",
            "client_order_id": new_tag,
            "rollback_client_order_id": rollback_tag,
            "sent": False,
            "confirmed": False,
            "send_attempted": False,
            "send_outcome_unknown": False,
        }
    primary_reservation_verification = _broker_account_reservation_verification(
        client_order_id_reservation,
        new_tag,
        reservation_verifier=client_order_id_reservation_verifier,
    )
    if not primary_reservation_verification.get("ok"):
        return {
            **base,
            "ok": False,
            "status": primary_reservation_verification.get("status")
            or "STOP_REPLACE_CLIENT_ORDER_ID_RESERVATION_REQUIRED",
            "client_order_id": new_tag,
            "client_order_id_reserved": False,
            "client_order_id_unique": False,
            "reservation_verification": primary_reservation_verification,
        }
    rollback_reservation_verification = _broker_account_reservation_verification(
        rollback_client_order_id_reservation,
        rollback_tag,
        reservation_verifier=client_order_id_reservation_verifier,
    )
    if not rollback_reservation_verification.get("ok"):
        return {
            **base,
            "ok": False,
            "status": rollback_reservation_verification.get("status")
            or "STOP_REPLACE_ROLLBACK_CLIENT_ORDER_ID_RESERVATION_REQUIRED",
            "client_order_id": rollback_tag,
            "client_order_id_reserved": False,
            "client_order_id_unique": False,
            "rollback_reservation_verification": rollback_reservation_verification,
        }
    base.update(
        {
            "client_order_id": new_tag,
            "client_order_id_reserved": True,
            "client_order_id_unique": True,
            "reservation_verification": primary_reservation_verification,
            "rollback_client_order_id": rollback_tag,
            "rollback_client_order_id_reserved": True,
            "rollback_client_order_id_unique": True,
            "rollback_reservation_verification": rollback_reservation_verification,
        }
    )
    if old_stop is not None and not allow_same_price:
        improved = (side_norm == "LONG" and new_stop > old_stop) or (side_norm == "SHORT" and new_stop < old_stop)
        if not improved:
            return {**base, "ok": False, "status": "STOP_NOT_IMPROVED"}
    if old_stop is not None and allow_same_price and abs(new_stop - old_stop) > max(1e-12, abs(old_stop) * 1e-9):
        improved = (side_norm == "LONG" and new_stop > old_stop) or (side_norm == "SHORT" and new_stop < old_stop)
        if not improved:
            return {**base, "ok": False, "status": "STOP_NOT_IMPROVED"}

    snapshot = managed_position_snapshot(sym, side_norm, expected_amount=expected)
    base["position_snapshot_before"] = snapshot
    if not snapshot.get("ok") or snapshot.get("position_closed") or not snapshot.get("ownership_safe"):
        return {**base, "ok": False, "status": "STOP_REPLACE_POSITION_NOT_SAFE"}

    try:
        current_price = fetch_last_price(sym)
    except Exception as exc:
        return {
            **base,
            "ok": False,
            "status": "STOP_REPLACE_PRICE_ERROR",
            **_managed_exception_details(exc),
        }
    trigger_valid = (side_norm == "LONG" and new_stop < current_price) or (side_norm == "SHORT" and new_stop > current_price)
    if not trigger_valid:
        return {**base, "ok": False, "status": "STOP_TRIGGER_ALREADY_CROSSED", "current_price": current_price}

    if not _rpm_live_write_enabled():
        return {**base, "ok": True, "status": "STOP_REPLACE_DRY_RUN", "current_price": current_price, "would_send_order": True}

    auth = _rpm_validate_auth(execution_auth_token, {"operation": "replace_position_stop_order", "symbol": sym, "side": side_norm, "amount": amount, "reason": reason})
    if not auth.get("ok"):
        return {**base, "ok": False, "status": "STOP_REPLACE_AUTH_DENIED", "auth": auth}

    ex = exchange()
    try:
        precise_amount = _rpm_amount_to_precision(ex, sym, amount)
    except Exception as exc:
        return {
            **base,
            "ok": False,
            "status": "STOP_REPLACE_AMOUNT_PRECISION_UNCONFIRMED",
            "sent": False,
            "confirmed": False,
            "send_attempted": False,
            "send_outcome_unknown": False,
            "would_send_order": False,
            **_managed_exception_details(exc),
        }
    base["precise_amount"] = precise_amount
    started = time.perf_counter()
    # BingX lifetime clientOrderID uniqueness makes editOrder unsuitable here:
    # an exchange/CCXT implementation may realize an edit as a cancel/create
    # without preserving our account-wide reservation boundary.  Every factual
    # replacement therefore follows the explicit cancel/create path below and
    # consumes the already-reserved replacement ID.
    edit_error = "EDIT_ORDER_DISABLED_ACCOUNT_CLIENT_ORDER_ID_V1"

    cancel_result = None
    if old_order_id:
        try:
            cancel_result = ex.cancel_order(str(old_order_id), sym)
        except Exception as exc:
            cancel_result = {"ok": False, **_managed_exception_details(exc)}

        cancel_payload = cancel_result if isinstance(cancel_result, dict) else {}
        cancel_info = (
            cancel_payload.get("info")
            if isinstance(cancel_payload.get("info"), dict)
            else {}
        )
        cancel_statuses = {
            str(value).upper().strip()
            for value in (cancel_payload.get("status"), cancel_info.get("status"))
            if value not in (None, "")
        }
        cancel_ids = {
            str(value)
            for value in (
                cancel_payload.get("id"),
                cancel_payload.get("orderId"),
                cancel_info.get("orderId"),
                cancel_info.get("order_id"),
            )
            if value not in (None, "")
        }
        cancel_confirmed = bool(
            cancel_statuses
            and cancel_statuses <= {"CANCELED", "CANCELLED"}
            and (not cancel_ids or cancel_ids == {str(old_order_id)})
        )
        if not cancel_confirmed:
            result = {
                **base,
                "ok": False,
                "status": "STOP_REPLACE_CANCEL_UNCONFIRMED",
                "sent": False,
                "confirmed": False,
                "send_attempted": False,
                "send_outcome_unknown": False,
                "would_send_order": False,
                "cancel_result": cancel_result,
                "cancel_status_values": sorted(cancel_statuses),
                "cancel_order_ids": sorted(cancel_ids),
                "edit_error": edit_error,
                "replacement_strategy": "CANCEL_REQUIRED_BEFORE_CREATE",
                "latency_ms": round((time.perf_counter()-started)*1000,2),
            }
            log_execution_audit_event(
                {"event": "BROKER_STOP_REPLACE_CANCEL_UNCONFIRMED", **result}
            )
            return result

    # Revalida a perna após o cancelamento: o stop antigo pode ter executado na corrida.
    snapshot_after_cancel = managed_position_snapshot(sym, side_norm, expected_amount=expected)
    if snapshot_after_cancel.get("position_closed"):
        result = {
            **base,
            "ok": True,
            "status": "POSITION_CLOSED_DURING_STOP_REPLACE",
            "sent": False,
            "would_send_order": True,
            "cancel_result": cancel_result,
            "edit_error": edit_error,
            "position_snapshot_after_cancel": snapshot_after_cancel,
            "replacement_strategy": "CANCEL_NO_RECREATE_POSITION_CLOSED",
            "latency_ms": round((time.perf_counter()-started)*1000,2),
        }
        log_execution_audit_event({"event": "BROKER_STOP_REPLACE_POSITION_CLOSED", **result})
        return result
    if not snapshot_after_cancel.get("ok") or not snapshot_after_cancel.get("ownership_safe"):
        result = {
            **base,
            "ok": False,
            "status": "STOP_REPLACE_POST_CANCEL_POSITION_NOT_SAFE",
            "cancel_result": cancel_result,
            "edit_error": edit_error,
            "position_snapshot_after_cancel": snapshot_after_cancel,
            "latency_ms": round((time.perf_counter()-started)*1000,2),
        }
        log_execution_audit_event({"event": "BROKER_STOP_REPLACE_POST_CANCEL_BLOCKED", **result})
        return result

    create_state = {}
    new_create_result = None
    try:
        new_create_result = _rpm_create_stop_live(
            ex,
            sym,
            side_norm,
            precise_amount,
            new_stop,
            new_tag,
            create_state,
            client_order_id_reservation=client_order_id_reservation,
            client_order_id_reservation_verifier=client_order_id_reservation_verifier,
        )
        if not new_create_result.get("ok"):
            raise RuntimeError(
                new_create_result.get("status")
                or "STOP_REPLACE_CLIENT_ORDER_ID_RESERVATION_REQUIRED"
            )
        new_confirmation = _rpm_stop_create_confirmation(
            new_create_result,
            symbol=sym,
            side=side_norm,
            amount=amount,
            stop_price=new_stop,
            current_price=current_price,
        )
        if not new_confirmation.get("operationally_armed"):
            result = {
                **base,
                "ok": False,
                "status": "STOP_REPLACE_CREATED_NOT_ARMED",
                "sent": True,
                "confirmed": False,
                "send_attempted": True,
                "send_outcome_unknown": False,
                "would_send_order": True,
                "new_order_id": new_confirmation.get("order_id"),
                "client_tag": new_tag,
                "client_order_id": new_tag,
                "replacement_strategy": "CANCEL_CREATE_RECONCILIATION_REQUIRED",
                "cancel_result": cancel_result,
                "edit_error": edit_error,
                "replacement_confirmation": new_confirmation,
                "attempt_outcome_persistence": new_create_result.get(
                    "attempt_outcome_persistence"
                ),
                "attempt_outcome_persistence_ok": new_create_result.get(
                    "attempt_outcome_persistence_ok"
                ) is True,
                "reconciliation_required": True,
                "rollback_attempted": False,
                "latency_ms": round((time.perf_counter()-started)*1000,2),
            }
            log_execution_event(
                {"event": "replace_position_stop_order", **result}
            )
            log_execution_audit_event(
                {"event": "BROKER_STOP_REPLACE_NOT_ARMED", **result}
            )
            return result
        result = {
            **base,
            "ok": True,
            "status": "STOP_REPLACED_CANCEL_CREATE",
            "sent": True,
            "confirmed": True,
            "send_attempted": True,
            "send_outcome_unknown": False,
            "would_send_order": True,
            "new_order_id": new_confirmation.get("order_id"),
            "client_tag": new_tag,
            "client_order_id": new_tag,
            "returned_client_order_id": new_create_result.get(
                "returned_client_order_id"
            ),
            "returned_client_order_id_matches": new_create_result.get(
                "returned_client_order_id_matches"
            ),
            "attempt_outcome_persistence": new_create_result.get(
                "attempt_outcome_persistence"
            ),
            "attempt_outcome_persistence_ok": new_create_result.get(
                "attempt_outcome_persistence_ok"
            ) is True,
            "reconciliation_required": bool(
                new_create_result.get("reconciliation_required")
            ),
            "replacement_strategy": "CANCEL_CREATE",
            "replacement_confirmation": new_confirmation,
            "cancel_result": cancel_result,
            "edit_error": edit_error,
            "rollback_attempted": False,
            "latency_ms": round((time.perf_counter()-started)*1000,2),
        }
        log_execution_event({"event": "replace_position_stop_order", **result})
        log_execution_audit_event({"event": "BROKER_STOP_REPLACED", **result})
        return result
    except Exception as create_exc:
        create_error_details = _managed_exception_details(create_exc)
        if create_state.get("create_returned"):
            result = {
                **base,
                "ok": False,
                "status": "STOP_REPLACE_CREATED_CONFIRMATION_ERROR",
                "sent": True,
                "confirmed": None,
                "send_attempted": True,
                "send_outcome_unknown": False,
                "would_send_order": True,
                "client_tag": new_tag,
                "client_order_id": new_tag,
                "replacement_strategy": "CANCEL_CREATE_NO_RETRY",
                "cancel_result": cancel_result,
                "edit_error": edit_error,
                "failure_phase": create_state.get("phase"),
                "create_result": new_create_result,
                "attempt_outcome_persistence": create_state.get(
                    "attempt_outcome_persistence"
                ),
                "attempt_outcome_persistence_ok": create_state.get(
                    "attempt_outcome_persistence_ok"
                ) is True,
                "reconciliation_required": True,
                "rollback_attempted": False,
                "rollback": None,
                **create_error_details,
                "latency_ms": round((time.perf_counter()-started)*1000,2),
            }
            log_execution_event(
                {"event": "replace_position_stop_order", **result}
            )
            log_execution_audit_event(
                {"event": "BROKER_STOP_REPLACE_CONFIRMATION_ERROR", **result}
            )
            return result
        if create_state.get("send_attempted"):
            result = {
                **base,
                "ok": False,
                "status": "STOP_REPLACE_CREATE_OUTCOME_UNKNOWN",
                "sent": None,
                "confirmed": None,
                "send_attempted": True,
                "send_outcome_unknown": True,
                "would_send_order": True,
                "client_tag": new_tag,
                "client_order_id": new_tag,
                "replacement_strategy": "CANCEL_CREATE_RECONCILIATION_REQUIRED",
                "cancel_result": cancel_result,
                "edit_error": edit_error,
                "failure_phase": create_state.get("phase"),
                "create_error": create_error_details["error"],
                "error_type": create_error_details["error_type"],
                "create_result": new_create_result,
                "attempt_outcome_persistence": create_state.get(
                    "attempt_outcome_persistence"
                ),
                "attempt_outcome_persistence_ok": create_state.get(
                    "attempt_outcome_persistence_ok"
                ) is True,
                "reconciliation_required": True,
                "rollback_attempted": False,
                "rollback": None,
                "latency_ms": round((time.perf_counter()-started)*1000,2),
            }
            log_execution_event({"event": "replace_position_stop_order", **result})
            log_execution_audit_event({"event": "BROKER_STOP_REPLACE_OUTCOME_UNKNOWN", **result})
            return result
        rollback = None
        if old_stop is not None and old_stop > 0:
            rollback_state = {}
            rollback_create_result = None
            try:
                rollback_create_result = _rpm_create_stop_live(
                    ex,
                    sym,
                    side_norm,
                    precise_amount,
                    old_stop,
                    rollback_tag,
                    rollback_state,
                    client_order_id_reservation=rollback_client_order_id_reservation,
                    client_order_id_reservation_verifier=client_order_id_reservation_verifier,
                )
                if not rollback_create_result.get("ok"):
                    raise RuntimeError(
                        rollback_create_result.get("status")
                        or "STOP_REPLACE_ROLLBACK_CLIENT_ORDER_ID_RESERVATION_REQUIRED"
                    )
                rollback_confirmation = _rpm_stop_create_confirmation(
                    rollback_create_result,
                    symbol=sym,
                    side=side_norm,
                    amount=amount,
                    stop_price=old_stop,
                    current_price=current_price,
                )
                rollback_armed = bool(
                    rollback_confirmation.get("operationally_armed")
                )
                rollback = {
                    "ok": rollback_armed,
                    "sent": True,
                    "confirmed": rollback_armed,
                    "send_attempted": True,
                    "send_outcome_unknown": False,
                    "order_id": rollback_confirmation.get("order_id"),
                    "client_order_id": rollback_tag,
                    "returned_client_order_id": rollback_create_result.get(
                        "returned_client_order_id"
                    ),
                    "returned_client_order_id_matches": rollback_create_result.get(
                        "returned_client_order_id_matches"
                    ),
                    "attempt_outcome_persistence": rollback_create_result.get(
                        "attempt_outcome_persistence"
                    ),
                    "attempt_outcome_persistence_ok": rollback_create_result.get(
                        "attempt_outcome_persistence_ok"
                    ) is True,
                    "stop_price": old_stop,
                    "amount": amount,
                    "reconciliation_required": bool(
                        not rollback_armed
                        or rollback_create_result.get("reconciliation_required")
                    ),
                    "confirmation": rollback_confirmation,
                }
            except Exception as rollback_exc:
                rollback_error_details = _managed_exception_details(rollback_exc)
                rollback_returned = bool(rollback_state.get("create_returned"))
                rollback_unknown = bool(
                    rollback_state.get("send_attempted")
                    and not rollback_returned
                )
                rollback = {
                    "ok": False,
                    "sent": True if rollback_returned else (None if rollback_unknown else False),
                    "confirmed": None if (rollback_returned or rollback_unknown) else False,
                    "send_attempted": bool(rollback_state.get("send_attempted")),
                    "send_outcome_unknown": rollback_unknown,
                    "client_order_id": rollback_tag,
                    "create_result": rollback_create_result,
                    "attempt_outcome_persistence": rollback_state.get(
                        "attempt_outcome_persistence"
                    ),
                    "attempt_outcome_persistence_ok": rollback_state.get(
                        "attempt_outcome_persistence_ok"
                    ) is True,
                    "reconciliation_required": bool(
                        rollback_returned or rollback_unknown
                    ),
                    **rollback_error_details,
                    "stop_price": old_stop,
                    "amount": amount,
                }
        result = {
            **base,
            "ok": False,
            "status": "STOP_REPLACE_FAILED_ROLLED_BACK" if rollback and rollback.get("ok") else "STOP_REPLACE_CRITICAL_UNPROTECTED",
            "sent": False,
            "confirmed": False,
            "send_attempted": bool(create_state.get("send_attempted")),
            "send_outcome_unknown": False,
            "would_send_order": True,
            "cancel_result": cancel_result,
            "edit_error": edit_error,
            "create_error": create_error_details["error"],
            "error_type": create_error_details["error_type"],
            "create_result": new_create_result,
            "rollback_attempted": rollback is not None,
            "rollback": rollback,
            "latency_ms": round((time.perf_counter()-started)*1000,2),
        }
        log_execution_event({"event": "replace_position_stop_order", **result})
        log_execution_audit_event({"event": "BROKER_STOP_REPLACE_ERROR", **result})
        return result


def managed_close_position_market(
    symbol,
    side,
    amount,
    expected_position_amount=None,
    client_tag=None,
    reason="MANAGED_CLOSE",
    execution_auth_token=None,
    client_order_id_unique=None,
    client_order_id_reservation=None,
    client_order_id_reservation_verifier=None,
):
    """Fecha parcial/total somente após validar a quantidade da perna correta."""
    sym = normalize_symbol(symbol)
    side_norm = _rpm_norm_side(side)
    amount = _cq_patch_safe_float(amount, 0.0) or 0.0
    expected = _cq_patch_safe_float(expected_position_amount, None)
    client_tag_value = str(client_tag) if client_tag is not None else None
    try:
        client_order_id = validate_broker_client_order_id(
            client_tag_value, required=True
        )
    except Exception as exc:
        return {
            "version": REAL_POSITION_MANAGEMENT_HARDENING_VERSION,
            "symbol": sym,
            "side": side_norm,
            "amount": amount,
            "expected_position_amount": expected,
            "client_tag": client_tag_value,
            "client_order_id": None,
            "reason": reason,
            "ok": False,
            "status": (
                str(exc)
                if str(exc).startswith("CLIENT_ORDER_ID_")
                else "MANAGED_CLOSE_CLIENT_ORDER_ID_REQUIRED"
            ),
            "sent": False,
            "confirmed": False,
            "send_attempted": False,
            "send_outcome_unknown": False,
            "phase": "PRE_SEND_SETUP",
            "would_send_order": False,
            **_managed_exception_details(exc),
        }
    base = {
        "version": REAL_POSITION_MANAGEMENT_HARDENING_VERSION,
        "symbol": sym,
        "side": side_norm,
        "amount": amount,
        "expected_position_amount": expected,
        "client_tag": client_tag_value,
        "client_order_id": client_order_id,
        "reason": reason,
        "sent": False,
        "confirmed": False,
        "send_attempted": False,
        "send_outcome_unknown": False,
        "phase": "PRE_SEND_SETUP",
        "would_send_order": False,
    }
    reservation_verification = _broker_account_reservation_verification(
        client_order_id_reservation,
        client_order_id,
        reservation_verifier=client_order_id_reservation_verifier,
    )
    if not reservation_verification.get("ok"):
        return {
            **base,
            "ok": False,
            "status": reservation_verification.get("status")
            or "MANAGED_CLOSE_CLIENT_ORDER_ID_RESERVATION_REQUIRED",
            "client_order_id_reserved": False,
            "client_order_id_unique": False,
            "reservation_verification": reservation_verification,
        }
    base.update(
        {
            "client_order_id_reserved": True,
            "client_order_id_unique": True,
            "reservation_verification": reservation_verification,
        }
    )
    if amount <= 0:
        return {**base, "ok": False, "status": "MANAGED_CLOSE_INVALID_AMOUNT"}
    snapshot_before = managed_position_snapshot(sym, side_norm, expected_amount=expected)
    base["position_snapshot_before"] = snapshot_before
    if not snapshot_before.get("ok") or snapshot_before.get("position_closed") or not snapshot_before.get("ownership_safe"):
        return {**base, "ok": False, "status": "MANAGED_CLOSE_POSITION_NOT_SAFE"}
    current_amount = _cq_patch_safe_float(snapshot_before.get("amount"), 0.0) or 0.0
    if amount > current_amount + max(BROKER_MANAGEMENT_AMOUNT_TOLERANCE, current_amount * 1e-6):
        return {**base, "ok": False, "status": "MANAGED_CLOSE_AMOUNT_EXCEEDS_POSITION", "current_amount": current_amount}

    if not _rpm_live_write_enabled():
        return {
            **base,
            "ok": True,
            "status": "MANAGED_CLOSE_DRY_RUN",
            "would_send_order": True,
            "remaining_amount": current_amount,
        }

    auth = _rpm_validate_auth(execution_auth_token, {"operation": "managed_close_position_market", "symbol": sym, "side": side_norm, "amount": amount, "reason": reason})
    if not auth.get("ok"):
        return {**base, "ok": False, "status": "MANAGED_CLOSE_AUTH_DENIED", "auth": auth}

    started = time.perf_counter()
    phase = "PRE_SEND_SETUP"
    send_attempted = False
    create_returned = False
    factual_remaining_amount = None
    order_id = None
    order_average = None
    order_timestamp = None
    order_filled_amount = None
    send_state = {
        "phase": "PRE_SEND_SETUP",
        "send_attempted": False,
        "create_returned": False,
        "send_outcome_unknown": False,
    }
    create_result = None
    try:
        ex = exchange()
        close_side = "sell" if side_norm == "LONG" else "buy"
        params = {}
        position_side = bingx_position_side(side_norm)
        if position_side:
            params["positionSide"] = position_side
        hedge_mode = _disaster_stop_hedge_mode_detected()
        if not hedge_mode:
            params["reduceOnly"] = True
        if client_order_id:
            params["clientOrderId"] = client_order_id
        precise_amount = _rpm_amount_to_precision(ex, sym, amount)
        create_result = _create_order_with_reserved_attempt(
            ex,
            sym,
            "market",
            close_side,
            precise_amount,
            None,
            params,
            client_order_id_reservation=client_order_id_reservation,
            expected_reservation_roles={
                ROLE_TP50_CLOSE,
                ROLE_EMERGENCY_TERMINAL_STOP_CLOSE,
                ROLE_MANAGED_CLOSE,
            },
            client_order_id_reservation_verifier=client_order_id_reservation_verifier,
            send_state=send_state,
        )
        if not create_result.get("ok"):
            create_sent = create_result.get("sent")
            create_outcome_unknown = bool(
                create_result.get("send_outcome_unknown")
            )
            return {
                **base,
                "ok": False,
                "status": create_result.get("status")
                or "MANAGED_CLOSE_CLIENT_ORDER_ID_RESERVATION_REQUIRED",
                "sent": create_sent,
                "confirmed": (
                    None
                    if create_sent is True or create_outcome_unknown
                    else False
                ),
                "send_attempted": bool(create_result.get("send_attempted")),
                "send_outcome_unknown": create_outcome_unknown,
                "would_send_order": bool(
                    create_result.get("send_attempted")
                ),
                "attempt_outcome_persistence": create_result.get(
                    "attempt_outcome_persistence"
                ),
                "attempt_outcome_persistence_ok": create_result.get(
                    "attempt_outcome_persistence_ok"
                ) is True,
                "reconciliation_required": bool(
                    create_result.get("reconciliation_required")
                    or create_sent is True
                    or create_outcome_unknown
                ),
                "reservation_verification": create_result.get(
                    "reservation_verification"
                ),
            }
        order = create_result.get("order") or {}
        send_attempted = True
        create_returned = True
        phase = "POST_CREATE_CONFIRMATION"
        order_id = (order or {}).get("id")
        order_info = (order or {}).get("info") if isinstance((order or {}).get("info"), dict) else {}
        order_average = _cq_patch_safe_float(
            (order or {}).get("average") or (order or {}).get("avgPrice") or order_info.get("avgPrice"),
            None,
        )
        order_timestamp = (
            (order or {}).get("datetime") or (order or {}).get("timestamp")
            or order_info.get("updateTime") or order_info.get("time")
        )
        order_filled_amount = _cq_patch_safe_float((order or {}).get("filled"), None)
        target_remaining = max(0.0, current_amount - precise_amount)
        snapshot_after = None
        confirmed = False
        for _ in range(max(1, BROKER_MANAGEMENT_CONFIRM_RETRIES)):
            if BROKER_MANAGEMENT_CONFIRM_DELAY_SECONDS > 0:
                time.sleep(BROKER_MANAGEMENT_CONFIRM_DELAY_SECONDS)
            snapshot_after = managed_position_snapshot(sym, side_norm)
            after_amount = None
            if isinstance(snapshot_after, dict) and snapshot_after.get("ok"):
                after_amount = _cq_patch_safe_float(snapshot_after.get("amount"), None)
                if after_amount is not None:
                    factual_remaining_amount = after_amount
            if after_amount is not None and after_amount <= target_remaining + max(BROKER_MANAGEMENT_AMOUNT_TOLERANCE, max(current_amount,1.0)*1e-6):
                confirmed = True
                break
        result = {
            **base,
            "ok": True,
            "status": "MANAGED_CLOSE_CONFIRMED" if confirmed else "MANAGED_CLOSE_SENT_UNCONFIRMED",
            "sent": True,
            "confirmed": confirmed,
            "send_attempted": True,
            "send_outcome_unknown": False,
            "would_send_order": True,
            "phase": "POST_CREATE_CONFIRMATION",
            "order_id": order_id,
            "returned_client_order_id": create_result.get(
                "returned_client_order_id"
            ),
            "returned_client_order_id_matches": create_result.get(
                "returned_client_order_id_matches"
            ),
            "attempt_outcome_persistence": create_result.get(
                "attempt_outcome_persistence"
            ),
            "attempt_outcome_persistence_ok": create_result.get(
                "attempt_outcome_persistence_ok"
            ) is True,
            "reconciliation_required": bool(
                not confirmed or create_result.get("reconciliation_required")
            ),
            "average": order_average,
            "timestamp": order_timestamp,
            "filled_amount": precise_amount if confirmed else order_filled_amount,
            "remaining_amount": factual_remaining_amount,
            "position_snapshot_after": snapshot_after,
            "latency_ms": round((time.perf_counter()-started)*1000,2),
        }
        log_execution_event({"event": "managed_close_position_market", **result})
        log_execution_audit_event({"event": "BROKER_MANAGED_CLOSE_SENT", **result})
        return result
    except Exception as exc:
        send_attempted = bool(send_state.get("send_attempted"))
        create_returned = bool(send_state.get("create_returned"))
        if not create_returned:
            phase = send_state.get("phase") or phase
        if send_attempted and not create_returned:
            sent = None
            confirmed = None
            send_outcome_unknown = True
        elif create_returned:
            sent = True
            confirmed = None
            send_outcome_unknown = False
        else:
            sent = False
            confirmed = False
            send_outcome_unknown = False
        result = {
            **base,
            "ok": False,
            "status": "MANAGED_CLOSE_ERROR",
            "sent": sent,
            "confirmed": confirmed,
            "send_attempted": send_attempted,
            "send_outcome_unknown": send_outcome_unknown,
            "attempt_outcome_persistence": send_state.get(
                "attempt_outcome_persistence"
            ),
            "attempt_outcome_persistence_ok": send_state.get(
                "attempt_outcome_persistence_ok"
            ) is True,
            "reconciliation_required": bool(
                send_state.get("reconciliation_required")
                or sent is True
                or send_outcome_unknown
            ),
            "would_send_order": True,
            "phase": phase,
            "failure_phase": phase,
            "order_id": order_id,
            "average": order_average,
            "timestamp": order_timestamp,
            "filled_amount": order_filled_amount,
            "remaining_amount": factual_remaining_amount,
            **_managed_exception_details(exc),
            "latency_ms": round((time.perf_counter()-started)*1000,2),
        }
        log_execution_event({"event": "managed_close_position_market", **result})
        log_execution_audit_event({"event": "BROKER_MANAGED_CLOSE_ERROR", **result})
        return result


def cancel_managed_stop_order(symbol, order_id, execution_auth_token=None, reason="POSITION_CLOSED_CLEANUP"):
    sym = normalize_symbol(symbol)
    base = {"ok": True, "version": REAL_POSITION_MANAGEMENT_HARDENING_VERSION, "symbol": sym, "order_id": str(order_id) if order_id else None, "reason": reason, "sent": False}
    if not order_id:
        return {**base, "status": "NO_STOP_ORDER_TO_CANCEL"}
    if not _rpm_live_write_enabled():
        return {**base, "status": "STOP_CANCEL_DRY_RUN", "would_send_order": True}
    auth = _rpm_validate_auth(execution_auth_token, {"operation": "cancel_managed_stop_order", "symbol": sym, "order_id": str(order_id), "reason": reason})
    if not auth.get("ok"):
        return {**base, "ok": False, "status": "STOP_CANCEL_AUTH_DENIED", "auth": auth}
    try:
        result_raw = exchange().cancel_order(str(order_id), sym)
        result = {**base, "status": "STOP_CANCELLED", "sent": True, "raw": result_raw}
        log_execution_audit_event({"event": "BROKER_STOP_CANCELLED", **{k:v for k,v in result.items() if k != "raw"}})
        return result
    except Exception as exc:
        return {
            **base,
            "ok": False,
            "status": "STOP_CANCEL_ERROR",
            **_managed_exception_details(exc),
        }


def cancel_managed_entry_order(
    symbol,
    order_id,
    client_order_id,
    side,
    position_side=None,
    execution_auth_token=None,
    reason="INITIAL_STOP_FAILURE_ENTRY_CANCEL",
):
    """Cancel only the exact owned entry order and verify its terminal readback.

    The caller must persist a cancel-pending phase before invoking this helper.
    A valid token is not sufficient by itself: its complete scope must match
    the exact order identity supplied here.
    """
    sym = normalize_symbol(symbol)
    exact_order_id = str(order_id or "").strip()
    exact_client_order_id = str(client_order_id or "").strip()
    expected_side = str(side or "").upper().strip()
    expected_position_side = str(position_side or "").upper().strip()
    base = {
        "ok": False,
        "version": REAL_POSITION_MANAGEMENT_HARDENING_VERSION,
        "symbol": sym,
        "order_id": exact_order_id or None,
        "client_order_id": exact_client_order_id or None,
        "side": expected_side or None,
        "position_side": expected_position_side or None,
        "reason": reason,
        "sent": False,
        "send_attempted": False,
        "send_outcome_unknown": False,
        "terminal": False,
        "read_only": False,
    }
    if not all((sym, exact_order_id, exact_client_order_id, expected_side, reason)):
        return {**base, "status": "ENTRY_CANCEL_EXACT_IDENTITY_REQUIRED"}
    if expected_side not in {"BUY", "SELL"}:
        return {**base, "status": "ENTRY_CANCEL_SIDE_INVALID"}
    if not _rpm_live_write_enabled():
        return {**base, "ok": True, "status": "ENTRY_CANCEL_DRY_RUN", "would_send_order": True}

    expected_context = {
        "operation": "cancel_managed_entry_order",
        "symbol": sym,
        "order_id": exact_order_id,
        "client_order_id": exact_client_order_id,
        "side": expected_side,
        "position_side": expected_position_side,
        "reason": reason,
    }
    auth = _rpm_validate_auth(execution_auth_token, expected_context)
    stored_context = auth.get("context") if isinstance(auth, dict) else None
    if not (
        isinstance(auth, dict)
        and auth.get("ok") is True
        and isinstance(stored_context, dict)
        and all(stored_context.get(key) == value for key, value in expected_context.items())
    ):
        return {
            **base,
            "status": "ENTRY_CANCEL_AUTH_DENIED",
            "auth_status": (auth or {}).get("status") if isinstance(auth, dict) else None,
        }

    def read_exact_order(ex):
        raw = ex.fetch_order(exact_order_id, sym)
        projected = _normalize_managed_order_payload(
            raw, requested_symbol=sym, requested_order_id=exact_order_id
        )
        actual_id = str(projected.get("order_id") or "")
        actual_symbol = normalize_symbol(projected.get("symbol"))
        actual_client_id = str(projected.get("client_order_id") or "")
        actual_side = str(projected.get("side") or "").upper().strip()
        actual_position_side = str(projected.get("position_side") or "").upper().strip()
        identity_ok = bool(
            actual_id == exact_order_id
            and actual_symbol == sym
            and actual_client_id == exact_client_order_id
            and actual_side == expected_side
            and (
                not actual_position_side
                or not expected_position_side
                or actual_position_side == expected_position_side
            )
        )
        return projected, identity_ok

    try:
        ex = exchange()
        before, before_identity_ok = read_exact_order(ex)
        if not before_identity_ok:
            return {**base, "status": "ENTRY_CANCEL_ORDER_IDENTITY_MISMATCH"}
        terminal_statuses = {"CLOSED", "FILLED", "CANCELED", "CANCELLED", "EXPIRED", "REJECTED"}
        active_statuses = {"OPEN", "NEW", "PENDING", "ACTIVE", "PARTIALLY_FILLED"}
        before_status = str(before.get("status") or "").upper().strip()
        before_raw_status = str(before.get("raw_status") or "").upper().strip()
        if (
            before_status in terminal_statuses
            and (not before_raw_status or before_raw_status in terminal_statuses)
        ):
            return {
                **base,
                "ok": True,
                "status": "ENTRY_ORDER_ALREADY_TERMINAL",
                "terminal": True,
                "order_status": before_status,
                "raw_status": before_raw_status or None,
                "filled": before.get("filled"),
                "average": before.get("average"),
                "remaining": before.get("remaining"),
                "read_only": True,
            }
        if not (
            before_status in active_statuses
            and (not before_raw_status or before_raw_status in active_statuses)
        ):
            return {**base, "status": "ENTRY_CANCEL_ORDER_STATUS_UNVERIFIED"}

        base["send_attempted"] = True
        ex.cancel_order(exact_order_id, sym)
        base["sent"] = True
        after, after_identity_ok = read_exact_order(ex)
        after_status = str(after.get("status") or "").upper().strip()
        after_raw_status = str(after.get("raw_status") or "").upper().strip()
        terminal = bool(
            after_identity_ok
            and after_status in terminal_statuses
            and (not after_raw_status or after_raw_status in terminal_statuses)
        )
        return {
            **base,
            "ok": terminal,
            "status": "ENTRY_ORDER_CANCELLED_AND_TERMINAL" if terminal else (
                "ENTRY_CANCEL_READBACK_IDENTITY_MISMATCH"
                if not after_identity_ok
                else "ENTRY_CANCEL_READBACK_NOT_TERMINAL"
            ),
            "terminal": terminal,
            "send_outcome_unknown": not terminal,
            "order_status": after_status or None,
            "raw_status": after_raw_status or None,
            "filled": after.get("filled"),
            "average": after.get("average"),
            "remaining": after.get("remaining"),
            "read_only": True,
        }
    except Exception as exc:
        # Once cancel_order was entered, an exception is an unknown outcome;
        # the durable caller must reconcile the same order ID before retrying.
        base["send_outcome_unknown"] = base["send_attempted"] is True
        return {
            **base,
            "status": "ENTRY_CANCEL_OUTCOME_UNKNOWN" if base["send_attempted"] else "ENTRY_CANCEL_READ_FAILED",
            **_managed_exception_details(exc),
        }

# Expõe o hardening no health existente do broker sem alterar rotas.
_ORIGINAL_STATUS_PAYLOAD_BEFORE_RPM_V1 = status_payload

def status_payload(check_ready: bool = False):
    payload = _ORIGINAL_STATUS_PAYLOAD_BEFORE_RPM_V1(check_ready=check_ready)
    payload["real_position_management"] = {
        "version": REAL_POSITION_MANAGEMENT_HARDENING_VERSION,
        "managed_position_snapshot": True,
        "managed_order_snapshot": True,
        "managed_close_position_market": True,
        "replace_position_stop_order": True,
        "cancel_managed_stop_order": True,
        "cancel_managed_entry_order": True,
        "amount_tolerance": BROKER_MANAGEMENT_AMOUNT_TOLERANCE,
        "confirm_retries": BROKER_MANAGEMENT_CONFIRM_RETRIES,
        "confirm_delay_seconds": BROKER_MANAGEMENT_CONFIRM_DELAY_SECONDS,
        "live_write_enabled": _rpm_live_write_enabled(),
        "notes": [
            "Escritas LIVE exigem token efêmero.",
            "Quantidade da perna é validada antes de parcial/stop.",
            "Troca de stop usa cancel/create com clientOrderID account-wide novo e rollback reservado.",
        ],
    }
    return payload


def real_position_management_health():
    return {
        "ok": True,
        "module": "real_position_management_hardening_v1",
        "version": REAL_POSITION_MANAGEMENT_HARDENING_VERSION,
        "live_write_enabled": _rpm_live_write_enabled(),
        "execution_mode": EXECUTION_MODE,
        "enable_real_trading": ENABLE_REAL_TRADING,
        "broker_dry_run": BROKER_DRY_RUN,
        "helpers": [
            "managed_position_snapshot",
            "managed_order_snapshot",
            "managed_close_position_market",
            "replace_position_stop_order",
            "cancel_managed_stop_order",
            "cancel_managed_entry_order",
        ],
        "sent": False,
        "read_only": True,
    }
