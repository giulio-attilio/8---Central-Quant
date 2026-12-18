# outcome_evaluator.py
# CENTRAL QUANT — OUTCOME EVALUATOR V1
# Versão: 2026-07-04-OUTCOME-EVALUATOR-V1
#
# Objetivo:
# - Avaliar trades PAPER fechados pelo Paper Lifecycle.
# - Gerar resultado estatístico por bot/setup/símbolo/lado.
# - Marcar posição como outcome_evaluated=true.
# - Registrar eventos em JSONL.
#
# Arquivo:
#   /opt/render/project/src/outcome_evaluator.py

import os
import json
import hashlib
import time
from pathlib import Path
from datetime import datetime
from typing import Any, Dict, Optional

from paper_state_storage import (
    PAPER_STATE_LOCK,
    append_paper_text,
    ensure_paper_data_dir,
    open_paper_text,
    paper_data_mount_verified,
    paper_file_exists,
    read_paper_text,
    read_paper_positions_state,
    resolve_paper_data_dir,
    write_json_atomically,
)

try:
    from trade_registry import (
        closed_trade_identity_state as _registry_closed_trade_identity_state,
        merge_closed_trade_records as _registry_merge_closed_trade_records,
    )
    CLOSED_IDENTITY_HELPERS_AVAILABLE = True
except Exception as _closed_identity_import_exc:
    _registry_closed_trade_identity_state = None
    _registry_merge_closed_trade_records = None
    CLOSED_IDENTITY_HELPERS_AVAILABLE = False
    CLOSED_IDENTITY_IMPORT_ERROR = type(_closed_identity_import_exc).__name__

try:
    from falcon_paper_epoch_registry import (
        epoch_json_loads,
        falcon_paper_epoch_isolation_required,
        falcon_paper_epoch_modes_are_paper,
        falcon_paper_epoch_stop_is_consistent,
        load_configured_active_falcon_paper_epoch_context,
    )
except Exception:
    falcon_paper_epoch_isolation_required = None
    falcon_paper_epoch_modes_are_paper = None
    falcon_paper_epoch_stop_is_consistent = None
    load_configured_active_falcon_paper_epoch_context = None


VERSION = "2026-07-04-OUTCOME-EVALUATOR-V1"
CLOSED_EXECUTION_MARKER_VERSION = (
    "2026-07-23-OUTCOME-EVALUATOR-CLOSED-EXECUTION-IDENTITY-V1"
)

DATA_DIR = resolve_paper_data_dir(__file__)
ensure_paper_data_dir(DATA_DIR)

PAPER_POSITIONS_FILE = DATA_DIR / "paper_integrated_positions.json"
OUTCOME_LOG_FILE = DATA_DIR / "outcome_evaluator_log.jsonl"
OUTCOME_STATS_FILE = DATA_DIR / "outcome_stats.json"
_FALCON_PAPER_EPOCH_OUTCOME_LOG_MAX_BYTES = 16 * 1024 * 1024

OUTCOME_EVALUATOR_ENABLED = os.getenv("CENTRAL_OUTCOME_EVALUATOR_ENABLED", "true").lower() == "true"


def _falcon_paper_epoch_selection_present() -> bool:
    if not callable(falcon_paper_epoch_isolation_required):
        return True
    return falcon_paper_epoch_isolation_required(data_root=DATA_DIR)


def _is_quarantined_legacy_falcon_position(position: Any) -> bool:
    return (
        isinstance(position, dict)
        and str(position.get("bot") or "").strip().upper() == "FALCON"
        and _falcon_paper_epoch_selection_present()
    )


def _is_falcon_paper_epoch_position(position: Any, epoch_id: str) -> bool:
    return (
        isinstance(position, dict)
        and str(position.get("bot") or "").strip().upper() == "FALCON"
        and callable(falcon_paper_epoch_modes_are_paper)
        and falcon_paper_epoch_modes_are_paper(position)
        and isinstance(epoch_id, str)
        and bool(epoch_id.strip())
        and position.get("paper_epoch_id") == epoch_id
    )


def _falcon_epoch_nested_modes_are_compatible(record: Any) -> bool:
    """Allow older outcomes without mode fields, but reject explicit conflicts."""
    if not isinstance(record, dict):
        return False
    metadata = record.get("metadata")
    containers = (record, metadata if isinstance(metadata, dict) else {})
    has_declared_mode = any(
        value is not None and str(value).strip()
        for container in containers
        for field in ("mode", "execution_mode", "registry_mode")
        for value in (container.get(field),)
    )
    if not has_declared_mode:
        return True
    return bool(
        callable(falcon_paper_epoch_modes_are_paper)
        and falcon_paper_epoch_modes_are_paper(record)
    )


def _falcon_epoch_outcome_stats_are_valid(stats: Any, epoch_id: str) -> bool:
    if not isinstance(stats, dict) or stats.get("falcon_paper_epoch_id") != epoch_id:
        return False
    by_bot = stats.get("by_bot", {})
    if not isinstance(by_bot, dict) or any(
        str(bot).strip().upper() != "FALCON" for bot in by_bot
    ):
        return False
    for field in ("evaluated_trade_ids", "evaluated_closed_execution_keys"):
        values = stats.get(field, [])
        if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
            return False
    markers = stats.get("evaluated_closed_executions", [])
    if not isinstance(markers, list):
        return False
    for marker in markers:
        if not isinstance(marker, dict):
            return False
        identity_record = marker.get("identity_record")
        if (
            not isinstance(identity_record, dict)
            or str(identity_record.get("bot") or "").strip().upper() != "FALCON"
        ):
            return False
    return True


def _now_br() -> str:
    return datetime.now().strftime("%d/%m/%Y %H:%M:%S")


def _read_json(path: Path, default: Any) -> Any:
    if not paper_data_mount_verified(path):
        return default
    try:
        if not paper_file_exists(path):
            return default
        return json.loads(read_paper_text(path, encoding="utf-8"))
    except Exception:
        return default


def _read_state_json(
    path: Path, default: Any, *, required: bool = False
) -> Any:
    """Read mutable PAPER state strictly so corruption is never treated as empty."""
    if not paper_data_mount_verified(path):
        raise OSError("PAPER_DATA_MOUNT_NOT_VERIFIED")
    if required:
        # A required position ledger disappearing after a presence check is an
        # error, not an empty portfolio that may later be written back.
        decode = epoch_json_loads if path.parent.parent.name == "paper_epochs" else json.loads
        return decode(read_paper_text(path, encoding="utf-8"))
    if not paper_file_exists(path):
        return default
    return json.loads(read_paper_text(path, encoding="utf-8"))


def _write_json(path: Path, payload: Any) -> bool:
    return write_json_atomically(path, payload)


def _append_jsonl(path: Path, payload: Dict[str, Any]) -> None:
    if not paper_data_mount_verified(DATA_DIR) or not paper_data_mount_verified(path):
        raise OSError("PAPER_DATA_MOUNT_NOT_VERIFIED")
    append_paper_text(
        path,
        json.dumps(payload, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def _outcome_event_id(outcome: Dict[str, Any]) -> str:
    identity = str(
        outcome.get("closed_execution_key") or outcome.get("trade_id") or ""
    ).strip()
    if not identity:
        raise ValueError("closed outcome is missing a stable identity")
    epoch_id = outcome.get("paper_epoch_id")
    epoch_scope = (
        f"|PAPER_EPOCH|{epoch_id}"
        if isinstance(epoch_id, str) and epoch_id.strip()
        else ""
    )
    source = f"{VERSION}|PAPER_OUTCOME_EVALUATED{epoch_scope}|{identity}"
    return hashlib.sha256(source.encode("utf-8")).hexdigest()


def _existing_outcome_event_ids(
    path: Path, *, expected_epoch_id: str | None = None
) -> set[str]:
    """Read event IDs once per evaluation, deriving IDs for legacy rows too."""
    if not paper_data_mount_verified(path):
        raise OSError("PAPER_DATA_MOUNT_NOT_VERIFIED")
    if expected_epoch_id is not None:
        events = _read_falcon_paper_epoch_outcome_log(path, expected_epoch_id)
        return {event["event_id"] for event in events}
    if not paper_file_exists(path):
        return set()
    event_ids = set()
    with open_paper_text(path, "r", encoding="utf-8") as handle:
        for line in handle:
            try:
                event = json.loads(line)
            except Exception:
                if expected_epoch_id is not None:
                    raise ValueError("FALCON_PAPER_EPOCH_OUTCOME_LOG_INVALID")
                continue
            if not isinstance(event, dict):
                if expected_epoch_id is not None:
                    raise ValueError("FALCON_PAPER_EPOCH_OUTCOME_LOG_INVALID")
                continue
            if expected_epoch_id is not None:
                outcome = event.get("outcome")
                if (
                    event.get("event") != "PAPER_OUTCOME_EVALUATED"
                    or event.get("paper_epoch_id") != expected_epoch_id
                    or event.get("mode") != "PAPER"
                    or str(event.get("bot") or "").strip().upper() != "FALCON"
                    or not isinstance(outcome, dict)
                    or str(outcome.get("bot") or "").strip().upper() != "FALCON"
                    or outcome.get("paper_epoch_id") != expected_epoch_id
                ):
                    raise ValueError("FALCON_PAPER_EPOCH_OUTCOME_LOG_OWNERSHIP_INVALID")
            event_id = event.get("event_id")
            if isinstance(event_id, str) and event_id:
                event_ids.add(event_id)
                continue
            outcome = event.get("outcome")
            if event.get("event") == "PAPER_OUTCOME_EVALUATED" and isinstance(
                outcome, dict
            ):
                try:
                    event_ids.add(_outcome_event_id(outcome))
                except Exception:
                    if expected_epoch_id is not None:
                        raise ValueError("FALCON_PAPER_EPOCH_OUTCOME_LOG_INVALID")
                    continue
    return event_ids


def _read_falcon_paper_epoch_outcome_log(path: Path, epoch_id: str, *, for_http=False) -> list[dict[str, Any]]:
    """Read a bounded epoch-only log and fail closed on corrupt or foreign rows."""
    if not isinstance(epoch_id, str) or not epoch_id.strip():
        raise ValueError("FALCON_PAPER_EPOCH_ID_REQUIRED")
    if not paper_data_mount_verified(path):
        raise OSError("PAPER_DATA_MOUNT_NOT_VERIFIED")
    if not paper_file_exists(path):
        raise FileNotFoundError("FALCON_PAPER_EPOCH_OUTCOME_LOG_MISSING")
    text = read_paper_text(
        path,
        encoding="utf-8",
        max_bytes=_FALCON_PAPER_EPOCH_OUTCOME_LOG_MAX_BYTES,
    )
    if text and not text.endswith("\n"):
        raise ValueError("FALCON_PAPER_EPOCH_OUTCOME_LOG_UNTERMINATED")
    events = []
    seen_event_ids = set()
    for line in text.splitlines():
        try:
            event = epoch_json_loads(line)
        except Exception as exc:
            raise ValueError("FALCON_PAPER_EPOCH_OUTCOME_LOG_INVALID") from exc
        outcome = event.get("outcome") if isinstance(event, dict) else None
        if (
            not isinstance(event, dict)
            or event.get("event") != "PAPER_OUTCOME_EVALUATED"
            or event.get("paper_epoch_id") != epoch_id
            or event.get("mode") != "PAPER"
            or not callable(falcon_paper_epoch_modes_are_paper)
            or not falcon_paper_epoch_modes_are_paper(event)
            or str(event.get("bot") or "").strip().upper() != "FALCON"
            or not isinstance(outcome, dict)
            or str(outcome.get("bot") or "").strip().upper() != "FALCON"
            or outcome.get("paper_epoch_id") != epoch_id
            or not _falcon_epoch_nested_modes_are_compatible(outcome)
        ):
            raise ValueError("FALCON_PAPER_EPOCH_OUTCOME_LOG_OWNERSHIP_INVALID")
        event_id = event.get("event_id")
        try:
            expected_event_id = _outcome_event_id(outcome)
        except Exception as exc:
            raise ValueError("FALCON_PAPER_EPOCH_OUTCOME_LOG_EVENT_ID_INVALID") from exc
        if (
            not isinstance(event_id, str)
            or event_id != expected_event_id
            or event_id in seen_event_ids
        ):
            raise ValueError("FALCON_PAPER_EPOCH_OUTCOME_LOG_EVENT_ID_INVALID")
        seen_event_ids.add(event_id)
        events.append(event)
    return events


def _falcon_epoch_outcome_records_reconcile(
    positions: list[Any],
    stats: Dict[str, Any],
    events: list[Dict[str, Any]],
    epoch_id: str,
) -> bool:
    """Require evaluated stats, durable events, and closed positions to agree."""
    markers = stats.get("evaluated_closed_executions")
    if not isinstance(markers, list):
        return False

    marker_event_ids = set()
    ordered_marker_event_ids = []
    marker_trade_ids = []
    marker_execution_keys = []
    for marker in markers:
        if not isinstance(marker, dict):
            return False
        canonical_key = marker.get("canonical_key")
        trade_id = marker.get("trade_id")
        if not isinstance(canonical_key, str) or not canonical_key.strip():
            return False
        if not isinstance(trade_id, str) or not trade_id.strip():
            return False
        marker_event_id = _outcome_event_id(
            {
                "trade_id": trade_id,
                "closed_execution_key": canonical_key,
                "paper_epoch_id": epoch_id,
            }
        )
        if marker_event_id in marker_event_ids:
            return False
        marker_event_ids.add(marker_event_id)
        ordered_marker_event_ids.append(marker_event_id)
        marker_trade_ids.append(trade_id.strip())
        marker_execution_keys.append(canonical_key.strip())

    positions_by_event_id = {}
    pending_event_ids = set()
    ambiguous_ids = _legacy_marker_ambiguous_trade_ids(positions, stats)
    for position in positions:
        if not isinstance(position, dict) or position.get("status") != "CLOSED":
            continue
        identity = _closed_execution_identity(position)
        if not identity.get("ok") or identity.get("has_alias_conflict"):
            return False
        outcome = {
            "trade_id": str(position.get("trade_id") or ""),
            "closed_execution_key": identity.get("canonical_key"),
            "closed_execution_identity_kind": identity.get("identity_kind"),
            "bot": _key(position.get("bot")),
            "setup": _key(position.get("setup")),
            "symbol": _key(position.get("symbol")),
            "side": _key(position.get("side")),
            "entry": position.get("entry"),
            "exit_price": position.get("exit_price"),
            "pnl_pct": _safe_float(position.get("pnl_pct")),
            "r_result": _safe_float(position.get("r_result")),
            "tp50_hit": bool(position.get("tp50_hit")),
            "breakeven": bool(position.get("breakeven")),
            "close_reason": position.get("close_reason"),
            "opened_at": position.get("opened_at"),
            "closed_at": position.get("closed_at"),
            "source": "PAPER",
            "paper_epoch_id": epoch_id,
            "evaluated_at": position.get("outcome_evaluated_at"),
        }
        event_id = _outcome_event_id(outcome)
        if event_id in positions_by_event_id:
            return False
        positions_by_event_id[event_id] = outcome
        state = _closed_execution_evaluation_state(
            position, stats, ambiguous_ids
        )
        if position.get("outcome_evaluated") is True:
            if (position.get("outcome_version") != VERSION
                    or position.get("outcome_execution_key") != identity["canonical_key"]
                    or position.get("outcome_execution_identity_kind") != identity["identity_kind"]
                    or not isinstance(position.get("outcome_evaluated_at"), str)
                    or not position["outcome_evaluated_at"].strip()):
                return False
        elif (state.get("status") != "PENDING" or event_id in marker_event_ids
              or any(field in position for field in ("outcome_version", "outcome_execution_key",
                     "outcome_execution_identity_kind", "outcome_evaluated_at"))):
            return False
        if state.get("status") == "ALREADY_EVALUATED":
            if (event_id not in marker_event_ids or "marker_index" not in state
                    or json.dumps(markers[state["marker_index"]], sort_keys=True, allow_nan=False)
                    != json.dumps(_closed_execution_marker(position, identity), sort_keys=True, allow_nan=False)):
                return False
        elif state.get("status") != "PENDING" or event_id in marker_event_ids:
            return False
        if state.get("status") == "PENDING":
            if position.get("outcome_evaluated") is True:
                pending_event_ids.add(event_id)

    if not marker_event_ids.issubset(positions_by_event_id):
        return False

    events_by_id = {event.get("event_id"): event for event in events}
    if len(events_by_id) != len(events):
        return False
    event_ids = set(events_by_id)
    if not marker_event_ids.issubset(event_ids):
        return False
    if not event_ids.issubset(marker_event_ids | pending_event_ids):
        return False

    compared_fields = (
        "trade_id",
        "closed_execution_key",
        "closed_execution_identity_kind",
        "bot",
        "setup",
        "symbol",
        "side",
        "entry",
        "exit_price",
        "pnl_pct",
        "r_result",
        "tp50_hit",
        "breakeven",
        "close_reason",
        "opened_at",
        "closed_at",
        "source",
        "paper_epoch_id",
        "evaluated_at",
    )
    for event_id, event in events_by_id.items():
        expected = positions_by_event_id.get(event_id)
        outcome = event.get("outcome")
        if event.get("version") != VERSION or not isinstance(expected, dict) or not isinstance(outcome, dict):
            return False
        if any(
            type(outcome.get(field)) is not type(expected.get(field))
            or outcome.get(field) != expected.get(field)
            for field in compared_fields
        ):
            return False

    replayed = {
        "global": _empty_bucket(),
        "by_bot": {},
        "by_setup": {},
        "by_symbol": {},
        "by_side": {},
    }
    for marker_index, event_id in enumerate(ordered_marker_event_ids):
        event = events_by_id.get(event_id)
        outcome = event.get("outcome") if isinstance(event, dict) else None
        if (
            not isinstance(outcome, dict)
            or str(outcome.get("trade_id") or "").strip()
            != marker_trade_ids[marker_index]
            or str(outcome.get("closed_execution_key") or "").strip()
            != marker_execution_keys[marker_index]
        ):
            return False
        replayed["global"] = _update_bucket(replayed["global"], outcome)
        for group_name, field_name in (
            ("by_bot", "bot"),
            ("by_setup", "setup"),
            ("by_symbol", "symbol"),
            ("by_side", "side"),
        ):
            group_key = _key(outcome.get(field_name))
            group = replayed[group_name].setdefault(group_key, _empty_bucket())
            replayed[group_name][group_key] = _update_bucket(group, outcome)

    if stats.get("evaluated_trade_ids", []) != list(dict.fromkeys(marker_trade_ids)):
        return False
    if stats.get("evaluated_closed_execution_keys", []) != list(
        dict.fromkeys(marker_execution_keys)
    ):
        return False

    def _exact_json_match(left: Any, right: Any) -> bool:
        try:
            return json.dumps(
                left,
                ensure_ascii=False,
                allow_nan=False,
                sort_keys=True,
                separators=(",", ":"),
            ) == json.dumps(
                right,
                ensure_ascii=False,
                allow_nan=False,
                sort_keys=True,
                separators=(",", ":"),
            )
        except (TypeError, ValueError):
            return False

    actual_global = stats.get("global", _empty_bucket())
    if not isinstance(actual_global, dict) or not _exact_json_match(
        actual_global, replayed["global"]
    ):
        return False
    for group_name in ("by_bot", "by_setup", "by_symbol", "by_side"):
        actual_group = stats.get(group_name, {})
        if not isinstance(actual_group, dict) or not _exact_json_match(
            actual_group, replayed[group_name]
        ):
            return False
    return True


def require_reconciled_falcon_epoch_results(context, positions, *, for_http=False):
    """Admission/reports hold PAPER_STATE_LOCK; HTTP rechecks versions after this read."""
    epoch_id = context.epoch_id
    stats = _read_state_json(context.state_path("outcome_stats"), {}, required=True)
    events = _read_falcon_paper_epoch_outcome_log(context.state_path("outcome_log"), epoch_id, for_http=for_http)
    closed = [row for row in positions if row["status"] == "CLOSED"]
    if (
        not _falcon_epoch_outcome_stats_are_valid(stats, epoch_id)
        or not _falcon_epoch_outcome_records_reconcile(positions, stats, events, epoch_id)
        or len(events) != len(closed)
        or len(stats["evaluated_closed_executions"]) != len(closed)
        or any(row.get("outcome_evaluated") is not True for row in closed)
        or not _epoch_http_markers_complete(epoch_id, positions, stats, events)
    ):
        raise ValueError("FALCON_PAPER_EPOCH_OUTCOME_RECONCILIATION_INVALID")


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except Exception:
        return default


def _key(value: Any) -> str:
    return str(value or "UNKNOWN").upper().strip()


def _closed_execution_identity_projection(
    trade: Dict[str, Any]
) -> Dict[str, Any]:
    """Remove evaluator-owned fields before deriving immutable identity."""
    projected = dict(trade) if isinstance(trade, dict) else {}
    for field in (
        "outcome_evaluated",
        "outcome_evaluated_at",
        "outcome_version",
        "outcome_execution_key",
        "outcome_execution_identity_kind",
    ):
        projected.pop(field, None)
    return projected


def _closed_execution_identity(trade: Dict[str, Any]) -> Dict[str, Any]:
    if not CLOSED_IDENTITY_HELPERS_AVAILABLE or not callable(
        _registry_closed_trade_identity_state
    ):
        return {
            "ok": False,
            "reason": "CLOSED_IDENTITY_HELPER_UNAVAILABLE",
            "error_type": globals().get(
                "CLOSED_IDENTITY_IMPORT_ERROR", "HELPER_UNAVAILABLE"
            ),
        }
    try:
        state = _registry_closed_trade_identity_state(
            _closed_execution_identity_projection(trade)
        )
    except Exception as exc:
        return {
            "ok": False,
            "reason": "CLOSED_IDENTITY_HELPER_ERROR",
            "error_type": type(exc).__name__,
        }
    if not isinstance(state, dict) or not str(
        state.get("canonical_key") or ""
    ).strip():
        return {
            "ok": False,
            "reason": "CLOSED_IDENTITY_UNAVAILABLE",
        }
    return {
        "ok": True,
        "state": state,
        "canonical_key": str(state.get("canonical_key") or "").strip(),
        "identity_kind": str(state.get("identity_kind") or "UNKNOWN"),
        "has_alias_conflict": bool(state.get("has_alias_conflict")),
        "alias_conflicts": list(state.get("alias_conflicts") or []),
    }


def _closed_execution_marker_record(
    trade: Dict[str, Any], identity: Dict[str, Any]
) -> Dict[str, Any]:
    """Persist only the identity fields required to prove a future retry."""
    state = identity.get("state") if isinstance(identity, dict) else {}
    state = state if isinstance(state, dict) else {}
    legacy = state.get("legacy_fallback")
    legacy = legacy if isinstance(legacy, dict) else {}
    marker_record = {"status": "CLOSED"}
    for field in (
        "trade_id",
        "registry_mode",
        "execution_mode",
        "opened_at",
        "closed_at",
        "entry",
        "qty",
        "bot",
        "setup",
        "symbol",
        "side",
    ):
        value = legacy.get(field)
        if value not in (None, "", "UNKNOWN"):
            marker_record[field] = value

    strong = state.get("strong_identity")
    strong = strong if isinstance(strong, dict) else {}
    for field in ("lifecycle_id", "client_order_id", "order_id"):
        value = strong.get(field)
        if value not in (None, ""):
            marker_record[field] = value

    for specific in state.get("specific_identity_states") or []:
        if not isinstance(specific, dict) or specific.get("conflict"):
            continue
        field = str(specific.get("field") or "").strip()
        value = specific.get("value")
        if field and value not in (None, ""):
            marker_record[field] = value

    # A source may expose a useful identity field that is not needed by the
    # canonical helper today. Preserve no metadata or arbitrary payload here.
    if not marker_record.get("trade_id"):
        marker_record["trade_id"] = str(trade.get("trade_id") or "").strip()
    return marker_record


def _closed_execution_marker(
    trade: Dict[str, Any], identity: Dict[str, Any]
) -> Dict[str, Any]:
    return {
        "version": CLOSED_EXECUTION_MARKER_VERSION,
        "canonical_key": identity.get("canonical_key"),
        "identity_kind": identity.get("identity_kind"),
        "trade_id": str(trade.get("trade_id") or "").strip(),
        "identity_record": _closed_execution_marker_record(trade, identity),
    }


def _closed_execution_relation(
    candidate: Dict[str, Any], marker_record: Dict[str, Any]
) -> Dict[str, Any]:
    if not callable(_registry_merge_closed_trade_records):
        return {
            "relation": "ERROR",
            "reason": "CLOSED_IDENTITY_HELPER_UNAVAILABLE",
        }
    try:
        merged = _registry_merge_closed_trade_records(
            [
                _closed_execution_identity_projection(candidate),
                _closed_execution_identity_projection(marker_record),
            ],
            sources=["outcome_candidate", "outcome_marker"],
        )
    except Exception as exc:
        return {
            "relation": "ERROR",
            "reason": "CLOSED_IDENTITY_MERGE_ERROR",
            "error_type": type(exc).__name__,
        }
    records = (
        merged.get("records")
        if isinstance(merged, dict) and isinstance(merged.get("records"), list)
        else []
    )
    diagnostics = (
        merged.get("diagnostics")
        if isinstance(merged, dict)
        and isinstance(merged.get("diagnostics"), dict)
        else {}
    )
    if diagnostics.get("safe_to_commit") is True and len(records) == 1:
        return {"relation": "EQUIVALENT", "reason": "SAME_CLOSED_EXECUTION"}

    candidate_identity = _closed_execution_identity(candidate)
    marker_identity = _closed_execution_identity(marker_record)
    if not candidate_identity.get("ok") or not marker_identity.get("ok"):
        return {
            "relation": "ERROR",
            "reason": "CLOSED_IDENTITY_RELATION_UNAVAILABLE",
        }
    candidate_state = candidate_identity.get("state") or {}
    marker_state = marker_identity.get("state") or {}
    shared_tokens = set(candidate_state.get("merge_tokens") or []) & set(
        marker_state.get("merge_tokens") or []
    )
    same_key = bool(
        candidate_identity.get("canonical_key")
        and candidate_identity.get("canonical_key")
        == marker_identity.get("canonical_key")
    )
    if same_key or shared_tokens:
        return {
            "relation": "CONFLICT",
            "reason": "CLOSED_EXECUTION_IDENTITY_CONFLICT",
        }
    return {"relation": "DISTINCT", "reason": "DISTINCT_CLOSED_EXECUTION"}


def _closed_execution_evaluation_state(
    trade: Dict[str, Any],
    stats: Dict[str, Any],
    legacy_ambiguous_trade_ids: Optional[set] = None,
) -> Dict[str, Any]:
    identity = _closed_execution_identity(trade)
    if not identity.get("ok"):
        return {
            "status": "BLOCKED",
            "reason": identity.get("reason"),
            "identity": identity,
        }
    if identity.get("has_alias_conflict"):
        return {
            "status": "BLOCKED",
            "reason": "CLOSED_EXECUTION_IDENTITY_ALIAS_CONFLICT",
            "identity": identity,
        }

    markers = stats.get("evaluated_closed_executions") or []
    for marker_index, marker in enumerate(markers):
        if not isinstance(marker, dict):
            continue
        if (
            str(marker.get("canonical_key") or "")
            == identity.get("canonical_key")
            and str(marker.get("identity_kind") or "")
            == identity.get("identity_kind")
            and identity.get("identity_kind")
            in {
                "LEGACY_FALLBACK",
                "LEGACY_INCOMPLETE_EXACT_ONLY",
                "PARTIAL_STRONG_IDENTITY",
            }
        ):
            return {
                "status": "ALREADY_EVALUATED",
                "reason": "CLOSED_EXECUTION_ALREADY_EVALUATED",
                "identity": identity,
                "marker_index": marker_index,
            }
        marker_record = marker.get("identity_record")
        if not isinstance(marker_record, dict):
            continue
        relation = _closed_execution_relation(trade, marker_record)
        if relation.get("relation") == "EQUIVALENT":
            return {
                "status": "ALREADY_EVALUATED",
                "reason": "CLOSED_EXECUTION_ALREADY_EVALUATED",
                "identity": identity,
                "marker_index": marker_index,
            }
        if relation.get("relation") in {"CONFLICT", "ERROR"}:
            return {
                "status": "BLOCKED",
                "reason": (
                    "CLOSED_EXECUTION_MARKER_CONFLICT"
                    if relation.get("relation") == "CONFLICT"
                    else relation.get("reason")
                ),
                "identity": identity,
                "marker_index": marker_index,
                "relation": relation,
            }

    # V1 compatibility: a bare trade_id marker remains authoritative only for
    # records that themselves lack strong/specific execution identity. It must
    # never hide a later lifecycle/order-owned execution with the same trade_id.
    legacy_identity_kinds = {
        "LEGACY_FALLBACK",
        "LEGACY_INCOMPLETE_EXACT_ONLY",
    }
    trade_id = str(trade.get("trade_id") or "")
    legacy_ids = {
        str(item)
        for item in (stats.get("evaluated_trade_ids") or [])
        if item is not None
    }
    scoped_marker_exists = any(
        isinstance(marker, dict)
        and str(marker.get("trade_id") or "") == trade_id
        for marker in markers
    )
    if trade_id in set(legacy_ambiguous_trade_ids or set()):
        return {
            "status": "BLOCKED",
            "reason": "LEGACY_TRADE_ID_MARKER_AMBIGUOUS",
            "identity": identity,
            "legacy_marker": True,
        }
    if (
        identity.get("identity_kind") in legacy_identity_kinds
        and trade_id in legacy_ids
        and not scoped_marker_exists
    ):
        return {
            "status": "ALREADY_EVALUATED",
            "reason": "LEGACY_TRADE_ID_MARKER_MATCH",
            "identity": identity,
            "legacy_marker": True,
        }
    return {
        "status": "PENDING",
        "reason": "CLOSED_EXECUTION_NOT_EVALUATED",
        "identity": identity,
    }


def _legacy_marker_ambiguous_trade_ids(
    positions: Any, stats: Dict[str, Any]
) -> set:
    legacy_ids = {
        str(item)
        for item in (stats.get("evaluated_trade_ids") or [])
        if item is not None
    }
    scoped_ids = {
        str(marker.get("trade_id") or "")
        for marker in (stats.get("evaluated_closed_executions") or [])
        if isinstance(marker, dict)
    }
    identities_by_trade_id: Dict[str, set] = {}
    for trade in positions if isinstance(positions, list) else []:
        if not isinstance(trade, dict) or trade.get("status") != "CLOSED":
            continue
        trade_id = str(trade.get("trade_id") or "")
        if not trade_id or trade_id not in legacy_ids or trade_id in scoped_ids:
            continue
        identity = _closed_execution_identity(trade)
        if (
            identity.get("ok")
            and identity.get("identity_kind")
            in {"LEGACY_FALLBACK", "LEGACY_INCOMPLETE_EXACT_ONLY"}
        ):
            identities_by_trade_id.setdefault(trade_id, set()).add(
                str(identity.get("canonical_key") or "")
            )
    return {
        trade_id
        for trade_id, identities in identities_by_trade_id.items()
        if len(identities) > 1
    }


def _empty_bucket() -> Dict[str, Any]:
    return {
        "trades": 0,
        "wins": 0,
        "losses": 0,
        "breakeven": 0,
        "tp50_hits": 0,
        "pnl_total_pct": 0.0,
        "pnl_avg_pct": 0.0,
        "r_total": 0.0,
        "r_avg": 0.0,
        "win_rate_pct": 0.0,
        "tp50_hit_rate_pct": 0.0,
        "best_trade_pct": None,
        "worst_trade_pct": None,
        "last_trade_at": None,
    }


def _update_bucket(bucket: Dict[str, Any], trade: Dict[str, Any]) -> Dict[str, Any]:
    pnl = _safe_float(trade.get("pnl_pct"))
    r = _safe_float(trade.get("r_result"))

    bucket["trades"] = int(bucket.get("trades", 0)) + 1

    if pnl > 0:
        bucket["wins"] = int(bucket.get("wins", 0)) + 1
    elif pnl < 0:
        bucket["losses"] = int(bucket.get("losses", 0)) + 1
    else:
        bucket["breakeven"] = int(bucket.get("breakeven", 0)) + 1

    if trade.get("tp50_hit"):
        bucket["tp50_hits"] = int(bucket.get("tp50_hits", 0)) + 1

    bucket["pnl_total_pct"] = round(_safe_float(bucket.get("pnl_total_pct")) + pnl, 4)
    bucket["r_total"] = round(_safe_float(bucket.get("r_total")) + r, 4)

    trades = max(1, int(bucket.get("trades", 1)))
    bucket["pnl_avg_pct"] = round(bucket["pnl_total_pct"] / trades, 4)
    bucket["r_avg"] = round(bucket["r_total"] / trades, 4)
    bucket["win_rate_pct"] = round((int(bucket.get("wins", 0)) / trades) * 100, 2)
    bucket["tp50_hit_rate_pct"] = round((int(bucket.get("tp50_hits", 0)) / trades) * 100, 2)

    if bucket.get("best_trade_pct") is None or pnl > _safe_float(bucket.get("best_trade_pct")):
        bucket["best_trade_pct"] = pnl
    if bucket.get("worst_trade_pct") is None or pnl < _safe_float(bucket.get("worst_trade_pct")):
        bucket["worst_trade_pct"] = pnl

    bucket["last_trade_at"] = trade.get("closed_at") or _now_br()
    return bucket


def outcome_evaluator_health(*, for_http=False) -> Dict[str, Any]:
    positions, state_files_status = read_paper_positions_state(PAPER_POSITIONS_FILE)
    positions_path_verified = paper_data_mount_verified(PAPER_POSITIONS_FILE)
    stats_path_verified = paper_data_mount_verified(OUTCOME_STATS_FILE)
    mount_verified = (
        paper_data_mount_verified(DATA_DIR)
        and positions_path_verified
        and stats_path_verified
    )
    # Presence is informational; contents are trusted only when the path guard passes.
    try:
        state_files_present = paper_file_exists(PAPER_POSITIONS_FILE)
    except OSError:
        state_files_present = False
        state_files_status = "PAPER_DATA_MOUNT_NOT_VERIFIED"
    state_files_valid = state_files_status == "PAPER_STATE_FILES_PRESENT"
    if not state_files_valid:
        positions = []
    epoch_configured = _falcon_paper_epoch_selection_present()
    closed = [
        p for p in positions
        if isinstance(p, dict)
        and p.get("status") == "CLOSED"
        and not _is_quarantined_legacy_falcon_position(p)
    ]
    stats = _read_json(
        OUTCOME_STATS_FILE,
        {
            "evaluated_trade_ids": [],
            "evaluated_closed_execution_keys": [],
            "evaluated_closed_executions": [],
        },
    ) if mount_verified else {}
    stats = stats if isinstance(stats, dict) else {}
    legacy_ambiguous_trade_ids = _legacy_marker_ambiguous_trade_ids(
        positions, stats
    )
    pending = []
    identity_blocked = []
    for trade in closed:
        evaluation_state = _closed_execution_evaluation_state(
            trade, stats, legacy_ambiguous_trade_ids
        )
        if evaluation_state.get("status") == "BLOCKED":
            identity_blocked.append(trade)
        elif (
            not trade.get("outcome_evaluated")
            and evaluation_state.get("status") == "PENDING"
        ):
            pending.append(trade)

    epoch_context = None
    epoch_state_status = "NOT_CONFIGURED"
    epoch_state_valid = not epoch_configured
    epoch_closed = []
    epoch_pending = []
    epoch_identity_blocked = []
    epoch_stats = {}
    if epoch_configured:
        try:
            if not callable(load_configured_active_falcon_paper_epoch_context):
                raise ImportError("FALCON_PAPER_EPOCH_HELPER_UNAVAILABLE")
            epoch_context = load_configured_active_falcon_paper_epoch_context(
                data_root=DATA_DIR
            )
            if epoch_context is None:
                epoch_state_status = "FALCON_PAPER_EPOCH_CONTEXT_UNAVAILABLE"
            else:
                epoch_positions_path = epoch_context.state_path("paper_positions")
                epoch_stats_path = epoch_context.state_path("outcome_stats")
                epoch_log_path = epoch_context.state_path("outcome_log")
                epoch_positions, epoch_state_status = read_paper_positions_state(
                    epoch_positions_path
                )
                epoch_state_valid = (
                    epoch_state_status == "PAPER_STATE_FILES_PRESENT"
                    and isinstance(epoch_positions, list)
                    and all(
                        _is_falcon_paper_epoch_position(pos, epoch_context.epoch_id)
                        and callable(falcon_paper_epoch_stop_is_consistent)
                        and falcon_paper_epoch_stop_is_consistent(pos)
                        for pos in epoch_positions
                    )
                    and paper_data_mount_verified(epoch_stats_path)
                    and paper_data_mount_verified(epoch_log_path)
                )
                if epoch_state_status == "PAPER_STATE_FILES_PRESENT" and not epoch_state_valid:
                    epoch_state_status = "FALCON_PAPER_EPOCH_STATE_INVALID"
                if epoch_state_valid:
                    # Epoch stats are required durable state. Never turn a missing
                    # or malformed file into an empty, apparently healthy epoch.
                    epoch_stats = _read_json(epoch_stats_path, {})
                    if not _falcon_epoch_outcome_stats_are_valid(
                        epoch_stats, epoch_context.epoch_id
                    ):
                        epoch_stats = {}
                        epoch_state_valid = False
                        epoch_state_status = "FALCON_PAPER_EPOCH_OUTCOME_STATS_INVALID"
                    else:
                        try:
                            epoch_events = _read_falcon_paper_epoch_outcome_log(
                                epoch_log_path, epoch_context.epoch_id, for_http=for_http
                            )
                        except Exception:
                            epoch_state_valid = False
                            epoch_state_status = "FALCON_PAPER_EPOCH_OUTCOME_LOG_INVALID"
                        if epoch_state_valid and not _falcon_epoch_outcome_records_reconcile(
                            epoch_positions,
                            epoch_stats,
                            epoch_events,
                            epoch_context.epoch_id,
                        ):
                            epoch_state_valid = False
                            epoch_state_status = (
                                "FALCON_PAPER_EPOCH_OUTCOME_RECONCILIATION_INVALID"
                            )
                        # Only HTTP promises confirmed result counts. The manager
                        # must still see intermediate state to evaluate pending trades.
                        if for_http and epoch_state_valid and not _epoch_http_results_confirmed(
                            epoch_context, epoch_positions, epoch_stats, epoch_events
                        ):
                            epoch_state_valid = False
                            epoch_state_status = "FALCON_PAPER_EPOCH_STATS_UNCONFIRMED"
                        if epoch_state_valid:
                            epoch_closed = [
                                pos for pos in epoch_positions if pos.get("status") == "CLOSED"
                            ]
                            epoch_ambiguous_ids = _legacy_marker_ambiguous_trade_ids(
                                epoch_positions, epoch_stats
                            )
                            for trade in epoch_closed:
                                evaluation_state = _closed_execution_evaluation_state(
                                    trade, epoch_stats, epoch_ambiguous_ids
                                )
                                if evaluation_state.get("status") == "BLOCKED":
                                    epoch_identity_blocked.append(trade)
                                elif evaluation_state.get("status") == "PENDING":
                                    epoch_pending.append(trade)
        except Exception as exc:
            epoch_state_status = f"FALCON_PAPER_EPOCH_STATE_READ_FAILED:{type(exc).__name__}"
            epoch_state_valid = False

    route_ready = not epoch_configured or (
        epoch_context is not None and epoch_state_valid
    )

    return {
        "ok": bool((not OUTCOME_EVALUATOR_ENABLED and (not for_http or route_ready))
                   or (mount_verified and state_files_valid and route_ready)),
        "module": "outcome_evaluator",
        "loaded": True,
        "version": VERSION,
        "generated_at": _now_br(),
        "enabled": OUTCOME_EVALUATOR_ENABLED,
        "state_files_present": state_files_present,
        "state_files_valid": state_files_valid,
        "state_files_status": state_files_status,
        "data_mount_verified": mount_verified,
        "closed_positions": len(closed) + len(epoch_closed) if state_files_valid and route_ready else None,
        "pending_evaluation": len(pending) + len(epoch_pending) if state_files_valid and route_ready else None,
        "identity_blocked": len(identity_blocked) + len(epoch_identity_blocked) if state_files_valid and route_ready else None,
        "quarantined_legacy_falcon_closed_positions": sum(
            1 for pos in positions if _is_quarantined_legacy_falcon_position(pos)
            and pos.get("status") == "CLOSED"
        ) if state_files_valid else None,
        "falcon_paper_epoch_routing_status": epoch_state_status,
        "falcon_paper_epoch_routing_ready": bool(route_ready) if epoch_configured else None,
        "falcon_paper_epoch_id": getattr(epoch_context, "epoch_id", None) if epoch_context is not None else None,
        "falcon_paper_epoch_closed_positions": len(epoch_closed) if epoch_configured and epoch_state_valid else None,
        "falcon_paper_epoch_pending_evaluation": len(epoch_pending) if epoch_configured and epoch_state_valid else None,
        "falcon_paper_epoch_identity_blocked": len(epoch_identity_blocked) if epoch_configured and epoch_state_valid else None,
        "closed_identity_helpers_available": CLOSED_IDENTITY_HELPERS_AVAILABLE,
        "files": {
            "paper_positions": str(PAPER_POSITIONS_FILE),
            "outcome_log": str(OUTCOME_LOG_FILE),
            "outcome_stats": str(OUTCOME_STATS_FILE),
        },
        "notes": [
            "Outcome Evaluator V1 avalia trades PAPER fechados.",
            "Gera estatística por bot, setup, símbolo e lado.",
            "Próxima fase: alimentar Adaptive Weights.",
        ],
    }


def _evaluate_closed_paper_trades_locked(
    force: bool = False,
    *,
    positions_path: Path | None = None,
    stats_path: Path | None = None,
    log_path: Path | None = None,
    epoch_context=None,
) -> Dict[str, Any]:
    epoch_falcon_store = epoch_context is not None
    epoch_id = getattr(epoch_context, "epoch_id", None)
    if not OUTCOME_EVALUATOR_ENABLED:
        return {
            "ok": False,
            "status": "OUTCOME_EVALUATOR_DISABLED",
            "generated_at": _now_br(),
            "version": VERSION,
        }

    positions_path = Path(positions_path) if positions_path is not None else PAPER_POSITIONS_FILE
    stats_path = Path(stats_path) if stats_path is not None else OUTCOME_STATS_FILE
    log_path = Path(log_path) if log_path is not None else OUTCOME_LOG_FILE

    if not (
        paper_data_mount_verified(DATA_DIR)
        and paper_data_mount_verified(positions_path)
        and paper_data_mount_verified(stats_path)
        and paper_data_mount_verified(log_path)
    ):
        return {
            "ok": False,
            "status": "PAPER_DATA_MOUNT_NOT_VERIFIED",
            "generated_at": _now_br(),
            "version": VERSION,
        }

    default_stats = {
        "version": VERSION,
        "updated_at": None,
        "global": _empty_bucket(),
        "by_bot": {},
        "by_setup": {},
        "by_symbol": {},
        "by_side": {},
        "evaluated_trade_ids": [],
        "evaluated_closed_execution_keys": [],
        "evaluated_closed_executions": [],
    }
    try:
        positions_file_present = paper_file_exists(positions_path)
    except OSError:
        positions_file_present = False
    if not positions_file_present:
        return {
            "ok": False,
            "status": "PAPER_STATE_FILES_MISSING",
            "error_type": "MissingPaperPositions",
            "generated_at": _now_br(),
            "version": VERSION,
        }
    try:
        positions = _read_state_json(
            positions_path, [], required=True
        )
        stats = _read_state_json(
            stats_path,
            default_stats,
            required=paper_file_exists(stats_path),
        )
    except Exception as exc:
        return {
            "ok": False,
            "status": "OUTCOME_STATE_INVALID",
            "error_type": type(exc).__name__,
            "generated_at": _now_br(),
            "version": VERSION,
        }
    if not isinstance(positions, list) or not isinstance(stats, dict):
        return {
            "ok": False,
            "status": "OUTCOME_STATE_INVALID",
            "error_type": "InvalidStateSchema",
            "generated_at": _now_br(),
            "version": VERSION,
        }

    if epoch_falcon_store:
        if not isinstance(epoch_id, str) or not epoch_id.strip():
            return {
                "ok": False,
                "status": "FALCON_PAPER_EPOCH_ID_REQUIRED",
                "generated_at": _now_br(),
                "version": VERSION,
            }
        if not _falcon_epoch_outcome_stats_are_valid(stats, epoch_id):
            return {
                "ok": False,
                "status": "FALCON_PAPER_EPOCH_OUTCOME_STATS_INVALID",
                "generated_at": _now_br(),
                "version": VERSION,
            }
        if any(not _is_falcon_paper_epoch_position(pos, epoch_id) for pos in positions):
            return {
                "ok": False,
                "status": "FALCON_PAPER_EPOCH_STATE_OWNERSHIP_INVALID",
                "generated_at": _now_br(),
                "version": VERSION,
            }

        try:
            from paper_executor_integrated import epoch_snapshot_error

            error = epoch_snapshot_error(epoch_context, positions)
        except Exception:
            error = "FALCON_PAPER_EPOCH_SNAPSHOT_UNAVAILABLE"
        if error:
            return {
                "ok": False, "status": error, "generated_at": _now_br(),
                "version": VERSION,
            }
        try:
            events = _read_falcon_paper_epoch_outcome_log(log_path, epoch_id)
            reconciled = _falcon_epoch_outcome_records_reconcile(positions, stats, events, epoch_id)
        except Exception:
            reconciled = False
        if not reconciled:
            return {
                "ok": False, "status": "FALCON_PAPER_EPOCH_OUTCOME_RECONCILIATION_INVALID",
                "generated_at": _now_br(), "version": VERSION,
            }

    evaluated_ids = set(str(x) for x in stats.get("evaluated_trade_ids", []))
    evaluated_execution_keys = set(
        str(x)
        for x in stats.get("evaluated_closed_execution_keys", [])
        if x is not None
    )
    evaluated_now = []
    pending_outcome_events = []
    skipped = []
    quarantined_falcon_count = 0
    legacy_ambiguous_trade_ids = _legacy_marker_ambiguous_trade_ids(
        positions, stats
    )

    for pos in positions:
        if not isinstance(pos, dict):
            continue
        if pos.get("status") != "CLOSED":
            continue
        if epoch_falcon_store and not _is_falcon_paper_epoch_position(pos, epoch_id):
            skipped.append({
                "trade_id": str(pos.get("trade_id") or "") or None,
                "reason": "FALCON_PAPER_EPOCH_STATE_OWNERSHIP_INVALID",
            })
            continue
        if not epoch_falcon_store and _is_quarantined_legacy_falcon_position(pos):
            quarantined_falcon_count += 1
            skipped.append({
                "trade_id": str(pos.get("trade_id") or "") or None,
                "reason": "FALCON_PAPER_EPOCH_RUNTIME_INTEGRATION_INCOMPLETE",
            })
            continue

        trade_id = str(pos.get("trade_id") or "")
        if not trade_id:
            skipped.append({"reason": "missing_trade_id", "trade": pos})
            continue

        evaluation_state = _closed_execution_evaluation_state(
            pos, stats, legacy_ambiguous_trade_ids
        )
        identity = evaluation_state.get("identity") or {}
        if evaluation_state.get("status") == "BLOCKED":
            skipped.append(
                {
                    "trade_id": trade_id,
                    "reason": evaluation_state.get("reason"),
                    "closed_execution_key": identity.get("canonical_key"),
                    "closed_execution_identity_kind": identity.get(
                        "identity_kind"
                    ),
                    "identity_conflicts": identity.get("alias_conflicts") or [],
                }
            )
            continue

        # The stats ledger is the source of truth for completed aggregation.
        # A position-only marker can result from a prior partial write; allow a
        # retry to rebuild stats instead of treating that partial state as done.
        already_evaluated = evaluation_state.get("status") == "ALREADY_EVALUATED"
        if already_evaluated and force:
            # ``force`` must not silently count an already-aggregated close
            # twice. A corrected historical outcome needs an explicit ledger
            # rebuild, not a second append into the existing aggregates.
            return {
                "ok": False,
                "status": "OUTCOME_FORCE_REQUIRES_REBUILD",
                "trade_id": trade_id,
                "closed_execution_key": identity.get("canonical_key"),
                "generated_at": _now_br(),
                "version": VERSION,
            }
        if already_evaluated:
            skipped.append(
                {
                    "trade_id": trade_id,
                    "reason": "already_evaluated",
                    "identity_reason": evaluation_state.get("reason"),
                    "closed_execution_key": identity.get("canonical_key"),
                }
            )
            continue

        # In this epoch the first durable write may have survived without
        # the event or statistics. Resume the original assessment, not a new one.
        assessed_at = (pos["outcome_evaluated_at"] if epoch_falcon_store
                       and pos.get("outcome_evaluated") is True else _now_br())
        outcome = {
            "trade_id": trade_id,
            "closed_execution_key": identity.get("canonical_key"),
            "closed_execution_identity_kind": identity.get("identity_kind"),
            "bot": _key(pos.get("bot")),
            "setup": _key(pos.get("setup")),
            "symbol": _key(pos.get("symbol")),
            "side": _key(pos.get("side")),
            "entry": pos.get("entry"),
            "exit_price": pos.get("exit_price"),
            "pnl_pct": _safe_float(pos.get("pnl_pct")),
            "r_result": _safe_float(pos.get("r_result")),
            "tp50_hit": bool(pos.get("tp50_hit")),
            "breakeven": bool(pos.get("breakeven")),
            "close_reason": pos.get("close_reason"),
            "opened_at": pos.get("opened_at"),
            "closed_at": pos.get("closed_at"),
            "source": "PAPER",
            "evaluated_at": assessed_at,
        }
        if epoch_falcon_store:
            outcome["paper_epoch_id"] = epoch_id

        stats["global"] = _update_bucket(stats.get("global") or _empty_bucket(), outcome)

        for group_name, key_name in [
            ("by_bot", outcome["bot"]),
            ("by_setup", outcome["setup"]),
            ("by_symbol", outcome["symbol"]),
            ("by_side", outcome["side"]),
        ]:
            group = stats.setdefault(group_name, {})
            group.setdefault(key_name, _empty_bucket())
            group[key_name] = _update_bucket(group[key_name], outcome)

        if trade_id not in evaluated_ids:
            stats.setdefault("evaluated_trade_ids", []).append(trade_id)
            evaluated_ids.add(trade_id)

        execution_key = str(identity.get("canonical_key") or "").strip()
        if execution_key and execution_key not in evaluated_execution_keys:
            stats.setdefault("evaluated_closed_execution_keys", []).append(
                execution_key
            )
            evaluated_execution_keys.add(execution_key)
        if evaluation_state.get("status") != "ALREADY_EVALUATED":
            stats.setdefault("evaluated_closed_executions", []).append(
                _closed_execution_marker(pos, identity)
            )

        pos["outcome_evaluated"] = True
        pos["outcome_evaluated_at"] = assessed_at if epoch_falcon_store else _now_br()
        pos["outcome_version"] = VERSION
        pos["outcome_execution_key"] = execution_key
        pos["outcome_execution_identity_kind"] = identity.get(
            "identity_kind"
        )

        event = {
            "event": "PAPER_OUTCOME_EVALUATED",
            "version": VERSION,
            "generated_at": _now_br(),
            "epoch": time.time(),
            "outcome": outcome,
        }
        if epoch_falcon_store:
            event["paper_epoch_id"] = epoch_id
            event["mode"] = "PAPER"
            event["bot"] = "FALCON"
        event["event_id"] = _outcome_event_id(outcome)
        pending_outcome_events.append(event)
        evaluated_now.append(outcome)

    if evaluated_now:
        stats["updated_at"] = _now_br()
    existing_event_ids = set()
    if pending_outcome_events:
        try:
            existing_event_ids = _existing_outcome_event_ids(
                log_path,
                expected_epoch_id=epoch_id if epoch_falcon_store else None,
            )
        except Exception as exc:
            return {
                "ok": False,
                "status": "OUTCOME_STATE_INVALID",
                "stage": "outcome_log",
                "error_type": type(exc).__name__,
                "generated_at": _now_br(),
                "version": VERSION,
            }
    if evaluated_now and not _write_json(positions_path, positions):
        return {
            "ok": False,
            "status": "OUTCOME_PERSISTENCE_FAILED",
            "stage": "paper_positions",
            "generated_at": _now_br(),
            "version": VERSION,
        }
    if pending_outcome_events:
        try:
            for event in pending_outcome_events:
                if event["event_id"] in existing_event_ids:
                    continue
                _append_jsonl(log_path, event)
                existing_event_ids.add(event["event_id"])
        except Exception as exc:
            return {
                "ok": False,
                "status": "OUTCOME_PERSISTENCE_PARTIAL",
                "stage": "outcome_log",
                "positions_persisted": True,
                "error_type": type(exc).__name__,
                "generated_at": _now_br(),
                "version": VERSION,
            }
    if evaluated_now and not _write_json(stats_path, stats):
        return {
            "ok": False,
            "status": "OUTCOME_PERSISTENCE_PARTIAL",
            "stage": "outcome_stats",
            "positions_persisted": True,
            "generated_at": _now_br(),
            "version": VERSION,
        }

    return {
        "ok": True,
        "status": "OUTCOME_EVALUATION_DONE",
        "version": VERSION,
        "generated_at": _now_br(),
        "evaluated_count": len(evaluated_now),
        "skipped_count": len(skipped),
        "quarantined_legacy_falcon_count": quarantined_falcon_count,
        "evaluated": evaluated_now,
        "skipped": skipped[:50],
        "stats": stats,
    }


def evaluate_closed_paper_trades(
    force: bool = False, *, epoch_only: bool = False
) -> Dict[str, Any]:
    """Serialize evaluation with the other writers of the PAPER positions ledger."""
    with PAPER_STATE_LOCK:
        if not _falcon_paper_epoch_selection_present():
            if epoch_only:
                return {
                    "ok": False,
                    "status": "FALCON_PAPER_EPOCH_NOT_CONFIGURED",
                    "generated_at": _now_br(),
                    "version": VERSION,
                }
            return _evaluate_closed_paper_trades_locked(force=force)

        try:
            if not callable(load_configured_active_falcon_paper_epoch_context):
                raise ImportError("FALCON_PAPER_EPOCH_HELPER_UNAVAILABLE")
            epoch_context = load_configured_active_falcon_paper_epoch_context(
                data_root=DATA_DIR
            )
        except Exception as exc:
            return {
                "ok": False,
                "status": "FALCON_PAPER_EPOCH_CONFIGURATION_INVALID",
                "error_type": type(exc).__name__,
                "generated_at": _now_br(),
                "version": VERSION,
            }
        if epoch_context is None:
            return {
                "ok": False,
                "status": "FALCON_PAPER_EPOCH_CONFIGURATION_INCOMPLETE",
                "generated_at": _now_br(),
                "version": VERSION,
            }

        try:
            epoch_positions_path = epoch_context.state_path("paper_positions")
            epoch_stats_path = epoch_context.state_path("outcome_stats")
            epoch_log_path = epoch_context.state_path("outcome_log")
            epoch_positions, epoch_state_status = read_paper_positions_state(
                epoch_positions_path
            )
        except Exception as exc:
            return {
                "ok": False,
                "status": "FALCON_PAPER_EPOCH_STATE_READ_FAILED",
                "error_type": type(exc).__name__,
                "generated_at": _now_br(),
                "version": VERSION,
            }
        if epoch_state_status != "PAPER_STATE_FILES_PRESENT":
            return {
                "ok": False,
                "status": "FALCON_PAPER_EPOCH_STATE_UNAVAILABLE",
                "epoch_state_status": epoch_state_status,
                "generated_at": _now_br(),
                "version": VERSION,
            }
        if not isinstance(epoch_positions, list) or any(
            not _is_falcon_paper_epoch_position(position, epoch_context.epoch_id)
            for position in epoch_positions
        ):
            return {
                "ok": False,
                "status": "FALCON_PAPER_EPOCH_STATE_OWNERSHIP_INVALID",
                "generated_at": _now_br(),
                "version": VERSION,
            }

        epoch_result = _evaluate_closed_paper_trades_locked(
            force=force,
            positions_path=epoch_positions_path,
            stats_path=epoch_stats_path,
            log_path=epoch_log_path,
            epoch_context=epoch_context,
        )
        if not epoch_result.get("ok"):
            return {
                "ok": False,
                "status": "FALCON_PAPER_EPOCH_OUTCOME_EVALUATION_FAILED",
                "epoch_result": epoch_result,
                "generated_at": _now_br(),
                "version": VERSION,
            }

        if epoch_only:
            return {
                "ok": True,
                "status": "FALCON_PAPER_EPOCH_OUTCOME_EVALUATION_DONE",
                "version": VERSION,
                "generated_at": _now_br(),
                "evaluated_count": epoch_result.get("evaluated_count", 0),
                "skipped_count": epoch_result.get("skipped_count", 0),
                "evaluated": epoch_result.get("evaluated", []),
                "skipped": epoch_result.get("skipped", [])[:50],
                "stats": {
                    "falcon_paper_epoch_id": epoch_context.epoch_id,
                    "falcon_epoch": epoch_result.get("stats"),
                },
            }

        shared_result = _evaluate_closed_paper_trades_locked(force=force)
        if not shared_result.get("ok"):
            return {
                "ok": False,
                "status": "PAPER_OUTCOME_EVALUATION_PARTIAL",
                "falcon_epoch_result": epoch_result,
                "shared_result": shared_result,
                "generated_at": _now_br(),
                "version": VERSION,
            }
        evaluated = list(epoch_result.get("evaluated") or []) + list(
            shared_result.get("evaluated") or []
        )
        skipped = list(epoch_result.get("skipped") or []) + list(
            shared_result.get("skipped") or []
        )
        return {
            "ok": True,
            "status": "OUTCOME_EVALUATION_DONE",
            "version": VERSION,
            "generated_at": _now_br(),
            "evaluated_count": len(evaluated),
            "skipped_count": len(skipped),
            "quarantined_legacy_falcon_count": shared_result.get(
                "quarantined_legacy_falcon_count", 0
            ),
            "evaluated": evaluated,
            "skipped": skipped[:50],
            "stats": {
                "falcon_paper_epoch_id": epoch_context.epoch_id,
                "falcon_epoch": epoch_result.get("stats"),
                **shared_result.get("stats", {}),
            },
        }


def _epoch_stats_displayable(context, stats, *, events=None):
    """Read-only HTTP snapshot. Never drive admission, retry or position management."""
    positions, status = read_paper_positions_state(context.state_path("paper_positions"))
    if status != "PAPER_STATE_FILES_PRESENT":
        return False
    epoch_id = context.epoch_id
    if events is None:
        events = _read_falcon_paper_epoch_outcome_log(context.state_path("outcome_log"), epoch_id, for_http=True)
    return (_epoch_http_results_confirmed(context, positions, stats, events)
            and _falcon_epoch_outcome_records_reconcile(positions, stats, events, epoch_id))


def _epoch_http_results_confirmed(context, positions, stats, events):
    # Only external diagnostics require this additional ledger read. Internal
    # evaluation must still see an interrupted result and finish its own write.
    from paper_executor_integrated import epoch_http_ledger_confirmed

    return (_epoch_http_markers_complete(context.epoch_id, positions, stats, events)
            and epoch_http_ledger_confirmed(context, positions))


def _epoch_http_markers_complete(epoch_id, positions, stats, events):
    """HTTP views require the same evidence from the snapshot already read."""
    markers = stats.get("evaluated_closed_executions")
    if not isinstance(markers, list) or len(markers) != len(events):
        return False
    # An event ID is derived from the current version, not the version on disk.
    # HTTP must not certify an unknown format even if both copies agree.
    if any(event.get("version") != VERSION for event in events):
        return False
    expected = {}
    for row in positions:
        if not _is_falcon_paper_epoch_position(row, epoch_id) or not falcon_paper_epoch_stop_is_consistent(row):
            return False
        if row["status"] != "CLOSED":
            continue
        if row.get("outcome_evaluated") is not True or row.get("outcome_version") != VERSION:
            return False
        identity = _closed_execution_identity(row)
        key = identity.get("canonical_key")
        if (not identity.get("ok") or identity.get("has_alias_conflict") or key in expected
                or row.get("outcome_execution_key") != key
                or row.get("outcome_execution_identity_kind") != identity.get("identity_kind")):
            return False
        expected[key] = _closed_execution_marker(row, identity)
    # A matching event ID alone does not authenticate the marker's record or version.
    for marker in markers:
        record = expected.pop(marker.get("canonical_key"), None)
        if record is None or json.dumps(record, sort_keys=True, allow_nan=False) != json.dumps(
            marker, sort_keys=True, allow_nan=False
        ):
            return False
    return not expected


def get_outcome_stats(*, for_http=False) -> Dict[str, Any]:
    epoch_configured = _falcon_paper_epoch_selection_present()
    if epoch_configured:
        if not (
            paper_data_mount_verified(DATA_DIR)
            and paper_data_mount_verified(OUTCOME_STATS_FILE)
        ):
            return {
                "ok": False,
                "status": "PAPER_DATA_MOUNT_NOT_VERIFIED",
                "generated_at": _now_br(),
                "stats": None,
            }
        legacy_present = paper_file_exists(OUTCOME_STATS_FILE)
        if legacy_present:
            try:
                stats = json.loads(read_paper_text(OUTCOME_STATS_FILE, encoding="utf-8"))
            except Exception:
                return {
                    "ok": False,
                    "status": "OUTCOME_STATS_INVALID",
                    "generated_at": _now_br(),
                    "stats": None,
                }
            if not isinstance(stats, dict):
                return {
                    "ok": False,
                    "status": "OUTCOME_STATS_INVALID",
                    "generated_at": _now_br(),
                    "stats": None,
                }
        else:
            stats = {
                "version": VERSION,
                "updated_at": None,
                "global": _empty_bucket(),
                "by_bot": {},
                "by_setup": {},
                "by_symbol": {},
                "by_side": {},
                "evaluated_trade_ids": [],
                "evaluated_closed_execution_keys": [],
                "evaluated_closed_executions": [],
            }
        try:
            if not callable(load_configured_active_falcon_paper_epoch_context):
                raise ImportError("FALCON_PAPER_EPOCH_HELPER_UNAVAILABLE")
            context = load_configured_active_falcon_paper_epoch_context(
                data_root=DATA_DIR
            )
            if context is None:
                raise ValueError("FALCON_PAPER_EPOCH_CONTEXT_UNAVAILABLE")
            epoch_stats_path = context.state_path("outcome_stats")
            if (
                not paper_data_mount_verified(epoch_stats_path)
                or not paper_file_exists(epoch_stats_path)
            ):
                raise OSError("FALCON_PAPER_EPOCH_OUTCOME_STATS_UNAVAILABLE")
            epoch_stats = json.loads(
                read_paper_text(epoch_stats_path, encoding="utf-8")
            )
            if not _falcon_epoch_outcome_stats_are_valid(epoch_stats, context.epoch_id):
                raise ValueError("FALCON_PAPER_EPOCH_OUTCOME_STATS_INVALID")
            if for_http and not _epoch_stats_displayable(context, epoch_stats):
                return {
                    "ok": False, "status": "FALCON_PAPER_EPOCH_STATS_UNCONFIRMED",
                    "generated_at": _now_br(), "stats": None,
                }
        except Exception as exc:
            return {
                "ok": False,
                "status": "FALCON_PAPER_EPOCH_OUTCOME_STATS_INVALID",
                "error_type": type(exc).__name__,
                "generated_at": _now_br(),
                "stats": None,
            }
        stats["falcon_paper_epoch"] = epoch_stats
        return {
            "ok": True,
            "status": "OUTCOME_STATS_PRESENT_WITH_FALCON_EPOCH",
            "legacy_stats_status": (
                "OUTCOME_STATS_PRESENT" if legacy_present else "OUTCOME_STATS_MISSING"
            ),
            "generated_at": _now_br(),
            "stats": stats,
        }

    if not (
        paper_data_mount_verified(DATA_DIR)
        and paper_data_mount_verified(OUTCOME_STATS_FILE)
    ):
        return {
            "ok": False,
            "status": "PAPER_DATA_MOUNT_NOT_VERIFIED",
            "generated_at": _now_br(),
            "stats": None,
        }
    if not paper_file_exists(OUTCOME_STATS_FILE):
        return {
            "ok": False,
            "status": "OUTCOME_STATS_MISSING",
            "generated_at": _now_br(),
            "stats": None,
        }
    try:
        stats = json.loads(read_paper_text(OUTCOME_STATS_FILE, encoding="utf-8"))
    except Exception:
        return {
            "ok": False,
            "status": "OUTCOME_STATS_INVALID",
            "generated_at": _now_br(),
            "stats": None,
        }
    if not isinstance(stats, dict):
        return {
            "ok": False,
            "status": "OUTCOME_STATS_INVALID",
            "generated_at": _now_br(),
            "stats": None,
        }
    return {
        "ok": True,
        "status": "OUTCOME_STATS_PRESENT",
        "generated_at": _now_br(),
        "stats": stats,
    }


def read_outcome_log(limit: int = 20, *, for_http=False) -> Dict[str, Any]:
    epoch_configured = _falcon_paper_epoch_selection_present()
    if not paper_data_mount_verified(OUTCOME_LOG_FILE):
        return {
            "ok": False,
            "status": "PAPER_DATA_MOUNT_NOT_VERIFIED",
            "generated_at": _now_br(),
            "count": None,
            "items": None,
        }
    legacy_log_present = paper_file_exists(OUTCOME_LOG_FILE)
    if not legacy_log_present and not epoch_configured:
        return {
            "ok": True,
            "status": "OUTCOME_LOG_MISSING",
            "generated_at": _now_br(),
            "count": 0,
            "items": [],
        }
    try:
        lines = (
            read_paper_text(OUTCOME_LOG_FILE, encoding="utf-8").splitlines()
            if legacy_log_present
            else []
        )
    except Exception:
        return {
            "ok": False,
            "status": "OUTCOME_LOG_READ_FAILED",
            "generated_at": _now_br(),
            "count": None,
            "items": None,
        }
    items = []
    for line in lines:
        try:
            event = json.loads(line)
        except Exception:
            continue
        if not isinstance(event, dict):
            continue
        event_outcome = event.get("outcome")
        if epoch_configured and (
            str(event.get("bot") or "").strip().upper() == "FALCON"
            or (
                isinstance(event_outcome, dict)
                and str(event_outcome.get("bot") or "").strip().upper() == "FALCON"
            )
        ):
            continue
        items.append(event)

    scope = {}
    if epoch_configured:
        try:
            if not callable(load_configured_active_falcon_paper_epoch_context):
                raise ImportError("FALCON_PAPER_EPOCH_HELPER_UNAVAILABLE")
            context = load_configured_active_falcon_paper_epoch_context(
                data_root=DATA_DIR
            )
            if context is None:
                raise ValueError("FALCON_PAPER_EPOCH_CONTEXT_UNAVAILABLE")
            epoch_log_path = context.state_path("outcome_log")
            events = _read_falcon_paper_epoch_outcome_log(epoch_log_path, context.epoch_id, for_http=for_http)
            if for_http:
                # Validate the full stream before pagination, using the very same
                # records that will be returned. Raw internal audit reads stay separate.
                stats = _read_state_json(context.state_path("outcome_stats"), {}, required=True)
                if (not _falcon_epoch_outcome_stats_are_valid(stats, context.epoch_id)
                        or not _epoch_stats_displayable(context, stats, events=events)):
                    return {
                        "ok": False, "status": "FALCON_PAPER_EPOCH_OUTCOME_LOG_UNCONFIRMED",
                        "generated_at": _now_br(), "count": None, "items": None,
                    }
                scope = {"falcon_paper_epoch_id": context.epoch_id,
                         "runtime_admission_evaluated": False,
                         "falcon_paper_epoch_outcomes_confirmed": True}
            items.extend(events)
        except Exception as exc:
            return {
                "ok": False,
                "status": "FALCON_PAPER_EPOCH_OUTCOME_LOG_INVALID",
                "error_type": type(exc).__name__,
                "generated_at": _now_br(),
                "count": None,
                "items": None,
            }

    items = items[-max(1, int(limit)):]
    if scope:
        # Legacy rows precede the active stream and are not certified by it.
        active_count = min(len(items), len(events))
        scope.update(falcon_paper_epoch_count=active_count, legacy_count=len(items) - active_count)

    return {
        **scope,
        "ok": True,
        "status": "OUTCOME_LOG_PRESENT",
        "legacy_log_status": (
            "OUTCOME_LOG_PRESENT" if legacy_log_present else "OUTCOME_LOG_MISSING"
        ),
        "generated_at": _now_br(),
        "count": len(items),
        "items": items,
    }
