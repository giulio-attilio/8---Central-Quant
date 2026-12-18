"""Build a sizing plan for the isolated Falcon PAPER epoch only.

The simulated notional is deliberately separate from every LIVE sizing
setting. This module does not submit orders or write state.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import time
from typing import Any

from exchange_ohlcv_candle_cache_v1 import current_ohlcv_window_start_ms
from falcon_signal_identity import (
    FALCON_SIGNAL_IDENTITY_VERSION,
    FALCON_SIGNAL_ID_PREFIX,
    _plan_provenance,
    _position_side_provenance,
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


def epoch_entry_timeframe_valid(timeframe):
    """Use the cache's interval grammar without sampling the entry clock."""
    return (
        isinstance(timeframe, str)
        and len(timeframe) <= 12
        and current_ohlcv_window_start_ms(timeframe, now_seconds=0) is not None
    )


def epoch_entry_window(timeframe):
    """Start times in ms of the latest closed candle and the forming one."""
    if not epoch_entry_timeframe_valid(timeframe):
        return None, None
    start = current_ohlcv_window_start_ms(timeframe, now_seconds=time.time_ns() // 1_000_000_000)
    previous = current_ohlcv_window_start_ms(timeframe, now_seconds=start // 1000 - 1)
    return previous, start


def epoch_entry_candle_is_current(payload, timeframe):
    """Submission only. Never apply wall-clock age to durable history or replay."""
    previous, _ = epoch_entry_window(timeframe)
    return (
        previous is not None
        and payload.get("timeframe") == timeframe
        and type(payload.get("signal_ts")) is int
        and payload["signal_ts"] == previous
    )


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


def epoch_observation_scope_matches(row, epoch_id):
    """A fresh setup may be unbound; never relabel a conflicting observation."""
    if not isinstance(row, dict) or not isinstance(epoch_id, str) or not epoch_id:
        return False
    for part in (row, row.get("metadata", {}), row.get("context", {}), row.get("execution_decision", {})):
        if not isinstance(part, dict):
            return False
        for field in ("mode", "execution_mode", "registry_mode"):
            if field in part and part[field] != "PAPER":
                return False
        for field in ("paper_epoch_id", "falcon_paper_epoch_id", "epoch_id", "epoch"):
            if field in part and part[field] != epoch_id:
                return False
        if (str(part.get("bot", "FALCON")).strip().upper() != "FALCON"
                or part.get("exchange_executor_called", False) is not False
                or part.get("real_execution_enabled", False) is not False
                or part.get("exchange_order_id") is not None
                or part.get("real_exchange_order_id") is not None):
            return False
    return True


def _side(value):
    raw = str(value or "").strip().upper()
    return {"BUY": "LONG", "SELL": "SHORT"}.get(raw, raw)


def _entry_observation_matches(row):
    # The scanner freezes an observation before submission. Only the SIGNAL
    # envelope can carry a decision; neither row is an executor reply.
    for part in (row, row.get("metadata", {}), row.get("context", {})):
        if (part.get("status", "OPEN") != "OPEN"
                or str(part.get("owner_type", "CENTRAL")).strip().upper() != "CENTRAL"
                or any(_side(part[k]) != _side(row.get("side"))
                       for k in ("direction", "positionSide", "position_side") if k in part)
                or part.get("reconciliation_required", False) is not False
                or any(key in part for key in (
                    "position_persisted", "decision", "result", "allowed", "sent", "send_attempted",
                ))
                or (part is not row and "execution_decision" in part)):
            return False
        for key in ("initial_stop", "sl", "sl_initial"):
            if key in part and (isinstance(part[key], bool)
                                or part[key] != row.get("stop", row.get("initial_stop"))):
                return False
    risk = row.get("risk_pct")
    return risk is None or (type(risk) in (int, float) and 0 < risk < math.inf)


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
    if (not epoch_observation_scope_matches(signal, paper_epoch_id)
            or "execution_decision" in signal or not _entry_observation_matches(signal)):
        raise ValueError("FALCON_PAPER_EPOCH_SIGNAL_SCOPE_INVALID")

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
    provenance = signal["signal_identity_provenance"]
    if (provenance.get("plan_provenance") != _plan_provenance(signal)
            or provenance.get("position_side") != _position_side_provenance(signal)):
        raise ValueError("FALCON_PAPER_EPOCH_SIGNAL_SCOPE_INVALID")
    symbol = signal.get("symbol")
    setup = signal.get("setup")
    if not isinstance(symbol, str) or not symbol.strip():
        raise ValueError("FALCON_PAPER_SYMBOL_INVALID")
    if not isinstance(setup, str) or not setup.strip():
        raise ValueError("FALCON_PAPER_SETUP_INVALID")

    side = _side(signal.get("side"))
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


class EpochHistoryFull(ValueError):
    """This proposal would displace existing evidence, not a failed Redis read."""


def _projection_bytes(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def epoch_projection_digest(signal, event):
    return hashlib.sha256(_projection_bytes([signal, event])).hexdigest()


# Only the scanner's TRADE_BLOCKED envelope and its optional framework
# observations may extend the committed SIGNAL prefix. Neither is a second
# execution channel. Unknown fields require review before admitting a fill.
_DENIAL_OBSERVATIONS = frozenset({
    "hour", "minute", "weekday", "session_br", "score_bucket", "risk_bucket",
    "market_regime", "volatility", "volume_status", "adx", "atr", "atr_pct",
    "paper_positions", "memory_usage_pct", "execution_mode",
})
_DENIAL_CONTEXT = _DENIAL_OBSERVATIONS | {
    "btc_alignment", "rsi", "paper_long", "paper_short", "live_positions", "memory_rss_mb",
}
_DENIAL_FIELDS = _DENIAL_OBSERVATIONS | {
    "event_type", "symbol", "setup", "side", "created_at", "trade_id", "entry",
    "stop", "tp50", "score", "quality", "risk_pct", "volume_rel", "mfe_pct",
    "mae_pct", "mfe_r", "mae_r", "standard_payload_version", "context",
    "execution_decision", "reasons", "warnings", "result", "paper_epoch_id",
}


def _epoch_scanner_denial(context, event):
    """Only a scanner refusal with no persisted fill may sit between SIGNAL rows."""
    if not isinstance(event, dict) or not event.keys() <= _DENIAL_FIELDS:
        return False
    observations = event.get("context", {})
    if (not isinstance(observations, dict) or not observations.keys() <= _DENIAL_CONTEXT
            or observations.get("execution_mode", "PAPER") != "PAPER"
            or any(isinstance(v, (dict, list)) for v in observations.values())
            or any(isinstance(v, (dict, list)) for k, v in event.items()
                   if k not in ("execution_decision", "context", "reasons", "warnings"))):
        return False
    decision = event.get("execution_decision")
    if (event.get("event_type") != "TRADE_BLOCKED" or event.get("result") != "DENY"
            or event.get("execution_mode") != "PAPER" or event.get("paper_epoch_id") != context.epoch_id
            or not isinstance(decision, dict) or decision.get("decision") != "DENY"
            or not isinstance(decision.get("status"), str) or not decision["status"].strip()
            or decision["status"].strip().upper() in ("PAPER_OPENED", "PAPER_ACCEPTED")):
        return False
    # trade_id on the event is the scanner's display reference, not proof
    # of an execution. Executor rejections may have paper_executor_called.
    flags = ("allowed", "sent", "send_attempted", "exchange_executor_called")
    if (any(decision.get(key) is not False for key in flags)
            or type(decision.get("paper_executor_called", False)) is not bool
            or decision.keys() - {*flags, "decision", "status", "reasons", "warnings", "paper_executor_called"}):
        return False
    for field in ("reasons", "warnings"):
        values = decision.get(field)
        if (not isinstance(values, list) or not all(isinstance(v, str) and v.strip() for v in values)
                or event.get(field) != values):
            return False
    return bool(decision["reasons"])


def epoch_signal_event_matches(event, epoch_id):
    """Check a scoped SIGNAL internally. Only a ledger comparison can prove a fill."""
    decision = event.get("execution_decision")
    trade_id = event.get("paper_executor_trade_id")
    if (event.get("execution_mode") != "PAPER" or event.get("paper_epoch_id") != epoch_id
            or not isinstance(decision, dict) or not isinstance(trade_id, str)
            or not re.fullmatch(r"PAPER-[0-9A-F]{20}", trade_id)
            or not _entry_observation_matches(event)):
        return False
    key = decision.get("idempotency_key")
    prefix = "FALCON-PAPER-EPOCH:" + epoch_id + ":"
    notional = decision.get("paper_notional_usdt")
    if (not isinstance(key, str) or not key.startswith(prefix + FALCON_SIGNAL_ID_PREFIX)
            or not re.fullmatch(r"[0-9A-F]{64}", key[len(prefix + FALCON_SIGNAL_ID_PREFIX):])
            or type(notional) is not float or not 0 < notional <= MAX_PAPER_NOTIONAL_USDT):
        return False
    for part in (event, event.get("metadata", {}), event.get("context", {})):
        if (part.get("signal_id", key[len(prefix):]) != key[len(prefix):]
                or part.get("idempotency_key", key) != key
                or part.get("paper_executor_trade_id", trade_id) != trade_id
                or type(part.get("paper_notional_usdt", notional)) is not float
                or part.get("paper_notional_usdt", notional) != notional):
            return False
    expected = {
        "trade_id": trade_id, "idempotency_key": key,
        "allowed": True, "status": "PAPER_OPENED", "decision": "PAPER_ACCEPTED",
        "paper_executor_called": True, "paper_notional_usdt": notional,
        "sent": False, "send_attempted": False, "exchange_executor_called": False,
    }
    for field in ("reasons", "warnings"):
        if field in decision:
            expected[field] = []
    return _projection_bytes(decision) == _projection_bytes(expected)


def epoch_entry_projections_match(context, positions, signals, events):
    """Check derived Redis histories against the ordered, validated disk ledger.

    Never use the short display reference as identity. A retained suffix
    cannot prove the entire epoch, even when its last receipt is valid.
    """
    if len(positions) > 5000 or len(signals) != len(positions):
        return False
    entries = []
    for event in events:
        if not epoch_observation_scope_matches(event, context.epoch_id):
            return False
        if event.get("event_type") == "SIGNAL":
            entries.append(event)
        elif not _epoch_scanner_denial(context, event):
            return False
    if len(entries) != len(positions):
        return False
    for position, signal, event in zip(positions, signals, entries):
        if not isinstance(signal, dict) or not epoch_signal_event_matches(event, context.epoch_id):
            return False
        plan = position["raw_plan"]
        trade_id = position["trade_id"]
        if (
            position.get("epoch_projection_sha256") != epoch_projection_digest(signal, event)
            or event.get("trade_id") != (signal.get("id") or trade_id)
            or any(row.get("execution_mode") != "PAPER" or row.get("paper_epoch_id") != context.epoch_id
                   for row in (signal, event))
        ):
            return False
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
        # A matching hash binds the bytes, not the meaning of the claims.
        # Compare JSON rather than Python equality (True == 1 == 1.0).
        if _projection_bytes(rebuilt) != _projection_bytes(plan):
            return False
        for field in ("symbol", "setup", "side", "entry", "stop", "tp50", "risk_pct"):
            if type(event.get(field)) is not type(signal.get(field)) or event.get(field) != signal.get(field):
                return False
        identities = {
            "signal_id": plan["payload"]["signal_id"],
            "signal_identity_version": signal["signal_identity_version"],
            "signal_identity_provenance": signal["signal_identity_provenance"],
            "signal_ts": signal["signal_ts"],
            "timeframe": signal["timeframe"],
            "ny_date": signal["ny_date"],
            "idempotency_key": plan["idempotency_key"],
            "paper_notional_usdt": plan["capital_allocated"],
        }
        for row in (signal, event):
            for part in (row, row.get("metadata", {}), row.get("context", {})):
                if any(key in part and _projection_bytes(part[key]) != _projection_bytes(value)
                       for key, value in identities.items()):
                    return False
        decision = event["execution_decision"]
        if (decision["idempotency_key"] != plan["idempotency_key"]
                or decision["paper_notional_usdt"] != plan["capital_allocated"]):
            return False
    return True
