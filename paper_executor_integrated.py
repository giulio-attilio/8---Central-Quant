# paper_executor_integrated.py
# CENTRAL QUANT — PAPER EXECUTOR INTEGRATED V2
# Versão: 2026-07-04-PAPER-EXECUTOR-INTEGRATED-V2
#
# Objetivo:
# - Ser o executor PAPER chamado pelo Execution Engine V2.
# - NÃO envia ordem real.
# - Recebe um plano já validado pelo Execution Orchestrator.
# - Abre posição paper em arquivo próprio.
# - Impede duplicidade por idempotency_key.
# - Mantém base para Trade Lifecycle, Outcome Evaluator e futura BingX.
#
# Arquivo:
#   /opt/render/project/src/paper_executor_integrated.py

import os
import json
import shutil
import sys
import time
import hashlib
import math
from contextlib import contextmanager
from pathlib import Path
from datetime import datetime
from typing import Any, Dict, Optional

from paper_state_storage import (
    PAPER_STATE_LOCK,
    append_paper_text,
    ensure_paper_data_dir,
    paper_data_mount_verified,
    paper_file_exists,
    read_paper_text,
    resolve_paper_data_dir,
    write_json_atomically,
)
from falcon_paper_epoch_sizing import epoch_plan_birth_error, epoch_plan_error
from runtime_drain_v1 import RUNTIME_DRAIN
from falcon_paper_epoch_registry import (
    falcon_paper_epoch_isolation_required,
    EPOCH_ID_ENV as FALCON_PAPER_EPOCH_ID_ENV,
    EPOCH_REDIS_BINDINGS,
    EPOCH_REDIS_KEYS,
    REGISTRY_FILENAME,
    PAPER_DISASTER_REASON,
    EPOCH_SOURCE_COMMIT_ENV as FALCON_PAPER_EPOCH_SOURCE_COMMIT_ENV,
    build_epoch_disaster_stop,
    falcon_paper_epoch_modes_are_paper,
    falcon_paper_epoch_stop_is_consistent,
    load_configured_active_falcon_paper_epoch_context,
)


VERSION = "2026-07-04-PAPER-EXECUTOR-INTEGRATED-V2"

def _resolve_data_dir() -> Path:
    """Use the same persistent-data precedence as the Central runtime."""
    return resolve_paper_data_dir(__file__)


DATA_DIR = _resolve_data_dir()


def _paper_data_mount_verified(*, platform_name: str | None = None) -> bool:
    """Reject /data state when Render's persistent disk is not mounted."""
    return paper_data_mount_verified(DATA_DIR, platform_name=platform_name)


def _paper_file_access_verified(path: Path) -> bool:
    """Verify both the configured data root and this exact file path."""
    return _paper_data_mount_verified() and paper_data_mount_verified(Path(path))


def _paper_state_paths_for_bot(bot: Any):
    """Select isolated executor ledgers for a configured Falcon PAPER epoch."""
    bot_key = str(bot or "").strip().upper()
    epoch_configured = _falcon_paper_epoch_selection_present()
    if bot_key != "FALCON" or not epoch_configured:
        return PAPER_POSITIONS_FILE, PAPER_SEEN_FILE, PAPER_LOG_FILE, None

    context = load_configured_active_falcon_paper_epoch_context(
        data_root=DATA_DIR
    )
    if context is None:
        raise ValueError("FALCON_PAPER_EPOCH_CONFIGURATION_INCOMPLETE")
    return (
        context.state_path("paper_positions"),
        context.state_path("paper_seen"),
        context.state_path("paper_log"),
        context,
    )


def _append_paper_rejection_event(bot: Any, event: str, payload: Dict[str, Any]) -> bool:
    """Keep rejected Falcon epoch diagnostics out of the shared legacy log."""
    bot_key = str(bot or "").strip().upper()
    log_entry = {"event": event, "payload": payload}
    if bot_key == "FALCON" and _falcon_paper_epoch_selection_present():
        try:
            _positions_path, _seen_path, log_path, epoch_context = (
                _paper_state_paths_for_bot(bot_key)
            )
        except Exception:
            # An invalid epoch must fail closed without falling back to shared state.
            return False
        if epoch_context is None:
            return False
        log_entry.update(
            {
                "bot": "FALCON",
                "mode": "PAPER",
                "paper_epoch_id": epoch_context.epoch_id,
            }
        )
    elif not bot_key and _falcon_paper_epoch_selection_present():
        # An unowned rejection cannot safely be attributed to the legacy store.
        return False
    else:
        log_path = PAPER_LOG_FILE
    return _append_jsonl(log_path, log_entry)


def _falcon_paper_epoch_selection_present() -> bool:
    return falcon_paper_epoch_isolation_required(data_root=DATA_DIR)


def _is_legacy_falcon_position(position: Any) -> bool:
    return (
        isinstance(position, dict)
        and str(position.get("bot") or "").strip().upper() == "FALCON"
    )


def _ensure_paper_data_dir() -> bool:
    # Do not create an ephemeral /data directory if a configured Render disk
    # failed to mount. Execution and health guards remain fail-closed as well.
    return ensure_paper_data_dir(DATA_DIR)


_ensure_paper_data_dir()

PAPER_POSITIONS_FILE = DATA_DIR / "paper_integrated_positions.json"
PAPER_LOG_FILE = DATA_DIR / "paper_integrated_executor_log.jsonl"
PAPER_SEEN_FILE = DATA_DIR / "paper_integrated_seen.json"
FALCON_PAPER_RECONCILIATION_LATCH_FILE = (
    DATA_DIR / "falcon_paper_persistence_reconciliation.json"
)
FALCON_PAPER_RECONCILIATION_LATCH_VERSION = (
    "FALCON_PAPER_PERSISTENCE_LATCH_V1"
)

PAPER_EXECUTION_ENABLED = os.getenv("CENTRAL_PAPER_EXECUTION_ENABLED", "false").lower() == "true"
REAL_EXECUTION_ENABLED = os.getenv("CENTRAL_REAL_EXECUTION_ENABLED", "false").lower() == "true"
PAPER_MIN_FREE_DISK_BYTES = 256 * 1024 * 1024
PAPER_MAX_OPEN_POSITIONS_DEFAULT = 10
_PAPER_EXECUTION_LOCK = PAPER_STATE_LOCK


def _paper_max_open_positions() -> Optional[int]:
    """Return the finite PAPER admission cap, or None for invalid configuration.

    The integrated executor is reachable independently of Falcon's legacy
    scanner.  Reuse its established limit by default, while allowing a single
    explicit Central override.  Zero is a valid kill setting; negatives and
    malformed values fail closed.
    """
    configured = os.getenv("CENTRAL_PAPER_MAX_OPEN_POSITIONS")
    if configured is None or not configured.strip():
        configured = os.getenv(
            "FALCON_MAX_OPEN_POSITIONS", str(PAPER_MAX_OPEN_POSITIONS_DEFAULT)
        )
    try:
        value = int(configured)
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


def _falcon_paper_reconciliation_gate() -> Dict[str, Any]:
    """Fail closed for Falcon while its accepted-signal latch needs review."""
    epoch_configured = _falcon_paper_epoch_selection_present()
    if epoch_configured:
        try:
            epoch_context = load_configured_active_falcon_paper_epoch_context(
                data_root=DATA_DIR
            )
        except Exception as exc:
            return {
                "blocked": True,
                "status": "FALCON_PAPER_EPOCH_CONFIGURATION_INVALID",
                "error_code": str(exc),
            }
        if epoch_context is None:
            return {
                "blocked": True,
                "status": "FALCON_PAPER_EPOCH_CONFIGURATION_INCOMPLETE",
            }
        runtime_main = sys.modules.get("main")
        loaded_bots = getattr(runtime_main, "LOADED_BOTS", None)
        falcon_module = (
            loaded_bots.get("FALCON") if isinstance(loaded_bots, dict) else None
        )
        falcon_health = getattr(falcon_module, "HEALTH", None)
        if (
            isinstance(falcon_health, dict)
            and falcon_health.get("falcon_paper_persistence_reconciliation_required")
            is True
        ):
            return {
                "blocked": True,
                "status": "FALCON_PAPER_RECONCILIATION_REQUIRED_IN_MEMORY",
            }
        if isinstance(falcon_health, dict):
            projection_status = falcon_health.get("falcon_paper_epoch_projection_status")
            if projection_status in (
                "FALCON_PAPER_EPOCH_REDIS_PROJECTION_PENDING",
                "FALCON_PAPER_EPOCH_REDIS_PROJECTION_CONFLICT",
                "FALCON_PAPER_EPOCH_REDIS_PROJECTION_UNAVAILABLE",
            ):
                return {"blocked": True, "status": projection_status}
        # The active manifest binds the unchanged legacy latch by digest and
        # explicitly quarantines that unresolved history. It must not block a
        # fresh epoch forever; the separate epoch latch/state gate below still
        # has to validate before epoch admission can become ready.
        return {
            "blocked": False,
            "status": "FALCON_PAPER_LEGACY_HISTORY_QUARANTINED",
        }

    runtime_main = sys.modules.get("main")
    loaded_bots = getattr(runtime_main, "LOADED_BOTS", None)
    falcon_module = (
        loaded_bots.get("FALCON") if isinstance(loaded_bots, dict) else None
    )
    falcon_health = getattr(falcon_module, "HEALTH", None)
    if (
        isinstance(falcon_health, dict)
        and falcon_health.get("falcon_paper_persistence_reconciliation_required")
        is True
    ):
        return {
            "blocked": True,
            "status": "FALCON_PAPER_RECONCILIATION_REQUIRED_IN_MEMORY",
        }

    path = FALCON_PAPER_RECONCILIATION_LATCH_FILE
    if not _paper_file_access_verified(path):
        return {"blocked": True, "status": "PAPER_DATA_MOUNT_NOT_VERIFIED"}
    try:
        if not paper_file_exists(path):
            return {"blocked": False, "status": "NO_RECONCILIATION_LATCH"}
    except Exception as exc:
        return {
            "blocked": True,
            "status": "FALCON_PAPER_RECONCILIATION_LATCH_READ_FAILED",
            "error_type": type(exc).__name__,
        }

    try:
        payload = json.loads(
            read_paper_text(path, encoding="utf-8", max_bytes=16384)
        )
    except Exception as exc:
        return {
            "blocked": True,
            "status": "FALCON_PAPER_RECONCILIATION_LATCH_READ_FAILED",
            "error_type": type(exc).__name__,
        }
    if (
        not isinstance(payload, dict)
        or payload.get("version") != FALCON_PAPER_RECONCILIATION_LATCH_VERSION
        or payload.get("reconciliation_required") is not True
    ):
        return {
            "blocked": True,
            "status": "FALCON_PAPER_RECONCILIATION_LATCH_INVALID",
        }
    return {"blocked": True, "status": "FALCON_PAPER_RECONCILIATION_REQUIRED"}


def _paper_persistence_guard() -> Dict[str, Any]:
    """Fail closed when persistent storage cannot safely accept a PAPER entry."""
    if not _paper_data_mount_verified():
        return {
            "allowed": False,
            "status": "PAPER_DATA_MOUNT_NOT_VERIFIED",
            "free_bytes": None,
            "minimum_free_bytes": PAPER_MIN_FREE_DISK_BYTES,
            "error_type": None,
        }
    try:
        free_bytes = int(shutil.disk_usage(DATA_DIR).free)
    except Exception as exc:
        return {
            "allowed": False,
            "status": "PAPER_PERSISTENCE_BLOCKED",
            "free_bytes": None,
            "minimum_free_bytes": PAPER_MIN_FREE_DISK_BYTES,
            "error_type": type(exc).__name__,
        }
    allowed = free_bytes >= PAPER_MIN_FREE_DISK_BYTES
    return {
        "allowed": allowed,
        "status": "PAPER_PERSISTENCE_READY" if allowed else "PAPER_PERSISTENCE_BLOCKED",
        "free_bytes": free_bytes,
        "minimum_free_bytes": PAPER_MIN_FREE_DISK_BYTES,
        "error_type": None,
    }


def _epoch_manager_bound_to(falcon, context) -> bool:
    """A fresh heartbeat from another ledger or namespace is not authority."""
    active = getattr(falcon, "FALCON_PAPER_EPOCH_CONTEXT", None)
    if (
        context is None or active is None
        or getattr(falcon, "FALCON_PAPER_EPOCH_CONFIGURED", None) is not True
        or getattr(falcon, "FALCON_MODE", None) != "PAPER"
        or getattr(falcon, "FALCON_PAPER_EPOCH_ROUTING_ERROR", None) is not None
    ):
        return False
    for name in (
        "epoch_id", "epoch_dir", "source_commit", "signal_candle_cutoff_ms",
        "legacy_latch_sha256", "legacy_history_status",
    ):
        expected = getattr(context, name, None)
        if expected is None or getattr(active, name, None) != expected:
            return False
    # The epoch loader caches its isolated module (and lock) by id and path.
    registry = getattr(context, "registry", None)
    path = str(context.epoch_dir / REGISTRY_FILENAME)
    if (
        registry is None or getattr(active, "registry", None) is not registry
        or getattr(falcon, "central_trade_registry", None) is not registry
        or getattr(registry, "DATA_DIR", None) != str(context.epoch_dir)
        or getattr(registry, "TRADE_REGISTRY_FILE", None) != path
        or getattr(registry, "TRADE_REGISTRY_LEGACY_FILE", None) != path
    ):
        return False
    return set(EPOCH_REDIS_BINDINGS.values()) == set(EPOCH_REDIS_KEYS) and all(
        getattr(falcon, attr, None) == context.redis_key(legacy_key)
        for attr, legacy_key in EPOCH_REDIS_BINDINGS.items()
    )


def _falcon_paper_epoch_manager_gate(epoch_context) -> Dict[str, Any]:
    """Require a complete Central boot as well as a fresh Falcon manager cycle."""
    runtime_main = sys.modules.get("main")
    loaded_bots = getattr(runtime_main, "LOADED_BOTS", None)
    falcon_module = (
        loaded_bots.get("FALCON") if isinstance(loaded_bots, dict) else None
    )
    falcon_health = getattr(falcon_module, "HEALTH", None)
    if not isinstance(falcon_health, dict):
        return {
            "ready": False,
            "status": "FALCON_PAPER_EPOCH_MANAGER_NOT_LOADED",
        }
    # The manager and scanner may already be running while other startup
    # hooks are still pending or have failed. Do not admit internal entries.
    if getattr(runtime_main, "CENTRAL_RUNTIME_READY", None) is not True:
        return {
            "ready": False,
            "status": "FALCON_PAPER_EPOCH_CENTRAL_RUNTIME_NOT_READY",
        }
    if not _epoch_manager_bound_to(falcon_module, epoch_context):
        return {"ready": False, "status": "FALCON_PAPER_EPOCH_MANAGER_BINDING_MISMATCH"}
    limit = getattr(falcon_module, "MAX_OPEN_POSITIONS", None)
    if type(limit) is not int or limit < 0:
        return {"ready": False, "status": "FALCON_PAPER_EPOCH_MANAGER_LIMIT_INVALID"}
    if limit == 0:
        return {"ready": False, "status": "FALCON_MAX_OPEN_POSITIONS_REACHED"}
    if falcon_health.get("falcon_paper_epoch_manager_ready") is not True:
        return {
            "ready": False,
            "status": falcon_health.get("falcon_paper_epoch_manager_status")
            or "FALCON_PAPER_EPOCH_MANAGER_NOT_READY",
        }
    if falcon_health.get("falcon_paper_epoch_runtime_integration_ready") is not True:
        return {
            "ready": False,
            "status": falcon_health.get(
                "falcon_paper_epoch_runtime_integration_status"
            )
            or "FALCON_PAPER_EPOCH_RUNTIME_INTEGRATION_INCOMPLETE",
        }
    completed_monotonic = falcon_health.get(
        "falcon_paper_epoch_manager_cycle_completed_monotonic"
    )
    max_age_seconds = falcon_health.get(
        "falcon_paper_epoch_manager_cycle_max_age_seconds"
    )
    if (
        type(completed_monotonic) not in (int, float)
        or not math.isfinite(completed_monotonic)
        or type(max_age_seconds) not in (int, float)
        or not math.isfinite(max_age_seconds)
        or max_age_seconds <= 0
    ):
        return {
            "ready": False,
            "status": "FALCON_PAPER_EPOCH_MANAGER_HEARTBEAT_UNAVAILABLE",
        }
    manager_age_seconds = time.monotonic() - completed_monotonic
    if manager_age_seconds < 0 or manager_age_seconds > max_age_seconds:
        return {
            "ready": False,
            "status": "FALCON_PAPER_EPOCH_MANAGER_STALE",
        }
    return {
        "ready": True,
        "manager_limit": limit,
        "status": falcon_health.get("falcon_paper_epoch_manager_status")
        or "FALCON_PAPER_EPOCH_MANAGER_READY",
    }


def _now_br() -> str:
    return datetime.now().strftime("%d/%m/%Y %H:%M:%S")


def _read_json(path: Path, default: Any) -> Any:
    if not _paper_file_access_verified(path):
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
    """Read execution state strictly so corruption cannot masquerade as empty state."""
    if not _paper_file_access_verified(path):
        raise OSError("PAPER_DATA_MOUNT_NOT_VERIFIED")
    if required:
        # Open directly: a required ledger disappearing after a prior presence
        # check must raise, never be reinterpreted as an empty default.
        return json.loads(read_paper_text(path, encoding="utf-8"))
    if not paper_file_exists(path):
        return default
    return json.loads(read_paper_text(path, encoding="utf-8"))


def _paper_epoch_position_modes_are_consistent(position: dict) -> bool:
    """Require every explicit mode field in an epoch row to agree on PAPER."""
    return falcon_paper_epoch_modes_are_paper(position)


def _paper_state_shape_is_valid(
    positions: Any, seen: Any, *, epoch_id: str | None = None
) -> bool:
    """Reject persisted position rows whose identity or lifecycle is ambiguous."""
    if not isinstance(positions, list) or not isinstance(seen, dict):
        return False

    position_keys = []
    for position in positions:
        if not isinstance(position, dict):
            return False
        if epoch_id is not None and (
            str(position.get("bot") or "").strip().upper() != "FALCON"
            or not _paper_epoch_position_modes_are_consistent(position)
            or position.get("paper_epoch_id") != epoch_id
            or not falcon_paper_epoch_stop_is_consistent(position)
        ):
            return False
        key = position.get("idempotency_key")
        if not isinstance(key, str) or not key.strip() or key != key.strip():
            return False
        if position.get("status") not in {"OPEN", "CLOSED"}:
            return False
        for field in ("entry", "sl_initial", "sl_current"):
            numeric_value = _safe_float(position.get(field))
            if numeric_value is None or numeric_value <= 0:
                return False
        if epoch_id is not None:
            fill = position.get("simulated_fill")
            entry = _safe_float(position.get("entry"))
            requested_qty = _safe_float(position.get("requested_qty"))
            fill_price = (
                _safe_float(fill.get("price")) if isinstance(fill, dict) else None
            )
            fill_requested_qty = (
                _safe_float(fill.get("requested_quantity"))
                if isinstance(fill, dict)
                else None
            )
            fill_qty = (
                _safe_float(fill.get("filled_quantity"))
                if isinstance(fill, dict)
                else None
            )
            opened_at = position.get("opened_at")
            if (
                not isinstance(fill, dict)
                or fill.get("status") != "SIMULATED_FULL"
                or fill.get("source") != "PAPER_SIMULATED_ENTRY_PRICE"
                or fill.get("exchange_order_sent") is not False
                or entry is None
                or requested_qty is None
                or requested_qty <= 0
                or fill_price is None
                or not math.isclose(fill_price, entry, rel_tol=1e-12, abs_tol=1e-12)
                or fill_requested_qty is None
                or not math.isclose(
                    fill_requested_qty, requested_qty, rel_tol=1e-12, abs_tol=1e-12
                )
                or fill_qty is None
                or not math.isclose(
                    fill_qty, requested_qty, rel_tol=1e-12, abs_tol=1e-12
                )
                or not isinstance(opened_at, str)
                or not opened_at.strip()
                or fill.get("filled_at") != opened_at
            ):
                return False
        position_keys.append(key)
    if len(position_keys) != len(set(position_keys)):
        return False

    return all(
        isinstance(key, str)
        and bool(key.strip())
        and key == key.strip()
        and isinstance(value, dict)
        and (
            epoch_id is None
            or (
                str(value.get("bot") or "").strip().upper() == "FALCON"
                and falcon_paper_epoch_modes_are_paper(value)
                and value.get("paper_epoch_id") == epoch_id
            )
        )
        for key, value in seen.items()
    )


def _epoch_seen_matches_positions(positions, seen):
    """Check the derived cache after shape/ownership validation, never the reverse.

    A failed marker write is recoverable from the audited position ledger. An
    existing marker must identify that exact position, even after it is closed.
    """
    by_key = {row["idempotency_key"]: row for row in positions}
    for key, marker in seen.items():
        position = by_key.get(key)
        if position is None or marker.get("idempotency_key", key) != key:
            return False
        for field in ("trade_id", "symbol", "side"):
            value = marker.get(field)
            if not isinstance(value, str) or not value or value != position.get(field):
                return False
        # Markers recovered by older retry paths did not include setup.
        if "setup" in marker or marker.get("recovered_from_position_ledger") is not True:
            if marker.get("setup") != position.get("setup"):
                return False
    return True


def _paper_json_values_match_exactly(left, right):
    """Compare persisted JSON values without Python's bool/int coercion."""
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


def _falcon_paper_epoch_lifecycle_storage_state(context, positions):
    """Validate isolated lifecycle events and any durable, unflushed outbox."""
    try:
        lifecycle_path = context.state_path("lifecycle_log")
        if not _paper_file_access_verified(lifecycle_path):
            return {
                "ready": False,
                "status": "PAPER_DATA_MOUNT_NOT_VERIFIED",
                "pending_count": None,
            }
        if not paper_file_exists(lifecycle_path):
            return {
                "ready": False,
                "status": "FALCON_PAPER_EPOCH_LIFECYCLE_LOG_MISSING",
                "pending_count": None,
            }

        lifecycle_text = read_paper_text(
            lifecycle_path, encoding="utf-8", max_bytes=16 * 1024 * 1024
        )
        lifecycle_events = {}
        for line in lifecycle_text.splitlines():
            if not line.strip():
                continue
            event = json.loads(line)
            if (
                not isinstance(event, dict)
                or not isinstance(event.get("event_id"), str)
                or not event["event_id"].strip()
                or str(event.get("bot") or "").strip().upper() != "FALCON"
                or not falcon_paper_epoch_modes_are_paper(event)
                or event.get("paper_epoch_id") != context.epoch_id
                or not str(event.get("trade_id") or "").strip()
                or event["event_id"] in lifecycle_events
            ):
                raise ValueError("FALCON_PAPER_EPOCH_LIFECYCLE_LOG_OWNERSHIP_INVALID")
            lifecycle_events[event["event_id"]] = event

        pending_event_ids = set()
        pending_count = 0
        for position in positions:
            pending = position.get("_lifecycle_pending_events", [])
            if not isinstance(pending, list):
                raise ValueError("FALCON_PAPER_EPOCH_LIFECYCLE_OUTBOX_INVALID")
            for event in pending:
                event_id = event.get("event_id") if isinstance(event, dict) else None
                if (
                    not isinstance(event, dict)
                    or not isinstance(event_id, str)
                    or not event_id.strip()
                    or str(event.get("bot") or "").strip().upper() != "FALCON"
                    or not falcon_paper_epoch_modes_are_paper(event)
                    or event.get("paper_epoch_id") != context.epoch_id
                    or str(event.get("trade_id") or "")
                    != str(position.get("trade_id") or "")
                    or event_id in pending_event_ids
                ):
                    raise ValueError(
                        "FALCON_PAPER_EPOCH_LIFECYCLE_OUTBOX_OWNERSHIP_INVALID"
                    )
                pending_event_ids.add(event_id)
                pending_count += 1
                persisted_event = lifecycle_events.get(event_id)
                if persisted_event is not None and json.dumps(
                    persisted_event,
                    ensure_ascii=False,
                    allow_nan=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ) != json.dumps(
                    event,
                    ensure_ascii=False,
                    allow_nan=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ):
                    raise ValueError("FALCON_PAPER_EPOCH_LIFECYCLE_EVENT_ID_CONFLICT")
                lifecycle_events[event_id] = event

        positions_by_trade_id = {
            str(position.get("trade_id") or ""): position
            for position in positions
        }
        if len(positions_by_trade_id) != len(positions):
            raise ValueError("FALCON_PAPER_EPOCH_POSITION_TRADE_ID_DUPLICATE")
        lifecycle_by_trade_id = {}
        event_names = {
            "PAPER_TP50_HIT",
            "PAPER_BREAKEVEN_SET",
            "PAPER_TRADE_CLOSED",
            "PAPER_PRICE_UPDATED",
            "PAPER_TRAILING_STOP_SET",
        }
        event_types = {
            "PAPER_TP50_HIT": "TP50_HIT",
            "PAPER_BREAKEVEN_SET": "BREAKEVEN",
            "PAPER_TRADE_CLOSED": "TRADE_CLOSED",
            "PAPER_PRICE_UPDATED": "PAPER_PRICE_UPDATED",
            "PAPER_TRAILING_STOP_SET": "PAPER_TRAILING_STOP_SET",
        }
        for event in lifecycle_events.values():
            trade_id = str(event.get("trade_id") or "")
            owner_position = positions_by_trade_id.get(trade_id)
            paper_event = event.get("paper_event")
            after = event.get("after")
            if (
                owner_position is None
                or paper_event not in event_names
                or event.get("event") != event_types[paper_event]
                or event.get("event_type") != event_types[paper_event]
                or event.get("raw_event") != paper_event
                or not isinstance(after, dict)
                or not falcon_paper_epoch_stop_is_consistent(after)
                or not _paper_json_values_match_exactly(
                    after.get("simulated_disaster_stop"), owner_position.get("simulated_disaster_stop")
                )
                or not _paper_json_values_match_exactly(
                    event.get("quantity"), owner_position.get("requested_qty")
                )
                or not _paper_json_values_match_exactly(event.get("qty"), event.get("quantity"))
                or str(after.get("trade_id") or "") != trade_id
                or str(after.get("bot") or "").strip().upper() != "FALCON"
                or not falcon_paper_epoch_modes_are_paper(after)
                or after.get("paper_epoch_id") != context.epoch_id
                or not _paper_json_values_match_exactly(
                    event.get("status"), after.get("status")
                )
                or not _paper_json_values_match_exactly(
                    event.get("tp50_hit"), after.get("tp50_hit")
                )
                or not _paper_json_values_match_exactly(
                    event.get("breakeven"), after.get("breakeven")
                )
                or not _paper_json_values_match_exactly(
                    event.get("symbol"), after.get("symbol")
                )
                or not _paper_json_values_match_exactly(
                    event.get("side"), after.get("side")
                )
                or not _paper_json_values_match_exactly(
                    event.get("entry"), after.get("entry")
                )
                or not _paper_json_values_match_exactly(
                    event.get("sl_current"), after.get("sl_current")
                )
                or not _paper_json_values_match_exactly(
                    event.get("tp50"), after.get("tp50")
                )
                or not _paper_json_values_match_exactly(
                    event.get("last_price"), after.get("last_price")
                )
                or not _paper_json_values_match_exactly(
                    event.get("price"), after.get("last_price")
                )
            ):
                raise ValueError("FALCON_PAPER_EPOCH_LIFECYCLE_EVENT_INVALID")
            lifecycle_by_trade_id.setdefault(trade_id, []).append(event)

        for trade_id, position in positions_by_trade_id.items():
            trade_events = lifecycle_by_trade_id.get(trade_id, [])
            for paper_event, required in (
                ("PAPER_TP50_HIT", position.get("tp50_hit") is True),
                ("PAPER_BREAKEVEN_SET", position.get("breakeven") is True),
                ("PAPER_TRAILING_STOP_SET", position.get("trailing_active") is True),
                ("PAPER_TRADE_CLOSED", position.get("status") == "CLOSED"),
            ):
                matches = [
                    event
                    for event in trade_events
                    if event.get("paper_event") == paper_event
                ]
                if required and len(matches) != 1:
                    raise ValueError(
                        "FALCON_PAPER_EPOCH_LIFECYCLE_TRANSITION_MISSING_OR_DUPLICATE"
                    )
                if not required and matches:
                    raise ValueError(
                        "FALCON_PAPER_EPOCH_LIFECYCLE_TRANSITION_STATE_CONFLICT"
                    )
            close_events = [
                event
                for event in trade_events
                if event.get("paper_event") == "PAPER_TRADE_CLOSED"
            ]
            if close_events:
                close_event = close_events[0]
                after = close_event["after"]
                for field in (
                    "closed_at",
                    "closed_epoch",
                    "exit_price",
                    "close_reason",
                    "pnl_pct",
                    "r_result",
                ):
                    if not _paper_json_values_match_exactly(
                        after.get(field), position.get(field)
                    ) or not _paper_json_values_match_exactly(
                        close_event.get(field), position.get(field)
                    ):
                        raise ValueError(
                            "FALCON_PAPER_EPOCH_LIFECYCLE_CLOSE_SNAPSHOT_MISMATCH"
                        )
        return {
            "ready": True,
            "status": (
                "FALCON_PAPER_EPOCH_LIFECYCLE_OUTBOX_PENDING"
                if pending_count
                else "FALCON_PAPER_EPOCH_LIFECYCLE_STORAGE_READY"
            ),
            "pending_count": pending_count,
            "transitions": [
                (event["paper_event"], event.get("epoch"), event.get("close_reason"))
                for event in lifecycle_events.values()
                if event["paper_event"] != "PAPER_PRICE_UPDATED"
            ],
        }
    except Exception as exc:
        return {
            "ready": False,
            "status": f"FALCON_PAPER_EPOCH_LIFECYCLE_STORAGE_INVALID:{type(exc).__name__}",
            "pending_count": None,
        }


def _epoch_opening_matches_birth(context, position):
    """Two identical copies of an opening cannot substitute for its original facts."""
    plan = position.get("raw_plan")
    if epoch_plan_birth_error(plan, cutoff_ms=context.signal_candle_cutoff_ms):
        return False
    payload = plan["payload"]
    idem = f"FALCON-PAPER-EPOCH:{context.epoch_id}:{payload['signal_id']}"
    return (
        plan.get("idempotency_key") == position.get("idempotency_key") == idem
        and payload.get("paper_epoch_id") == position.get("paper_epoch_id") == context.epoch_id
        and payload.get("bot") == position.get("bot") == "FALCON"
        and payload.get("execution_mode") == "PAPER"
        and falcon_paper_epoch_modes_are_paper(payload)
        and falcon_paper_epoch_modes_are_paper({"mode": "PAPER", **plan})
        and _clean_symbol(payload["symbol"]) == position.get("symbol")
        and _normalize_side(payload["side"]) == position.get("side")
        and payload["setup"] == position.get("setup")
        and payload["ny_date"] == position.get("ny_date")
        and _paper_json_values_match_exactly(payload["entry"], position.get("entry"))
    )


def _falcon_paper_epoch_entry_log_state(context, positions):
    """Require a durable, epoch-owned opening event for each executor position."""
    try:
        log_path = context.state_path("paper_log")
        if not _paper_file_access_verified(log_path):
            return {
                "ready": False,
                "status": "PAPER_DATA_MOUNT_NOT_VERIFIED",
                "event_count": None,
            }
        if not paper_file_exists(log_path):
            return {
                "ready": False,
                "status": "FALCON_PAPER_EPOCH_ENTRY_LOG_MISSING",
                "event_count": None,
            }

        log_text = read_paper_text(
            log_path, encoding="utf-8", max_bytes=16 * 1024 * 1024
        )
        positions_by_trade_id = {}
        positions_by_idempotency_key = {}
        for position in positions:
            if not falcon_paper_epoch_stop_is_consistent(position):
                raise ValueError("FALCON_PAPER_EPOCH_PROTECTION_INVALID")
            if not _epoch_opening_matches_birth(context, position):
                raise ValueError("FALCON_PAPER_EPOCH_OPENING_BIRTH_INVALID")
            trade_id = position.get("trade_id")
            idem = position.get("idempotency_key")
            if (
                not isinstance(trade_id, str)
                or not trade_id.strip()
                or not isinstance(idem, str)
                or not idem.strip()
                or trade_id in positions_by_trade_id
                or idem in positions_by_idempotency_key
            ):
                raise ValueError("FALCON_PAPER_EPOCH_POSITION_IDENTITY_DUPLICATE")
            positions_by_trade_id[trade_id] = position
            positions_by_idempotency_key[idem] = position

        opened_by_trade_id = {}
        opened_by_idempotency_key = {}
        event_count = 0
        stable_fields = (
            "trade_id",
            "idempotency_key",
            "bot",
            "mode",
            "paper_epoch_id",
            "symbol",
            "side",
            "setup",
            "ny_date",
            "risk_pct",
            "entry",
            "sl_initial",
            "tp50",
            "requested_qty",
            "capital_allocated",
            "raw_plan",
            "source",
            "opened_at",
            "opened_epoch",
            "simulated_disaster_stop",
            "simulated_fill",
            "exchange_executor_called",
            "real_exchange_order_id",
        )
        for line in log_text.splitlines():
            if not line.strip():
                continue
            event = json.loads(line)
            if (
                not isinstance(event, dict)
                or str(event.get("bot") or "").strip().upper() != "FALCON"
                or not falcon_paper_epoch_modes_are_paper(event)
                or event.get("paper_epoch_id") != context.epoch_id
            ):
                raise ValueError("FALCON_PAPER_EPOCH_ENTRY_LOG_OWNERSHIP_INVALID")
            event_count += 1
            if event.get("event") != "PAPER_TRADE_OPENED":
                continue

            result = event.get("result")
            logged_position = result.get("position") if isinstance(result, dict) else None
            trade_id = event.get("trade_id")
            idem = event.get("idempotency_key")
            position = positions_by_trade_id.get(trade_id)
            if (
                not isinstance(result, dict)
                or result.get("ok") is not True
                or result.get("status") != "PAPER_OPENED"
                or result.get("exchange_executor_called") is not False
                or result.get("paper_executor_called") is not True
                or not isinstance(logged_position, dict)
                or logged_position.get("status") != "OPEN"
                or logged_position.get("sl_current") != logged_position.get("sl_initial")
                or not falcon_paper_epoch_stop_is_consistent(logged_position)
                or not falcon_paper_epoch_modes_are_paper(logged_position)
                or not isinstance(trade_id, str)
                or not trade_id.strip()
                or not isinstance(idem, str)
                or not idem.strip()
                or trade_id in opened_by_trade_id
                or idem in opened_by_idempotency_key
                or position is None
                or position.get("source") != "PAPER_EXECUTOR_INTEGRATED_V2"
                or not _paper_json_values_match_exactly(
                    position.get("idempotency_key"), idem
                )
                or any(
                    not _paper_json_values_match_exactly(
                        logged_position.get(field), position.get(field)
                    )
                    for field in stable_fields
                )
                or not _paper_json_values_match_exactly(
                    result.get("trade_id"), trade_id
                )
                or not _paper_json_values_match_exactly(
                    result.get("idempotency_key"), idem
                )
            ):
                raise ValueError("FALCON_PAPER_EPOCH_ENTRY_LOG_EVENT_INVALID")
            opened_by_trade_id[trade_id] = event
            opened_by_idempotency_key[idem] = event

        for position in positions:
            trade_id = position.get("trade_id")
            idem = position.get("idempotency_key")
            if (
                trade_id not in opened_by_trade_id
                or idem not in opened_by_idempotency_key
                or opened_by_trade_id[trade_id] is not opened_by_idempotency_key[idem]
            ):
                raise ValueError("FALCON_PAPER_EPOCH_ENTRY_LOG_EVENT_MISSING")

        return {
            "ready": True,
            "status": "FALCON_PAPER_EPOCH_ENTRY_LOG_READY",
            "event_count": event_count,
        }
    except Exception as exc:
        return {
            "ready": False,
            "status": f"FALCON_PAPER_EPOCH_ENTRY_LOG_INVALID:{type(exc).__name__}",
            "event_count": None,
        }


def _falcon_paper_epoch_runtime_state(
    *, allow_projection_latch_for_management: bool = False
) -> Dict[str, Any]:
    """Read and validate only the selected Falcon epoch's admission state.

    The legacy latch is bound and quarantined by the validated epoch manifest;
    this separate latch protects failures that occur after epoch activation.
    Missing files, a missing clear latch, or malformed state never initialize
    storage and never fall back to the shared legacy Falcon state.
    """
    if not _falcon_paper_epoch_selection_present():
        return {"ready": False, "status": "FALCON_PAPER_EPOCH_NOT_CONFIGURED"}
    try:
        positions_path, seen_path, _log_path, context = (
            _paper_state_paths_for_bot("FALCON")
        )
    except Exception as exc:
        return {
            "ready": False,
            "status": "FALCON_PAPER_EPOCH_CONFIGURATION_INVALID",
            "error_type": type(exc).__name__,
        }
    if context is None:
        return {"ready": False, "status": "FALCON_PAPER_EPOCH_CONTEXT_UNAVAILABLE"}

    latch_path = context.state_path("reconciliation_latch")
    required_paths = (positions_path, seen_path, latch_path)
    if not all(_paper_file_access_verified(path) for path in required_paths):
        return {"ready": False, "status": "PAPER_DATA_MOUNT_NOT_VERIFIED"}
    try:
        present = {path: paper_file_exists(path) for path in required_paths}
    except Exception as exc:
        return {
            "ready": False,
            "status": "FALCON_PAPER_EPOCH_STATE_READ_FAILED",
            "error_type": type(exc).__name__,
        }
    if not present[positions_path] or not present[seen_path]:
        return {
            "ready": False,
            "status": "FALCON_PAPER_EPOCH_STATE_FILES_MISSING",
        }
    if not present[latch_path]:
        return {
            "ready": False,
            "status": "FALCON_PAPER_EPOCH_LATCH_MISSING",
        }
    try:
        positions = _read_state_json(positions_path, [], required=True)
        seen = _read_state_json(seen_path, {}, required=True)
        latch = json.loads(
            read_paper_text(latch_path, encoding="utf-8", max_bytes=16384)
        )
    except Exception as exc:
        return {
            "ready": False,
            "status": "FALCON_PAPER_EPOCH_STATE_READ_FAILED",
            "error_type": type(exc).__name__,
        }
    if not _paper_state_shape_is_valid(
        positions, seen, epoch_id=context.epoch_id
    ):
        return {"ready": False, "status": "PAPER_STATE_FILES_INVALID"}
    if (
        not isinstance(latch, dict)
        or latch.get("version") != "FALCON_PAPER_EPOCH_PERSISTENCE_LATCH_V1"
        or latch.get("paper_epoch_id") != context.epoch_id
        or latch.get("legacy_history_status")
        != context.legacy_history_status
        or latch.get("legacy_latch_sha256") != context.legacy_latch_sha256
        or latch.get("source_commit") != context.source_commit
        or type(latch.get("reconciliation_required")) is not bool
    ):
        return {"ready": False, "status": "FALCON_PAPER_EPOCH_LATCH_INVALID"}
    management_only = False
    if latch["reconciliation_required"] is True:
        projection_failure_reasons = {
            "FALCON_EPOCH_EVENT_HISTORY_WRITE_FAILED",
            "FALCON_EPOCH_SIGNAL_HISTORY_WRITE_FAILED",
        }
        if not (
            allow_projection_latch_for_management is True
            and latch.get("reason") in projection_failure_reasons
        ):
            return {
                "ready": False,
                "status": "FALCON_PAPER_EPOCH_RECONCILIATION_REQUIRED",
            }
        # These failures affect only derived Redis projections. Permit the
        # position manager to continue existing epoch-owned lifecycle work,
        # but keep admission and the normal health/state readers blocked.
        management_only = True
    if not _epoch_seen_matches_positions(positions, seen):
        if not allow_projection_latch_for_management:
            return {"ready": False, "status": "FALCON_PAPER_EPOCH_SEEN_IDENTITY_CONFLICT"}
        # The manager can still protect an audited position. Require the same
        # opening log and lifecycle checks as for a failed Redis projection.
        management_only = True
    entry_log_state = _falcon_paper_epoch_entry_log_state(context, positions)
    if entry_log_state.get("ready") is not True:
        return {
            "ready": False,
            "status": entry_log_state.get("status"),
            "entry_log_ready": False,
            "entry_log_status": entry_log_state.get("status"),
            "entry_log_event_count": entry_log_state.get("event_count"),
        }
    lifecycle_state = _falcon_paper_epoch_lifecycle_storage_state(context, positions)
    open_positions = [item for item in positions if item.get("status") == "OPEN"]
    return {
        "ready": True,
        "status": (
            "FALCON_PAPER_EPOCH_MANAGEMENT_ONLY_RECONCILIATION_REQUIRED"
            if management_only
            else "FALCON_PAPER_EPOCH_STATE_READY"
        ),
        "management_only": management_only,
        "reconciliation_required": management_only,
        "lifecycle_log_ready": lifecycle_state.get("ready") is True,
        "lifecycle_log_status": lifecycle_state.get("status"),
        "lifecycle_outbox_pending_count": lifecycle_state.get("pending_count"),
        "transitions": lifecycle_state.get("transitions"),
        "entry_log_ready": True,
        "entry_log_status": entry_log_state.get("status"),
        "entry_log_event_count": entry_log_state.get("event_count"),
        "epoch_id": context.epoch_id,
        "positions": positions,
        "open_positions": open_positions,
        "open_position_count": len(open_positions),
        "pending_outcome_count": sum(
            1
            for item in positions
            if item.get("status") == "CLOSED"
            and item.get("outcome_evaluated") is not True
        ),
    }


def epoch_snapshot_error(context, positions):
    """Require the exact reconciled epoch snapshot before a manual write or outcome."""
    with _PAPER_EXECUTION_LOCK:
        state = _falcon_paper_epoch_runtime_state()
        if state.get("ready") is not True:
            return state.get("status") or "FALCON_PAPER_EPOCH_STATE_UNAVAILABLE"
        if state.get("epoch_id") != context.epoch_id or not _paper_json_values_match_exactly(
            state.get("positions"), positions
        ):
            return "FALCON_PAPER_EPOCH_SNAPSHOT_MISMATCH"
        if state.get("lifecycle_log_ready") is not True:
            return state.get("lifecycle_log_status") or "FALCON_PAPER_EPOCH_LIFECYCLE_STORAGE_INVALID"
        pending = state.get("lifecycle_outbox_pending_count")
        if type(pending) is not int or pending < 0:
            return "FALCON_PAPER_EPOCH_LIFECYCLE_STORAGE_INVALID"
        if pending != 0:
            return "FALCON_PAPER_EPOCH_LIFECYCLE_OUTBOX_PENDING"
    return None


def get_falcon_paper_epoch_positions() -> Dict[str, Any]:
    """Read only Falcon's active epoch ledger; never project shared history."""
    state = get_falcon_paper_epoch_state()
    if state.get("ok") is not True:
        return {
            "ok": False,
            "status": state.get("status") or "FALCON_PAPER_EPOCH_STATE_UNAVAILABLE",
            "generated_at": state.get("generated_at") or _now_br(),
            "falcon_paper_epoch_id": state.get("falcon_paper_epoch_id"),
            "count": None,
            "positions": None,
            "pending_outcome": None,
        }
    open_positions = state["open_positions"]
    return {
        "ok": True,
        "status": state["status"],
        "generated_at": state["generated_at"],
        "falcon_paper_epoch_id": state["falcon_paper_epoch_id"],
        "count": len(open_positions),
        "positions": open_positions,
        "pending_outcome": state["pending_outcome"],
        "source": "falcon_paper_epoch_ledger",
    }


def get_falcon_paper_epoch_state() -> Dict[str, Any]:
    """Return the validated full epoch ledger for durable admission checks."""
    with _PAPER_EXECUTION_LOCK:
        state = _falcon_paper_epoch_runtime_state()
        if state.get("ready") is not True:
            return {
                "ok": False,
                "status": state.get("status") or "FALCON_PAPER_EPOCH_STATE_UNAVAILABLE",
                "generated_at": _now_br(),
                "falcon_paper_epoch_id": state.get("epoch_id"),
                "count": None,
                "positions": None,
                "open_positions": None,
                "pending_outcome": None,
            }
        return {
            "ok": True,
            "status": state["status"],
            "generated_at": _now_br(),
            "falcon_paper_epoch_id": state["epoch_id"],
            "count": len(state["positions"]),
            "positions": state["positions"],
            "open_positions": state["open_positions"],
            "pending_outcome": state["pending_outcome_count"],
            "source": "falcon_paper_epoch_ledger",
        }


def _epoch_result_error(context, positions):
    """Caller holds the ledger lock. A manager heartbeat cannot prove current results."""
    if any(row["status"] == "CLOSED" and row.get("outcome_evaluated") is not True
           for row in positions):
        return "FALCON_PAPER_EPOCH_OUTCOME_PENDING"
    try:
        from outcome_evaluator import require_reconciled_falcon_epoch_results

        require_reconciled_falcon_epoch_results(context, positions)
    except Exception:
        return "FALCON_PAPER_EPOCH_OUTCOME_RECONCILIATION_INVALID"
    return None


def falcon_paper_epoch_report_snapshot(expected_epoch_id):
    """One reconciled read for summaries; never use Redis or legacy fallback."""
    with _PAPER_EXECUTION_LOCK:
        state = _falcon_paper_epoch_runtime_state()
        if (
            state.get("ready") is not True
            or state.get("epoch_id") != expected_epoch_id
            or state.get("lifecycle_log_ready") is not True
            or state.get("lifecycle_outbox_pending_count") != 0
            or state.get("pending_outcome_count") != 0
            or not isinstance(state.get("transitions"), list)
        ):
            raise ValueError("FALCON_PAPER_EPOCH_REPORT_UNAVAILABLE")
        context = load_configured_active_falcon_paper_epoch_context(data_root=DATA_DIR)
        if context is None or context.epoch_id != expected_epoch_id:
            raise ValueError("FALCON_PAPER_EPOCH_REPORT_CONTEXT_INVALID")
        error = _epoch_result_error(context, state["positions"])
        if error:
            raise ValueError(error)
        return state["positions"], state["transitions"]


def get_falcon_paper_epoch_management_state() -> Dict[str, Any]:
    """Read safe existing positions for management without reopening admission.

    Only a valid epoch ledger with a matching durable entry log and one of the
    explicit derived-Redis projection latch reasons or a conflicting seen cache
    may use this path. Unknown, malformed, or position latches remain unavailable.
    """
    with _PAPER_EXECUTION_LOCK:
        state = _falcon_paper_epoch_runtime_state(
            allow_projection_latch_for_management=True
        )
    if state.get("ready") is not True:
        return {
            "ok": False,
            "status": state.get("status") or "FALCON_PAPER_EPOCH_STATE_UNAVAILABLE",
            "generated_at": _now_br(),
            "falcon_paper_epoch_id": state.get("epoch_id"),
            "positions": None,
            "pending_outcome": None,
        }
    return {
        "ok": True,
        "status": state["status"],
        "generated_at": _now_br(),
        "data_mount_verified": True,
        "falcon_paper_epoch_persistence_state_ready": True,
        "falcon_paper_epoch_persistence_state_status": state["status"],
        "falcon_paper_epoch_id": state["epoch_id"],
        "falcon_paper_epoch_entry_count": len(state["positions"]),
        "positions": state["open_positions"],
        "pending_outcome": state["pending_outcome_count"],
        "falcon_paper_epoch_pending_outcome": state["pending_outcome_count"],
        "falcon_paper_epoch_lifecycle_log_ready": state["lifecycle_log_ready"],
        "falcon_paper_epoch_lifecycle_log_status": state["lifecycle_log_status"],
        "falcon_paper_epoch_lifecycle_outbox_pending": state[
            "lifecycle_outbox_pending_count"
        ],
        "falcon_paper_epoch_management_only": state.get("management_only") is True,
        "falcon_paper_epoch_admission_ready": (
            state.get("management_only") is not True
            and state["lifecycle_log_ready"] is True
            and state["lifecycle_outbox_pending_count"] == 0
        ),
        "source": "validated_epoch_management_ledger",
    }


def _write_json(path: Path, payload: Any) -> bool:
    """Durably replace one PAPER state file; report failures to the caller."""
    return write_json_atomically(path, payload)


def _append_jsonl(path: Path, payload: Dict[str, Any]) -> bool:
    if not _paper_file_access_verified(path):
        return False
    append_paper_text(
        path,
        json.dumps(payload, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return True


def _safe_float(value: Any, default: Optional[float] = None) -> Optional[float]:
    try:
        if value is None:
            return default
        result = float(value)
        return result if math.isfinite(result) else default
    except Exception:
        return default


def _clean_symbol(symbol: Any) -> Optional[str]:
    if not symbol:
        return None
    return str(symbol).replace("/", "").replace(":USDT", "").replace("-", "").upper()


def _normalize_side(side: Any) -> Optional[str]:
    if not side:
        return None
    s = str(side).upper().strip()
    if s in {"BUY", "LONG"}:
        return "LONG"
    if s in {"SELL", "SHORT"}:
        return "SHORT"
    return None


def _extract_plan(engine_payload: Dict[str, Any]) -> Dict[str, Any]:
    """
    Aceita:
    1) resultado do Execution Engine: {"payload": {"plan": {...}}}
    2) payload interno do Engine: {"plan": {...}}
    3) plano direto do Orchestrator
    """
    if not isinstance(engine_payload, dict):
        return {}

    if isinstance(engine_payload.get("payload"), dict) and isinstance(engine_payload["payload"].get("plan"), dict):
        return engine_payload["payload"]["plan"]

    if isinstance(engine_payload.get("plan"), dict):
        return engine_payload["plan"]

    if "idempotency_key" in engine_payload and isinstance(engine_payload.get("payload"), dict):
        return engine_payload

    return {}


def _build_trade_id(plan: Dict[str, Any]) -> str:
    payload = plan.get("payload") if isinstance(plan.get("payload"), dict) else {}

    raw = {
        "idempotency_key": plan.get("idempotency_key"),
        "symbol": _clean_symbol(payload.get("symbol")),
        "side": _normalize_side(payload.get("side")),
        "bot": payload.get("bot"),
        "setup": payload.get("setup"),
        "entry": payload.get("entry"),
    }
    encoded = json.dumps(raw, sort_keys=True, ensure_ascii=False)
    return "PAPER-" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:20].upper()


def validate_paper_plan(plan: Dict[str, Any]) -> Dict[str, Any]:
    errors = []
    warnings = []

    payload = plan.get("payload") if isinstance(plan.get("payload"), dict) else {}

    idempotency_key = plan.get("idempotency_key")
    if isinstance(idempotency_key, str):
        idempotency_key = idempotency_key.strip()
    symbol = _clean_symbol(payload.get("symbol"))
    side = _normalize_side(payload.get("side"))
    bot = payload.get("bot")
    setup = payload.get("setup")
    entry = _safe_float(payload.get("entry"))
    sl = _safe_float(payload.get("sl"))
    tp50 = _safe_float(payload.get("tp50"))
    risk_pct = _safe_float(payload.get("risk_pct"))
    requested_qty = _safe_float(plan.get("requested_qty"))
    capital_allocated = _safe_float(plan.get("capital_allocated"))

    if not isinstance(idempotency_key, str) or not idempotency_key:
        errors.append("idempotency_key ausente ou inválida")
    if not symbol:
        errors.append("symbol ausente")
    if side not in {"LONG", "SHORT"}:
        errors.append("side inválido ou ausente")
    if entry is None or entry <= 0:
        errors.append("entry inválido ou ausente")
    if sl is None or sl <= 0:
        errors.append("sl inválido ou ausente")
    if tp50 is None or tp50 <= 0:
        warnings.append("tp50 ausente ou inválido")
    if not bot:
        warnings.append("bot ausente")
    if not setup:
        warnings.append("setup ausente")
    if requested_qty is None or requested_qty <= 0:
        errors.append("requested_qty ausente ou não positivo")

    if side == "LONG" and entry and sl and sl >= entry:
        errors.append("SL de LONG deve ficar abaixo da entrada")
    if side == "SHORT" and entry and sl and sl <= entry:
        errors.append("SL de SHORT deve ficar acima da entrada")

    if plan.get("status") not in {"READY_FOR_EXECUTION", "PLAN_CREATED", None}:
        warnings.append(f"status do plano incomum: {plan.get('status')}")

    return {
        "ok": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "normalized": {
            "idempotency_key": idempotency_key,
            "symbol": symbol,
            "side": side,
            "bot": bot,
            "setup": setup,
            "entry": entry,
            "sl": sl,
            "tp50": tp50,
            "risk_pct": risk_pct,
            "requested_qty": requested_qty,
            "capital_allocated": capital_allocated,
            "ny_date": payload.get("ny_date"),
            "signal_id": payload.get("signal_id"),
            "paper_epoch_id": payload.get("paper_epoch_id"),
            "execution_mode": payload.get("execution_mode"),
        },
    }


def _epoch_symbol_denial(positions, incoming):
    """Recheck Falcon's symbol policy under the ledger lock, even outside the scanner."""
    bots = getattr(sys.modules.get("main"), "LOADED_BOTS", None)
    falcon = bots.get("FALCON") if isinstance(bots, dict) else None
    # Relax a limit only when the active Falcon explicitly does so.
    allow_setups = getattr(falcon, "ALLOW_SAME_SYMBOL_BOTH_SETUPS", False) is True
    daily = getattr(falcon, "ONE_TRADE_PER_SYMBOL_PER_DAY", True) is not False
    symbol = incoming["symbol"].strip().upper()
    setup = incoming["setup"]
    if not symbol or not isinstance(setup, str) or not setup.strip():
        return "FALCON_PAPER_EPOCH_SIGNAL_IDENTITY_INVALID"
    for row in positions:
        if str(row.get("symbol") or "").strip().upper() != symbol:
            continue
        if row["status"] == "OPEN" and (
            not allow_setups or not row.get("setup")
            or str(row["setup"]).strip().upper() == setup.strip().upper()
        ):
            return "FALCON_POSITION_ALREADY_OPEN"
        if daily and (not row.get("ny_date") or row["ny_date"] == incoming["ny_date"]):
            return "FALCON_DAILY_TRADE_ALREADY_RECORDED"
    return None


@contextmanager
def _epoch_entry_lease(epoch_context):
    """Count local PAPER writes as shutdown work, without taking the LIVE entry lock."""
    if epoch_context is None:
        yield True
        return
    if not RUNTIME_DRAIN.try_enter_management_cycle():
        yield False
        return
    try:
        yield True
    finally:
        RUNTIME_DRAIN.leave_management_cycle()


def execute_paper_from_engine(engine_payload: Dict[str, Any]) -> Dict[str, Any]:
    """
    Função chamada pelo Execution Engine V2 quando mode=PAPER.
    """
    plan = _extract_plan(engine_payload)
    payload = plan.get("payload")
    if isinstance(payload, dict):
        # Snapshot the mutable envelope before selecting a store or waiting on
        # the execution lock. The canonical birth JSON itself is immutable.
        payload = dict(payload)
        if isinstance(payload.get("signal_identity_receipt"), dict):
            payload["signal_identity_receipt"] = dict(payload["signal_identity_receipt"])
        plan = {**plan, "payload": payload}
    else:
        payload = {}
    validation = validate_paper_plan(plan)
    normalized = validation["normalized"]
    idem = normalized["idempotency_key"]
    marked = (
        isinstance(idem, str) and idem.upper().startswith("FALCON-PAPER-EPOCH:")
        or any(k in part for part in (plan, payload)
               for k in ("paper_epoch_id", "signal_birth_json", "signal_identity_receipt"))
    )
    # Rejected or disabled entries must not even log into the shared store.
    isolation_required = _falcon_paper_epoch_selection_present()
    owner = normalized["bot"]
    falcon = str(owner or "").strip().upper() == "FALCON"
    # An on-disk barrier cannot establish a marked plan's identity.
    selectors_present = bool(
        os.environ.get(FALCON_PAPER_EPOCH_ID_ENV)
        and os.environ.get(FALCON_PAPER_EPOCH_SOURCE_COMMIT_ENV)
    )
    if (marked and (not selectors_present or owner != "FALCON")) or (
        isolation_required and falcon and owner != "FALCON"
    ):
        return {"ok": False, "payload": {
            "ok": False,
            "status": "FALCON_PAPER_EPOCH_PLAN_IDENTITY_MISMATCH",
            "exchange_executor_called": False,
            "paper_executor_called": True,
        }}
    max_open_positions = _paper_max_open_positions()

    if not PAPER_EXECUTION_ENABLED:
        result = {
            "ok": False,
            "status": "PAPER_BLOCKED",
            "reason": "CENTRAL_PAPER_EXECUTION_ENABLED=false",
            "version": VERSION,
            "generated_at": _now_br(),
            "errors": ["paper execution desabilitada por env"],
            "warnings": validation["warnings"],
            "exchange_executor_called": False,
            "paper_executor_called": True,
        }
        _append_paper_rejection_event(
            normalized.get("bot"), "PAPER_BLOCKED", result
        )
        return {"ok": False, "payload": result}

    if not validation["ok"]:
        result = {
            "ok": False,
            "status": "PAPER_INVALID_PLAN",
            "reason": "plano inválido para execução paper",
            "version": VERSION,
            "generated_at": _now_br(),
            "errors": validation["errors"],
            "warnings": validation["warnings"],
            "exchange_executor_called": False,
            "paper_executor_called": True,
        }
        _append_paper_rejection_event(
            normalized.get("bot"), "PAPER_INVALID_PLAN", result
        )
        return {"ok": False, "payload": result}

    try:
        positions_file, seen_file, log_file, epoch_context = (
            _paper_state_paths_for_bot(normalized.get("bot"))
        )
    except Exception as exc:
        result = {
            "ok": False,
            "status": "FALCON_PAPER_EPOCH_CONFIGURATION_INVALID",
            "reason": "autoridade da epoch PAPER não foi validada; execução bloqueada",
            "version": VERSION,
            "generated_at": _now_br(),
            "errors": ["FALCON_PAPER_EPOCH_CONFIGURATION_INVALID"],
            "error_type": type(exc).__name__,
            "warnings": validation["warnings"],
            "exchange_executor_called": False,
            "paper_executor_called": True,
        }
        return {"ok": False, "payload": result}

    if (marked or (isolation_required and falcon)) and epoch_context is None:
        return {"ok": False, "payload": {
            "ok": False,
            "status": "FALCON_PAPER_EPOCH_CONFIGURATION_INVALID",
            "exchange_executor_called": False,
            "paper_executor_called": True,
        }}
    if epoch_context is not None:
        signal_id = normalized.get("signal_id")
        expected_idempotency_key = (
            "FALCON-PAPER-EPOCH:"
            + epoch_context.epoch_id
            + ":"
            + signal_id.strip()
            if isinstance(signal_id, str) and signal_id.strip()
            else None
        )
        if (
            normalized.get("paper_epoch_id") != epoch_context.epoch_id
            or normalized.get("execution_mode") != "PAPER"
            or not falcon_paper_epoch_modes_are_paper(plan["payload"])
            or not falcon_paper_epoch_modes_are_paper({"mode": "PAPER", **plan})
            or normalized.get("idempotency_key") != expected_idempotency_key
            or plan.get("idempotency_key") != expected_idempotency_key
        ):
            result = {
                "ok": False,
                "status": "FALCON_PAPER_EPOCH_PLAN_IDENTITY_MISMATCH",
                "reason": "plano PAPER não corresponde à epoch ativa",
                "version": VERSION,
                "generated_at": _now_br(),
                "errors": ["FALCON_PAPER_EPOCH_PLAN_IDENTITY_MISMATCH"],
                "warnings": validation["warnings"],
                "exchange_executor_called": False,
                "paper_executor_called": True,
            }
            return {"ok": False, "payload": result}
        ny_date = normalized.get("ny_date")
        try:
            parsed_ny_date = datetime.strptime(ny_date, "%Y-%m-%d")
        except (TypeError, ValueError):
            parsed_ny_date = None
        if parsed_ny_date is None or parsed_ny_date.strftime("%Y-%m-%d") != ny_date:
            result = {
                "ok": False,
                "status": "FALCON_PAPER_EPOCH_SIGNAL_DATE_INVALID",
                "reason": "a data NY do sinal é necessária para o limite diário persistente",
                "version": VERSION,
                "generated_at": _now_br(),
                "errors": ["FALCON_PAPER_EPOCH_SIGNAL_DATE_INVALID"],
                "warnings": validation["warnings"],
                "exchange_executor_called": False,
                "paper_executor_called": True,
            }
            return {"ok": False, "payload": result}

    persistence = _paper_persistence_guard()
    if not persistence["allowed"]:
        result = {
            "ok": False,
            "status": "PAPER_PERSISTENCE_BLOCKED",
            "reason": "espaço persistente insuficiente ou indisponível; nova posição PAPER bloqueada",
            "version": VERSION,
            "generated_at": _now_br(),
            "idempotency_key": normalized["idempotency_key"],
            "persistence": persistence,
            "errors": ["PAPER_PERSISTENT_DISK_BELOW_MINIMUM_OR_UNAVAILABLE"],
            "warnings": validation["warnings"],
            "exchange_executor_called": False,
            "paper_executor_called": True,
        }
        return {"ok": False, "payload": result}

    if max_open_positions is None:
        result = {
            "ok": False,
            "status": "PAPER_POSITION_LIMIT_CONFIG_INVALID",
            "reason": "limite de posições PAPER inválido; execução bloqueada",
            "version": VERSION,
            "generated_at": _now_br(),
            "errors": ["CENTRAL_PAPER_MAX_OPEN_POSITIONS_INVALID"],
            "warnings": validation["warnings"],
            "exchange_executor_called": False,
            "paper_executor_called": True,
        }
        return {"ok": False, "payload": result}

    idem = normalized["idempotency_key"]
    trade_id = _build_trade_id(plan)
    opened_at = _now_br()
    simulated_fill = {
        "status": "SIMULATED_FULL",
        "price": normalized["entry"],
        "requested_quantity": normalized["requested_qty"],
        "filled_quantity": normalized["requested_qty"],
        "filled_at": opened_at,
        "source": "PAPER_SIMULATED_ENTRY_PRICE",
        "exchange_order_sent": False,
    }

    position = {
        "trade_id": trade_id,
        "idempotency_key": idem,
        "status": "OPEN",
        "mode": "PAPER",
        "source": "PAPER_EXECUTOR_INTEGRATED_V2",
        "opened_at": opened_at,
        "opened_epoch": time.time(),
        "symbol": normalized["symbol"],
        "side": normalized["side"],
        "bot": normalized["bot"],
        "setup": normalized["setup"],
        "entry": normalized["entry"],
        "simulated_fill": simulated_fill,
        "sl_initial": normalized["sl"],
        "sl_current": normalized["sl"],
        "tp50": normalized["tp50"],
        "risk_pct": normalized["risk_pct"],
        "requested_qty": normalized["requested_qty"],
        "capital_allocated": normalized["capital_allocated"],
        **({"ny_date": normalized["ny_date"]} if normalized.get("ny_date") else {}),
        "tp50_hit": False,
        "breakeven": False,
        "trailing_active": False,
        "exit_price": None,
        "closed_at": None,
        "close_reason": None,
        "pnl_pct": None,
        "r_result": None,
        "exchange_executor_called": False,
        "real_exchange_order_id": None,
        "lifecycle_registered": False,
        "outcome_evaluated": False,
        "raw_plan": plan,
        **(
            {"paper_epoch_id": epoch_context.epoch_id}
            if epoch_context is not None
            else {}
        ),
        "notes": [
            "Posição paper aberta pelo Execution Engine V2.",
            "Nenhuma ordem real enviada.",
            "Próxima integração: Trade Lifecycle Manager.",
        ],
    }

    if epoch_context is not None:
        position["simulated_disaster_stop"] = build_epoch_disaster_stop(position)
        if not falcon_paper_epoch_stop_is_consistent(position):
            return {"ok": False, "payload": {
                "ok": False,
                "status": "FALCON_PAPER_EPOCH_PROTECTION_INVALID",
                "exchange_executor_called": False,
                "paper_executor_called": True,
            }}

    # Obtain a fresh sample before taking the disk lock; recheck the exact
    # admitted identities under that lock, including direct engine calls.
    projection_ids = None
    if (
        epoch_context is not None
        and not RUNTIME_DRAIN.is_draining()
        and _falcon_paper_epoch_manager_gate(epoch_context)["ready"]
    ):
        try:
            falcon = sys.modules["main"].LOADED_BOTS["FALCON"]
            projection_ids = falcon._falcon_epoch_entry_evidence(epoch_context)
        except Exception:
            projection_ids = None

    with _PAPER_EXECUTION_LOCK, _epoch_entry_lease(epoch_context) as admitted:
        if not admitted:
            return {"ok": False, "payload": {
                "ok": False,
                "status": "ENTRY_BLOCKED_RUNTIME_DRAIN",
                "errors": ["RUNTIME_DRAINING"],
                "exchange_executor_called": False,
                "paper_executor_called": True,
            }}
        if str(normalized.get("bot") or "").upper().strip() == "FALCON":
            reconciliation_gate = _falcon_paper_reconciliation_gate()
            if reconciliation_gate.get("blocked") is True:
                result = {
                    "ok": False,
                    "status": reconciliation_gate.get("status")
                    or "FALCON_PAPER_RECONCILIATION_REQUIRED",
                    "reason": "reconciliação PAPER do Falcon pendente; nova entrada bloqueada",
                    "version": VERSION,
                    "generated_at": _now_br(),
                    "errors": [
                        reconciliation_gate.get("status")
                        or "FALCON_PAPER_RECONCILIATION_REQUIRED"
                    ],
                    "warnings": validation["warnings"],
                    "exchange_executor_called": False,
                    "paper_executor_called": True,
                }
                return {"ok": False, "payload": result}

        if not (
            _paper_file_access_verified(positions_file)
            and _paper_file_access_verified(seen_file)
        ):
            result = {
                "ok": False,
                "status": "PAPER_DATA_MOUNT_NOT_VERIFIED",
                "reason": "caminho do estado PAPER não foi validado; execução bloqueada",
                "version": VERSION,
                "generated_at": _now_br(),
                "errors": ["PAPER_DATA_MOUNT_NOT_VERIFIED"],
                "warnings": validation["warnings"],
                "exchange_executor_called": False,
                "paper_executor_called": True,
            }
            return {"ok": False, "payload": result}

        try:
            positions_file_present = paper_file_exists(positions_file)
            seen_file_present = paper_file_exists(seen_file)
        except OSError:
            positions_file_present = False
            seen_file_present = False
        if not positions_file_present:
            result = {
                "ok": False,
                "status": "PAPER_STATE_UNINITIALIZED",
                "reason": "ledger PAPER ausente; estado desconhecido, nova execução bloqueada",
                "version": VERSION,
                "generated_at": _now_br(),
                "idempotency_key": idem,
                "errors": ["PAPER_POSITION_LEDGER_MISSING"],
                "warnings": validation["warnings"],
                "exchange_executor_called": False,
                "paper_executor_called": True,
            }
            return {"ok": False, "payload": result}

        try:
            seen = _read_state_json(
                seen_file, {}, required=seen_file_present
            ) if seen_file_present else {}
            positions = _read_state_json(
                positions_file, [], required=True
            )
        except Exception:
            seen, positions = None, None
        if not _paper_state_shape_is_valid(
            positions,
            seen,
            epoch_id=epoch_context.epoch_id if epoch_context is not None else None,
        ):
            result = {
                "ok": False,
                "status": "PAPER_STATE_INVALID",
                "reason": "estado PAPER inválido ou sem identidade idempotente; execução bloqueada",
                "version": VERSION,
                "generated_at": _now_br(),
                "idempotency_key": idem,
                "errors": ["estado PAPER não preserva formato e identidade idempotente válidos"],
                "warnings": validation["warnings"],
                "exchange_executor_called": False,
                "paper_executor_called": True,
            }
            return {"ok": False, "payload": result}

        if epoch_context is not None:
            # Even a direct engine call must recheck the durable epoch latch
            # and current manager heartbeat under the ledger lock. A prior
            # scanner health check cannot authorize a post-restart write.
            error = epoch_snapshot_error(epoch_context, positions)
            if not error:
                error = epoch_plan_error(
                    plan, cutoff_ms=getattr(epoch_context, "signal_candle_cutoff_ms", None)
                )
            if not error:
                error = _epoch_result_error(epoch_context, positions)
            if not error:
                manager = _falcon_paper_epoch_manager_gate(epoch_context)
                if manager.get("ready") is not True:
                    error = manager.get("status") or "FALCON_PAPER_EPOCH_MANAGER_NOT_READY"
                else:
                    # An aggregate override must not relax the scanner's own
                    # cap when a second producer enters the locked executor.
                    max_open_positions = min(max_open_positions, manager["manager_limit"])
            if error:
                return {"ok": False, "payload": {
                    "ok": False,
                    "status": error,
                    "reason": "estado ou gerenciador da epoch PAPER não está pronto",
                    "version": VERSION,
                    "generated_at": _now_br(),
                    "idempotency_key": idem,
                    "errors": [error],
                    "warnings": validation["warnings"],
                    "exchange_executor_called": False,
                    "paper_executor_called": True,
                }}

        existing_position = next(
            (
                item for item in positions
                if isinstance(item, dict) and str(item.get("idempotency_key") or "") == str(idem)
            ),
            None,
        )
        seen_entry = seen.get(idem)
        if idem in seen or existing_position is not None:
            # The position ledger is also an idempotency source of truth: this
            # covers a crash after positions were committed but before the seen cache.
            if not isinstance(seen_entry, dict):
                seen_entry = {}
            if existing_position is not None and idem not in seen:
                seen[idem] = {
                    "seen_at": existing_position.get("opened_at") or _now_br(),
                    "trade_id": existing_position.get("trade_id"),
                    "symbol": existing_position.get("symbol"),
                    "side": existing_position.get("side"),
                    "recovered_from_position_ledger": True,
                    **(
                        {
                            "bot": "FALCON",
                            "mode": "PAPER",
                            "paper_epoch_id": epoch_context.epoch_id,
                            "setup": existing_position.get("setup"),
                        }
                        if epoch_context is not None
                        else {}
                    ),
                }
                _write_json(seen_file, seen)
            result = {
                "ok": False,
                "status": "PAPER_DUPLICATE_BLOCKED",
                "reason": "idempotency_key já executada em PAPER",
                "version": VERSION,
                "generated_at": _now_br(),
                "idempotency_key": idem,
                "previous_seen_at": seen_entry.get("seen_at"),
                "trade_id": (existing_position or {}).get("trade_id") or seen_entry.get("trade_id"),
                "errors": ["execução paper duplicada"],
                "warnings": validation["warnings"],
                "exchange_executor_called": False,
                "paper_executor_called": True,
            }
            try:
                _append_jsonl(log_file, {
                    "event": "PAPER_DUPLICATE_BLOCKED",
                    **(
                        {
                            "bot": "FALCON",
                            "mode": "PAPER",
                            "paper_epoch_id": epoch_context.epoch_id,
                        }
                        if epoch_context is not None
                        else {}
                    ),
                    "payload": result,
                })
            except Exception:
                pass
            return {"ok": False, "payload": result}

        if epoch_context is not None:
            denial = _epoch_symbol_denial(positions, normalized)
            if denial:
                return {"ok": False, "payload": {
                    "ok": False, "status": denial, "errors": [denial],
                    "version": VERSION, "generated_at": _now_br(),
                    "idempotency_key": idem,
                    "exchange_executor_called": False, "paper_executor_called": True,
                }}

        open_position_count = sum(
            1
            for item in positions
            if isinstance(item, dict) and item.get("status") == "OPEN"
        )
        if open_position_count >= max_open_positions:
            result = {
                "ok": False,
                "status": "PAPER_MAX_OPEN_POSITIONS_REACHED",
                "reason": "limite agregado de posições PAPER atingido",
                "version": VERSION,
                "generated_at": _now_br(),
                "idempotency_key": idem,
                "open_positions": open_position_count,
                "max_open_positions": max_open_positions,
                "errors": ["PAPER_MAX_OPEN_POSITIONS_REACHED"],
                "warnings": validation["warnings"],
                "exchange_executor_called": False,
                "paper_executor_called": True,
            }
            try:
                _append_jsonl(log_file, {
                    "event": result["status"],
                    **(
                        {
                            "bot": "FALCON",
                            "mode": "PAPER",
                            "paper_epoch_id": epoch_context.epoch_id,
                        }
                        if epoch_context is not None
                        else {}
                    ),
                    "payload": result,
                })
            except Exception:
                pass
            return {"ok": False, "payload": result}

        if epoch_context is not None and projection_ids != tuple(row["trade_id"] for row in positions):
            error = "FALCON_PAPER_EPOCH_REDIS_PROJECTION_UNVERIFIED"
            return {"ok": False, "payload": {
                "ok": False, "status": error, "errors": [error],
                "version": VERSION, "generated_at": _now_br(),
                "idempotency_key": idem,
                "exchange_executor_called": False, "paper_executor_called": True,
            }}

        if not seen_file_present:
            result = {
                "ok": False,
                "status": "PAPER_STATE_UNINITIALIZED",
                "reason": "cache de idempotência PAPER ausente; nova execução bloqueada",
                "version": VERSION,
                "generated_at": _now_br(),
                "idempotency_key": idem,
                "errors": ["PAPER_IDEMPOTENCY_STATE_MISSING"],
                "warnings": validation["warnings"],
                "exchange_executor_called": False,
                "paper_executor_called": True,
            }
            return {"ok": False, "payload": result}

        positions.append(position)
        # Recheck immediately before the atomic position-ledger replacement.
        persistence = _paper_persistence_guard()
        if not persistence["allowed"]:
            result = {
                "ok": False,
                "status": "PAPER_PERSISTENCE_BLOCKED",
                "reason": "espaço persistente caiu abaixo do mínimo antes da gravação",
                "version": VERSION,
                "generated_at": _now_br(),
                "idempotency_key": idem,
                "persistence": persistence,
                "errors": ["PAPER_PERSISTENT_DISK_BELOW_MINIMUM_OR_UNAVAILABLE"],
                "warnings": validation["warnings"],
                "exchange_executor_called": False,
                "paper_executor_called": True,
            }
            return {"ok": False, "payload": result}
        if not _write_json(positions_file, positions):
            result = {
                "ok": False,
                "status": "PAPER_STATE_PERSISTENCE_FAILED",
                "reason": "posição PAPER não foi persistida; execução bloqueada",
                "version": VERSION,
                "generated_at": _now_br(),
                "idempotency_key": idem,
                "errors": ["falha ao persistir paper_integrated_positions.json"],
                "warnings": validation["warnings"],
                "exchange_executor_called": False,
                "paper_executor_called": True,
            }
            return {"ok": False, "payload": result}

        seen[idem] = {
            "seen_at": _now_br(),
            "trade_id": trade_id,
            "symbol": normalized["symbol"],
            "side": normalized["side"],
            "bot": normalized["bot"],
            "setup": normalized["setup"],
            "mode": "PAPER",
            **(
                {"paper_epoch_id": epoch_context.epoch_id}
                if epoch_context is not None
                else {}
            ),
        }
        seen_persisted = _write_json(seen_file, seen)

        result = {
            "ok": True,
            "status": "PAPER_OPENED",
            "version": VERSION,
            "generated_at": _now_br(),
            "trade_id": trade_id,
            "idempotency_key": idem,
            "position": position,
            "errors": [],
            "warnings": validation["warnings"] + ([] if seen_persisted else [
                "marcador de idempotência pendente; retry será bloqueado pelo ledger de posições"
            ]),
            "exchange_executor_called": False,
            "paper_executor_called": True,
            "real_execution_enabled": REAL_EXECUTION_ENABLED,
            "paper_execution_enabled": PAPER_EXECUTION_ENABLED,
        }

        entry_log_persisted = False
        try:
            entry_log_persisted = _append_jsonl(log_file, {
                "event": "PAPER_TRADE_OPENED",
                "version": VERSION,
                "generated_at": _now_br(),
                "epoch": time.time(),
                **(
                    {
                        "bot": "FALCON",
                        "mode": "PAPER",
                        "paper_epoch_id": epoch_context.epoch_id,
                    }
                    if epoch_context is not None
                    else {}
                ),
                "trade_id": trade_id,
                "idempotency_key": idem,
                "result": result,
            })
        except Exception:
            entry_log_persisted = False

        if epoch_context is not None and not entry_log_persisted:
            result.update(
                {
                    "ok": False,
                    "status": "FALCON_PAPER_EPOCH_ENTRY_AUDIT_LOG_FAILED",
                    "position_persisted": True,
                    "entry_audit_log_persisted": False,
                    "errors": ["FALCON_PAPER_EPOCH_ENTRY_AUDIT_LOG_FAILED"],
                }
            )
            result["warnings"].append(
                "posição PAPER persistida, mas o log de abertura falhou; epoch bloqueada"
            )
            return {"ok": False, "payload": result}

        if not entry_log_persisted:
            result["warnings"].append(
                "posição PAPER persistida, mas o log de auditoria falhou"
            )

        return {"ok": True, "payload": result}


def _paper_integrated_health_locked() -> Dict[str, Any]:
    max_open_positions = _paper_max_open_positions()
    falcon_reconciliation = _falcon_paper_reconciliation_gate()
    epoch_configured = _falcon_paper_epoch_selection_present()
    epoch_context = None
    epoch_positions_path = None
    epoch_seen_path = None
    epoch_log_path = None
    epoch_context_error = None
    if epoch_configured:
        try:
            (
                epoch_positions_path,
                epoch_seen_path,
                epoch_log_path,
                epoch_context,
            ) = _paper_state_paths_for_bot("FALCON")
        except Exception as exc:
            epoch_context_error = type(exc).__name__

    epoch_runtime_state = (
        _falcon_paper_epoch_runtime_state()
        if epoch_configured
        else {"ready": False, "status": "NOT_CONFIGURED"}
    )
    # The verified ACTIVE manifest quarantines the legacy latch independently
    # of any newer failure in the selected epoch. A process restart clears the
    # in-memory warning, not the epoch's own persisted reconciliation request.
    legacy_quarantined = bool(
        epoch_configured
        and epoch_context is not None
        and getattr(epoch_context, "legacy_history_status", None) == "QUARANTINED_UNRECONCILED"
    )
    if (
        epoch_configured
        and epoch_runtime_state.get("status") in {
            "FALCON_PAPER_EPOCH_RECONCILIATION_REQUIRED",
            "FALCON_PAPER_EPOCH_SEEN_IDENTITY_CONFLICT",
        }
        and falcon_reconciliation.get("blocked") is False
    ):
        falcon_reconciliation = {"blocked": True, "status": epoch_runtime_state["status"]}
    epoch_manager = (
        _falcon_paper_epoch_manager_gate(epoch_context)
        if epoch_configured
        else {"ready": False, "status": "NOT_CONFIGURED"}
    )

    required_paths = [PAPER_POSITIONS_FILE, PAPER_SEEN_FILE]
    if epoch_configured and epoch_context is not None:
        required_paths.extend([epoch_positions_path, epoch_seen_path])
    path_verified = {
        str(path): bool(path is not None and _paper_file_access_verified(path))
        for path in required_paths
    }
    mount_verified = _paper_data_mount_verified() and all(path_verified.values())

    # Keep presence informational even when the mount guard fails, matching
    # the existing health contract; never read contents unless all guards pass.
    try:
        presence = {str(path): paper_file_exists(path) for path in required_paths}
    except OSError:
        presence = {}
        mount_verified = False
    positions_file_present = presence.get(str(PAPER_POSITIONS_FILE), False)
    seen_file_present = presence.get(str(PAPER_SEEN_FILE), False)
    epoch_positions_file_present = (
        presence.get(str(epoch_positions_path), False) if epoch_configured else None
    )
    epoch_seen_file_present = (
        presence.get(str(epoch_seen_path), False) if epoch_configured else None
    )
    state_files_present = bool(presence and all(presence.values()))
    if epoch_configured and epoch_context is None:
        # Without a verified active epoch context, shared legacy Falcon state
        # has no authorized read projection and must not be reported as current.
        state_files_present = False
        state_files_status = (
            (
                f"FALCON_PAPER_EPOCH_CONTEXT_LOAD_FAILED:{epoch_context_error}"
                if epoch_context_error
                else falcon_reconciliation.get("status")
            )
            or "FALCON_PAPER_EPOCH_CONTEXT_UNAVAILABLE"
        )
    elif not mount_verified:
        state_files_status = "PAPER_DATA_MOUNT_NOT_VERIFIED"
    elif not state_files_present:
        shared_state_present = bool(
            presence.get(str(PAPER_POSITIONS_FILE), False)
            and presence.get(str(PAPER_SEEN_FILE), False)
        )
        state_files_status = (
            "FALCON_PAPER_EPOCH_STATE_FILES_MISSING"
            if epoch_configured and shared_state_present
            else "PAPER_STATE_FILES_MISSING"
        )
    else:
        state_files_status = "PAPER_STATE_FILES_INVALID"

    legacy_positions = legacy_seen = epoch_positions = epoch_seen = None
    state_files_valid = False
    if state_files_present and mount_verified:
        try:
            legacy_positions = _read_state_json(
                PAPER_POSITIONS_FILE, [], required=True
            )
            legacy_seen = _read_state_json(PAPER_SEEN_FILE, {}, required=True)
            if epoch_configured:
                epoch_positions = _read_state_json(epoch_positions_path, [], required=True)
                epoch_seen = _read_state_json(epoch_seen_path, {}, required=True)
        except Exception:
            state_files_status = "PAPER_STATE_FILES_INVALID"
        else:
            state_files_valid = _paper_state_shape_is_valid(
                legacy_positions, legacy_seen
            )
            if epoch_configured:
                state_files_valid = bool(
                    state_files_valid
                    and _paper_state_shape_is_valid(
                        epoch_positions,
                        epoch_seen,
                        epoch_id=epoch_context.epoch_id,
                    )
                    and _epoch_seen_matches_positions(epoch_positions, epoch_seen)
                )
            state_files_status = (
                "PAPER_STATE_FILES_PRESENT" if state_files_valid else "PAPER_STATE_FILES_INVALID"
            )

    quarantined_legacy_falcon_count = None
    if state_files_valid:
        if epoch_configured:
            quarantined_legacy_falcon_count = sum(
                1 for p in legacy_positions if _is_legacy_falcon_position(p)
            )
            positions = [
                p for p in legacy_positions if not _is_legacy_falcon_position(p)
            ] + epoch_positions
            seen_count = len(legacy_seen) + len(epoch_seen)
        else:
            positions = legacy_positions
            seen_count = len(legacy_seen)
        open_positions = [p for p in positions if p.get("status") == "OPEN"]
        closed_positions = [p for p in positions if p.get("status") == "CLOSED"]
        pending_outcome = [p for p in closed_positions if not p.get("outcome_evaluated")]
        total_count = len(positions)
        open_count = len(open_positions)
        closed_count = len(closed_positions)
        pending_outcome_count = len(pending_outcome)
    else:
        total_count = open_count = closed_count = pending_outcome_count = seen_count = None

    admission_ready = bool(
        not PAPER_EXECUTION_ENABLED
        or (
            mount_verified
            and state_files_valid
            and max_open_positions is not None
            and falcon_reconciliation.get("blocked") is not True
        )
    )
    if not epoch_configured:
        epoch_admission_ready = None
        epoch_runtime_integration_ready = None
        epoch_admission_status = "NOT_CONFIGURED"
    elif epoch_context is None:
        epoch_admission_ready = False
        epoch_runtime_integration_ready = False
        epoch_admission_status = (
            f"FALCON_PAPER_EPOCH_CONTEXT_LOAD_FAILED:{epoch_context_error}"
            if epoch_context_error
            else "FALCON_PAPER_EPOCH_CONTEXT_UNAVAILABLE"
        )
    elif not PAPER_EXECUTION_ENABLED:
        epoch_admission_ready = False
        epoch_runtime_integration_ready = False
        epoch_admission_status = "PAPER_EXECUTOR_DISABLED"
    elif RUNTIME_DRAIN.is_draining():
        epoch_admission_ready = False
        epoch_runtime_integration_ready = False
        epoch_admission_status = "ENTRY_BLOCKED_RUNTIME_DRAIN"
    elif not mount_verified:
        epoch_admission_ready = False
        epoch_runtime_integration_ready = False
        epoch_admission_status = "PAPER_DATA_MOUNT_NOT_VERIFIED"
    elif epoch_runtime_state.get("ready") is not True:
        epoch_admission_ready = False
        epoch_runtime_integration_ready = False
        epoch_admission_status = (
            epoch_runtime_state.get("status")
            or "FALCON_PAPER_EPOCH_STATE_UNAVAILABLE"
        )
    elif epoch_runtime_state.get("lifecycle_log_ready") is not True:
        epoch_admission_ready = False
        epoch_runtime_integration_ready = False
        epoch_admission_status = (
            epoch_runtime_state.get("lifecycle_log_status")
            or "FALCON_PAPER_EPOCH_LIFECYCLE_STORAGE_INVALID"
        )
    elif epoch_runtime_state.get("lifecycle_outbox_pending_count") != 0:
        epoch_admission_ready = False
        epoch_runtime_integration_ready = False
        epoch_admission_status = "FALCON_PAPER_EPOCH_LIFECYCLE_OUTBOX_PENDING"
    elif result_error := _epoch_result_error(epoch_context, epoch_runtime_state["positions"]):
        epoch_admission_ready = False
        epoch_runtime_integration_ready = False
        epoch_admission_status = result_error
    elif max_open_positions is None or max_open_positions <= 0:
        epoch_admission_ready = False
        epoch_runtime_integration_ready = False
        epoch_admission_status = "PAPER_POSITION_LIMIT_CONFIG_INVALID"
    elif falcon_reconciliation.get("blocked") is True:
        epoch_admission_ready = False
        epoch_runtime_integration_ready = False
        epoch_admission_status = (
            falcon_reconciliation.get("status")
            or "FALCON_PAPER_RECONCILIATION_REQUIRED"
        )
    else:
        epoch_admission_ready = True
        epoch_admission_status = "FALCON_PAPER_EPOCH_STATE_ADMISSION_READY"
        epoch_runtime_integration_ready = bool(
            epoch_manager.get("ready") is True
            and epoch_runtime_state.get("pending_outcome_count") == 0
        )
    if not epoch_configured:
        epoch_runtime_integration_status = "NOT_CONFIGURED"
    elif epoch_context is None:
        epoch_runtime_integration_status = (
            falcon_reconciliation.get("status")
            or "FALCON_PAPER_EPOCH_CONTEXT_UNAVAILABLE"
        )
    elif epoch_runtime_state.get("ready") is not True:
        epoch_runtime_integration_status = (
            epoch_runtime_state.get("status")
            or "FALCON_PAPER_EPOCH_STATE_UNAVAILABLE"
        )
    elif epoch_runtime_state.get("lifecycle_log_ready") is not True:
        epoch_runtime_integration_status = (
            epoch_runtime_state.get("lifecycle_log_status")
            or "FALCON_PAPER_EPOCH_LIFECYCLE_STORAGE_INVALID"
        )
    elif epoch_runtime_state.get("lifecycle_outbox_pending_count") != 0:
        epoch_runtime_integration_status = "FALCON_PAPER_EPOCH_LIFECYCLE_OUTBOX_PENDING"
    elif not epoch_admission_ready:
        epoch_runtime_integration_status = epoch_admission_status
    elif falcon_reconciliation.get("blocked") is True:
        epoch_runtime_integration_status = (
            falcon_reconciliation.get("status")
            or "FALCON_PAPER_EPOCH_RUNTIME_INTEGRATION_INCOMPLETE"
        )
    elif epoch_manager.get("ready") is not True:
        epoch_runtime_integration_status = epoch_manager.get("status")
    elif epoch_runtime_state.get("pending_outcome_count") != 0:
        epoch_runtime_integration_status = "FALCON_PAPER_EPOCH_OUTCOME_PENDING"
    else:
        epoch_runtime_integration_status = "FALCON_PAPER_EPOCH_RUNTIME_INTEGRATED"
    if not PAPER_EXECUTION_ENABLED:
        admission_status = "PAPER_EXECUTOR_DISABLED"
    elif not state_files_valid or not mount_verified:
        admission_status = state_files_status
    elif max_open_positions is None:
        admission_status = "PAPER_POSITION_LIMIT_CONFIG_INVALID"
    elif falcon_reconciliation.get("blocked") is True:
        admission_status = falcon_reconciliation.get("status")
    else:
        admission_status = "PAPER_ADMISSION_READY"

    return {
        "ok": admission_ready,
        "module": "paper_executor_integrated",
        "loaded": True,
        "version": VERSION,
        "generated_at": _now_br(),
        "paper_execution_enabled": PAPER_EXECUTION_ENABLED,
        "real_execution_enabled": REAL_EXECUTION_ENABLED,
        "admission_ready": admission_ready,
        "admission_status": admission_status,
        "max_open_positions": max_open_positions,
        "position_limit_config_valid": max_open_positions is not None,
        "falcon_reconciliation_required": (
            falcon_reconciliation.get("blocked") is True
        ),
        "falcon_reconciliation_status": falcon_reconciliation.get("status"),
        "falcon_legacy_history_quarantined": legacy_quarantined,
        "falcon_paper_epoch_routing_ready": (
            bool(
                epoch_configured
                and epoch_context is not None
                and epoch_runtime_state.get("ready") is True
            )
            if epoch_configured
            else None
        ),
        "falcon_paper_epoch_routing_status": (
            (
                "FALCON_PAPER_EPOCH_STATE_PRESENT"
                if epoch_runtime_state.get("ready") is True and epoch_configured
                else epoch_runtime_state.get("status") or state_files_status
            )
            if epoch_configured
            else "NOT_CONFIGURED"
        ),
        "falcon_paper_epoch_admission_ready": epoch_admission_ready,
        "falcon_paper_epoch_admission_status": epoch_admission_status,
        "falcon_paper_epoch_max_open_positions": (
            min(max_open_positions, epoch_manager["manager_limit"])
            if max_open_positions is not None and "manager_limit" in epoch_manager
            else None
        ),
        "falcon_paper_epoch_manager_ready": (
            epoch_manager.get("ready") if epoch_configured else None
        ),
        "falcon_paper_epoch_manager_status": (
            epoch_manager.get("status") if epoch_configured else "NOT_CONFIGURED"
        ),
        "falcon_paper_epoch_registry_authoritative": False if epoch_configured else None,
        "falcon_paper_epoch_registry_status": (
            "ISOLATED_REGISTRY_READ_ONLY_NOT_PROJECTED"
            if epoch_configured
            else "NOT_CONFIGURED"
        ),
        "falcon_paper_epoch_runtime_integration_ready": (
            epoch_runtime_integration_ready
        ),
        "falcon_paper_epoch_runtime_integration_status": (
            epoch_runtime_integration_status
        ),
        # This is only the epoch's durable state/latch check. It is deliberately
        # distinct from end-to-end runtime integration and never grants entry
        # admission on its own.
        "falcon_paper_epoch_persistence_state_ready": (
            epoch_runtime_state.get("ready") is True
            if epoch_configured
            else None
        ),
        "falcon_paper_epoch_persistence_state_status": (
            epoch_runtime_state.get("status")
            if epoch_configured
            else "NOT_CONFIGURED"
        ),
        "falcon_paper_epoch_simulated_disaster_closes": (
            sum(p.get("close_reason") == PAPER_DISASTER_REASON for p in epoch_runtime_state["positions"])
            if epoch_configured and epoch_runtime_state.get("ready") is True
            and epoch_runtime_state.get("lifecycle_log_ready") is True
            and epoch_runtime_state.get("lifecycle_outbox_pending_count") == 0
            and isinstance(epoch_runtime_state.get("positions"), list)
            else None
        ),
        "falcon_paper_epoch_open_positions": (
            epoch_runtime_state.get("open_position_count")
            if epoch_configured and epoch_runtime_state.get("ready") is True
            else None
        ),
        "falcon_paper_epoch_pending_outcome": (
            epoch_runtime_state.get("pending_outcome_count")
            if epoch_configured and epoch_runtime_state.get("ready") is True
            else None
        ),
        "falcon_paper_epoch_lifecycle_log_ready": (
            epoch_runtime_state.get("lifecycle_log_ready")
            if epoch_configured and epoch_runtime_state.get("ready") is True
            else None
        ),
        "falcon_paper_epoch_lifecycle_log_status": (
            epoch_runtime_state.get("lifecycle_log_status")
            if epoch_configured and epoch_runtime_state.get("ready") is True
            else None
        ),
        "falcon_paper_epoch_entry_log_ready": (
            epoch_runtime_state.get("entry_log_ready")
            if epoch_configured
            else None
        ),
        "falcon_paper_epoch_entry_log_status": (
            epoch_runtime_state.get("entry_log_status")
            or (
                epoch_runtime_state.get("status")
                if epoch_configured and epoch_runtime_state.get("ready") is not True
                else None
            )
            if epoch_configured
            else "NOT_CONFIGURED"
        ),
        "falcon_paper_epoch_entry_log_event_count": (
            epoch_runtime_state.get("entry_log_event_count")
            if epoch_configured
            else None
        ),
        "falcon_paper_epoch_lifecycle_outbox_pending": (
            epoch_runtime_state.get("lifecycle_outbox_pending_count")
            if epoch_configured and epoch_runtime_state.get("ready") is True
            else None
        ),
        "falcon_paper_epoch_id": (
            getattr(epoch_context, "epoch_id", None) if epoch_context is not None else None
        ),
        "quarantined_legacy_falcon_positions": quarantined_legacy_falcon_count,
        "state_files_present": state_files_present,
        "state_files_valid": state_files_valid,
        "state_files_status": state_files_status,
        "data_mount_verified": mount_verified,
        "open_positions": open_count,
        "closed_positions": closed_count,
        "pending_outcome": pending_outcome_count,
        "total_positions": total_count,
        "seen_count": seen_count,
        "files": {
            "paper_positions": str(PAPER_POSITIONS_FILE),
            "paper_positions_present": positions_file_present,
            "paper_log": str(PAPER_LOG_FILE),
            "paper_seen": str(PAPER_SEEN_FILE),
            "paper_seen_present": seen_file_present,
            "falcon_epoch_paper_positions": (
                str(epoch_positions_path) if epoch_positions_path is not None else None
            ),
            "falcon_epoch_paper_positions_present": epoch_positions_file_present,
            "falcon_epoch_paper_seen": (
                str(epoch_seen_path) if epoch_seen_path is not None else None
            ),
            "falcon_epoch_paper_seen_present": epoch_seen_file_present,
            "falcon_epoch_paper_log": (
                str(epoch_log_path) if epoch_log_path is not None else None
            ),
        },
        "notes": [
            "Executor paper integrado ao Execution Engine V2.",
            "Não chama corretora.",
            "Abre posição paper somente se CENTRAL_PAPER_EXECUTION_ENABLED=true.",
        ],
    }


def paper_integrated_health() -> Dict[str, Any]:
    # The shared in-process lock prevents a reader from combining positions
    # and idempotency snapshots across an executor/lifecycle/outcome write.
    with _PAPER_EXECUTION_LOCK:
        return _paper_integrated_health_locked()


def _get_paper_integrated_open_positions_locked() -> Dict[str, Any]:
    health = paper_integrated_health()
    if health["state_files_status"] != "PAPER_STATE_FILES_PRESENT":
        return {
            "ok": False,
            "status": health["state_files_status"],
            "generated_at": health["generated_at"],
            "count": None,
            "positions": None,
        }

    try:
        legacy_positions = _read_state_json(PAPER_POSITIONS_FILE, [], required=True)
        epoch_id = health.get("falcon_paper_epoch_id")
        if epoch_id:
            epoch_positions_path = Path(
                health["files"]["falcon_epoch_paper_positions"]
            )
            epoch_seen_path = Path(health["files"]["falcon_epoch_paper_seen"])
            epoch_positions = _read_state_json(epoch_positions_path, [], required=True)
            epoch_seen = _read_state_json(epoch_seen_path, {}, required=True)
            if not _paper_state_shape_is_valid(
                legacy_positions, _read_state_json(PAPER_SEEN_FILE, {}, required=True)
            ) or not _paper_state_shape_is_valid(
                epoch_positions, epoch_seen, epoch_id=epoch_id
            ) or not _epoch_seen_matches_positions(epoch_positions, epoch_seen):
                raise ValueError("PAPER_STATE_FILES_INVALID")
            positions = [
                p for p in legacy_positions if not _is_legacy_falcon_position(p)
            ] + epoch_positions
        else:
            positions = legacy_positions
            if not _paper_state_shape_is_valid(
                positions, _read_state_json(PAPER_SEEN_FILE, {}, required=True)
            ):
                raise ValueError("PAPER_STATE_FILES_INVALID")
    except Exception:
        return {
            "ok": False,
            "status": "PAPER_STATE_FILES_INVALID",
            "generated_at": _now_br(),
            "count": None,
            "positions": None,
        }
    open_positions = [p for p in positions if p.get("status") == "OPEN"]

    return {
        "ok": True,
        "generated_at": _now_br(),
        "count": len(open_positions),
        "positions": open_positions,
    }


def get_paper_integrated_open_positions() -> Dict[str, Any]:
    with _PAPER_EXECUTION_LOCK:
        return _get_paper_integrated_open_positions_locked()


def _read_paper_integrated_log_locked(limit: int = 20) -> Dict[str, Any]:
    epoch_configured = _falcon_paper_epoch_selection_present()
    log_path = PAPER_LOG_FILE
    epoch_id = None
    if epoch_configured:
        try:
            _positions_path, _seen_path, log_path, epoch_context = (
                _paper_state_paths_for_bot("FALCON")
            )
            epoch_id = epoch_context.epoch_id
        except Exception:
            return {
                "ok": False,
                "status": "FALCON_PAPER_EPOCH_CONTEXT_UNAVAILABLE",
                "generated_at": _now_br(),
                "count": None,
                "items": None,
            }
    if not _paper_file_access_verified(log_path):
        return {
            "ok": False,
            "status": "PAPER_DATA_MOUNT_NOT_VERIFIED",
            "generated_at": _now_br(),
            "count": None,
            "items": None,
        }
    if not paper_file_exists(log_path):
        return {
            "ok": not epoch_configured,
            "status": (
                "FALCON_PAPER_EPOCH_LOG_MISSING"
                if epoch_configured
                else "PAPER_LOG_MISSING"
            ),
            "generated_at": _now_br(),
            "count": 0 if not epoch_configured else None,
            "items": [] if not epoch_configured else None,
            "falcon_paper_epoch_id": epoch_id,
        }

    try:
        lines = read_paper_text(
            log_path,
            encoding="utf-8",
            **({"max_bytes": 16 * 1024 * 1024} if epoch_configured else {}),
        ).splitlines()
    except Exception:
        return {
            "ok": False,
            "status": (
                "FALCON_PAPER_EPOCH_LOG_INVALID"
                if epoch_configured
                else "PAPER_LOG_READ_FAILED"
            ),
            "generated_at": _now_br(),
            "count": None,
            "items": None,
        }
    items = []
    for line in lines:
        try:
            item = json.loads(line)
        except Exception:
            if epoch_configured:
                return {
                    "ok": False,
                    "status": "FALCON_PAPER_EPOCH_LOG_INVALID",
                    "generated_at": _now_br(),
                    "count": None,
                    "items": None,
                    "falcon_paper_epoch_id": epoch_id,
                }
            continue
        if epoch_configured and (
            not isinstance(item, dict)
            or str(item.get("bot") or "").strip().upper() != "FALCON"
            or not falcon_paper_epoch_modes_are_paper(item)
            or item.get("paper_epoch_id") != epoch_id
        ):
            return {
                "ok": False,
                "status": "FALCON_PAPER_EPOCH_LOG_INVALID",
                "generated_at": _now_br(),
                "count": None,
                "items": None,
                "falcon_paper_epoch_id": epoch_id,
            }
        items.append(item)
    items = items[-max(1, int(limit)):]

    return {
        "ok": True,
        "generated_at": _now_br(),
        "count": len(items),
        "items": items,
        "falcon_paper_epoch_id": epoch_id,
        "legacy_shared_log_excluded": bool(epoch_configured),
        "source_file": str(log_path),
    }


def read_paper_integrated_log(limit: int = 20) -> Dict[str, Any]:
    with _PAPER_EXECUTION_LOCK:
        return _read_paper_integrated_log_locked(limit)
