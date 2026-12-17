"""Build a sizing plan for the isolated Falcon PAPER epoch only.

The simulated notional is deliberately separate from every LIVE sizing
setting. This module does not submit orders or write state.
"""

from __future__ import annotations

import math
import os
import re
from typing import Any

from falcon_signal_identity import (
    FALCON_SIGNAL_IDENTITY_VERSION,
    FALCON_SIGNAL_ID_PREFIX,
    falcon_birth_matches,
    falcon_signal_identity_receipt,
    validate_falcon_signal_epoch_freshness,
)


PAPER_NOTIONAL_ENV = "FALCON_PAPER_NOTIONAL_USDT"
DEFAULT_PAPER_NOTIONAL_USDT = 10.0
MAX_PAPER_NOTIONAL_USDT = 10.0
_SAFE_EPOCH_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{2,63}$")


def _finite_positive(value: Any, error_code: str) -> float:
    if isinstance(value, bool):
        raise ValueError(error_code)
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(error_code) from exc
    if not math.isfinite(number) or number <= 0:
        raise ValueError(error_code)
    return number


def _approved_paper_notional(value: Any) -> float:
    notional = _finite_positive(value, "FALCON_PAPER_NOTIONAL_INVALID")
    if notional > MAX_PAPER_NOTIONAL_USDT:
        raise ValueError("FALCON_PAPER_NOTIONAL_EXCEEDS_LIMIT")
    return notional


def falcon_paper_notional_usdt() -> float:
    """Return explicit PAPER notional; never read or fall back to LIVE config."""
    configured = os.environ.get(PAPER_NOTIONAL_ENV)
    if configured is None:
        return DEFAULT_PAPER_NOTIONAL_USDT
    return _approved_paper_notional(configured)


def epoch_plan_birth_error(plan, *, cutoff_ms):
    """Validate durable birth facts independently from today's sizing policy."""
    payload = plan.get("payload") if isinstance(plan, dict) else None
    if not isinstance(payload, dict):
        return "FALCON_PAPER_EPOCH_PLAN_RECEIPT_INVALID"
    receipt = payload.get("signal_identity_receipt")
    digest = receipt.get("sha256") if isinstance(receipt, dict) else None
    if (
        not isinstance(digest, str)
        or not re.fullmatch(r"[0-9A-F]{64}", digest)
        or receipt.get("version") != FALCON_SIGNAL_IDENTITY_VERSION
        or payload.get("signal_id") != FALCON_SIGNAL_ID_PREFIX + digest
    ):
        return "FALCON_PAPER_EPOCH_PLAN_RECEIPT_INVALID"
    ts = payload.get("signal_ts")
    if type(cutoff_ms) is not int or cutoff_ms <= 0 or type(ts) is not int or ts <= cutoff_ms:
        return "FALCON_PAPER_EPOCH_PLAN_CUTOFF_INVALID"
    if not falcon_birth_matches(
        payload, payload.get("signal_birth_json"), digest, plan=True
    ):
        return "FALCON_PAPER_EPOCH_PLAN_BIRTH_MISMATCH"
    return None


def epoch_plan_error(plan, *, cutoff_ms):
    """Recheck the PAPER builder's constraints for alternate engine callers."""
    error = epoch_plan_birth_error(plan, cutoff_ms=cutoff_ms)
    if error:
        return error
    payload = plan["payload"]
    error = "FALCON_PAPER_EPOCH_PLAN_SIZE_INVALID"
    try:
        notional = _approved_paper_notional(payload.get("paper_notional_usdt"))
        allocated = _approved_paper_notional(plan.get("capital_allocated"))
        qty = _finite_positive(plan.get("requested_qty"), error)
        entry = _finite_positive(payload.get("entry"), error)
        if notional > falcon_paper_notional_usdt() or allocated != notional or qty != notional / entry:
            return error
    except (ValueError, OverflowError):
        return error
    return None


def build_falcon_paper_epoch_plan(
    signal: Any,
    *,
    paper_epoch_id: Any,
    signal_candle_cutoff_ms: Any,
    notional_usdt: Any = None,
) -> dict[str, Any]:
    """Create an in-memory executor plan from one validated PAPER signal.

    Quantity is linear-contract quote notional divided by entry price. Exchange
    precision/minimums are intentionally not queried because this is simulation
    only. The caller must still validate active epoch authority and persistence.
    """
    if not isinstance(signal, dict):
        raise ValueError("FALCON_PAPER_SIGNAL_INVALID")
    if str(signal.get("bot") or "").strip().upper() != "FALCON":
        raise ValueError("FALCON_PAPER_SIGNAL_OWNER_INVALID")
    if not isinstance(paper_epoch_id, str) or not _SAFE_EPOCH_ID.fullmatch(
        paper_epoch_id
    ):
        raise ValueError("FALCON_PAPER_EPOCH_ID_INVALID")

    signal_id = (
        signal.get("signal_id")
        if "signal_id" in signal
        else signal.get("id")
    )
    if not isinstance(signal_id, str) or not signal_id.strip() or len(signal_id) > 256:
        raise ValueError("FALCON_PAPER_SIGNAL_ID_INVALID")
    freshness = validate_falcon_signal_epoch_freshness(
        signal, signal_candle_cutoff_ms
    )
    if freshness.get("ok") is not True:
        raise ValueError(str(freshness.get("status") or "FALCON_PAPER_SIGNAL_IDENTITY_INVALID"))
    identity_receipt = falcon_signal_identity_receipt(signal)
    if identity_receipt is None:
        raise ValueError("FALCON_PAPER_SIGNAL_IDENTITY_INVALID")
    symbol = signal.get("symbol")
    setup = signal.get("setup")
    if not isinstance(symbol, str) or not symbol.strip():
        raise ValueError("FALCON_PAPER_SYMBOL_INVALID")
    if not isinstance(setup, str) or not setup.strip():
        raise ValueError("FALCON_PAPER_SETUP_INVALID")

    raw_side = str(signal.get("side") or "").strip().upper()
    side = {"BUY": "LONG", "SELL": "SHORT"}.get(raw_side, raw_side)
    if side not in {"LONG", "SHORT"}:
        raise ValueError("FALCON_PAPER_SIDE_INVALID")

    entry = _finite_positive(signal.get("entry"), "FALCON_PAPER_ENTRY_INVALID")
    stop = _finite_positive(
        signal.get("stop", signal.get("initial_stop")),
        "FALCON_PAPER_STOP_INVALID",
    )
    tp50 = _finite_positive(signal.get("tp50"), "FALCON_PAPER_TP50_INVALID")
    if side == "LONG" and stop >= entry:
        raise ValueError("FALCON_PAPER_STOP_GEOMETRY_INVALID")
    if side == "SHORT" and stop <= entry:
        raise ValueError("FALCON_PAPER_STOP_GEOMETRY_INVALID")
    if side == "LONG" and tp50 <= entry:
        raise ValueError("FALCON_PAPER_TP50_GEOMETRY_INVALID")
    if side == "SHORT" and tp50 >= entry:
        raise ValueError("FALCON_PAPER_TP50_GEOMETRY_INVALID")

    notional = (
        falcon_paper_notional_usdt()
        if notional_usdt is None
        else _approved_paper_notional(notional_usdt)
    )
    requested_qty = notional / entry
    if not math.isfinite(requested_qty) or requested_qty <= 0:
        raise ValueError("FALCON_PAPER_QUANTITY_INVALID")

    return {
        "status": "READY_FOR_EXECUTION",
        "idempotency_key": (
            "FALCON-PAPER-EPOCH:" + paper_epoch_id + ":" + signal_id.strip()
        ),
        "requested_qty": requested_qty,
        "capital_allocated": notional,
        "payload": {
            "bot": "FALCON",
            "symbol": symbol.strip().upper().replace("/", "").replace(":USDT", ""),
            "side": side,
            "setup": setup.strip(),
            "entry": entry,
            "sl": stop,
            "tp50": tp50,
            "risk_pct": signal.get("risk_pct"),
            "ny_date": signal.get("ny_date"),
            "signal_id": signal_id.strip(),
            "paper_epoch_id": paper_epoch_id,
            "signal_identity_receipt": identity_receipt,
            "signal_birth_json": signal["signal_identity_provenance"]["canonical_material_json"],
            "timeframe": signal["timeframe"],
            "signal_ts": freshness["signal_ts"],
            "execution_mode": "PAPER",
            "paper_notional_usdt": notional,
        },
    }


def epoch_entry_projections_match(context, positions, signals, events):
    """Check derived Redis histories against the ordered, validated disk ledger.

    Never use the short display reference as identity. A trimmed event stream
    without evidence for each retained signal is insufficient for admission.
    """
    entries = [event for event in events if event.get("event_type") == "SIGNAL"]
    retained = positions[-5000:]  # redis_list_append's signal retention
    if len(signals) != len(retained) or len(entries) != len(retained):
        return False
    for position, signal, event in zip(retained, signals, entries):
        plan = position["raw_plan"]
        trade_id = position["trade_id"]
        if any(row.get("paper_executor_trade_id") != trade_id for row in (signal, event)):
            return False
        try:
            rebuilt = build_falcon_paper_epoch_plan(
                signal,
                paper_epoch_id=context.epoch_id,
                signal_candle_cutoff_ms=context.signal_candle_cutoff_ms,
                notional_usdt=plan["payload"]["paper_notional_usdt"],
            )
        except (ValueError, KeyError, TypeError):
            return False
        if rebuilt != plan:
            return False
        if any(
            event.get(field) != signal.get(field)
            for field in ("symbol", "setup", "side", "entry", "stop", "tp50", "risk_pct")
        ):
            return False
        decision = event.get("execution_decision")
        if (
            not isinstance(decision, dict)
            or decision.get("trade_id") != trade_id
            or decision.get("idempotency_key") != plan["idempotency_key"]
            or decision.get("allowed") is not True
            or decision.get("status") != "PAPER_OPENED"
            or decision.get("decision") != "PAPER_ACCEPTED"
            or decision.get("paper_executor_called") is not True
            or decision.get("paper_notional_usdt") != plan["capital_allocated"]
            or any(decision.get(k) is not False for k in (
                "sent", "send_attempted", "exchange_executor_called"
            ))
        ):
            return False
    return True
