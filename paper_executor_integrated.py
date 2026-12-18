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
from typing import Any, Dict, NamedTuple, Optional

from paper_state_storage import (
    PAPER_STATE_LOCK,
    append_paper_text,
    ensure_paper_data_dir,
    paper_data_mount_verified,
    paper_file_exists,
    paper_file_stat,
    read_paper_text,
    resolve_paper_data_dir,
    write_json_atomically,
    write_paper_bytes_atomically,
)
from falcon_paper_epoch_sizing import (
    EpochHistoryFull,
    epoch_entry_projections_match,
    epoch_projection_digest,
    epoch_entry_candle_is_current,
    epoch_entry_timeframe_valid,
    epoch_plan_birth_error,
    epoch_plan_error,
)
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
    epoch_json_loads,
    epoch_latch_matches as _epoch_latch_matches,
    falcon_paper_epoch_modes_are_paper,
    falcon_paper_epoch_stop_is_consistent,
    load_configured_active_falcon_paper_epoch_context,
)


VERSION = "2026-07-04-PAPER-EXECUTOR-INTEGRATED-V2"
_EPOCH_LOG_READ_BYTES = 16 * 1024 * 1024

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
    try:
        return _append_jsonl(log_path, log_entry)
    except (OSError, ValueError):
        if "paper_epoch_id" not in log_entry:
            raise
        payload["audit_persisted"] = False
        return False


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


def _epoch_memory_block(*, persistence_only=False):
    bots = getattr(sys.modules.get("main"), "LOADED_BOTS", None)
    falcon = bots.get("FALCON") if isinstance(bots, dict) else None
    health = getattr(falcon, "HEALTH", None)
    if isinstance(health, dict):
        if health.get("falcon_paper_persistence_reconciliation_required") is True:
            return "FALCON_PAPER_RECONCILIATION_REQUIRED_IN_MEMORY"
        if persistence_only:
            # Pending Redis work may itself be the reason to recover.
            return None
        status = health.get("falcon_paper_epoch_projection_status")
        if status in (
            "FALCON_PAPER_EPOCH_REDIS_PROJECTION_PENDING",
            "FALCON_PAPER_EPOCH_REDIS_PROJECTION_CONFLICT",
            "FALCON_PAPER_EPOCH_REDIS_PROJECTION_UNAVAILABLE",
        ):
            return status
    return None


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
        blocked = _epoch_memory_block()
        if blocked:
            return {"blocked": True, "status": blocked}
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
        return {"ready": False, "status": "FALCON_PAPER_EPOCH_MANAGER_LIMIT_INVALID", "capacity_blocked": True}
    if limit == 0:
        # Pausing entries must not mask a failed protective cycle. Retain the
        # entry denial separately so neither producer may use this manager.
        paused = {
            "ready": False, "status": "FALCON_MAX_OPEN_POSITIONS_REACHED",
            "manager_limit": 0, "capacity_blocked": True,
        }
        if falcon_health.get("falcon_paper_epoch_manager_ready") is not True:
            paused["manager_status"] = (falcon_health.get("falcon_paper_epoch_manager_status")
                                        or "FALCON_PAPER_EPOCH_MANAGER_NOT_READY")
        return paused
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
    # Central can import a worker whose own scanner switch is off. A fresh
    # management cycle alone must never authorize a direct engine entry.
    if getattr(falcon_module, "ENABLE_FALCON", None) is not True:
        return {"ready": False, "status": "FALCON_PAPER_EPOCH_SCANNER_DISABLED"}
    try:
        watchlist = falcon_module._falcon_epoch_watchlist()
    except Exception:
        watchlist = ()
    if type(watchlist) is not tuple or not watchlist or not all(
        type(symbol) is str and len(symbol) >= 6 and symbol.endswith("USDT")
        and symbol.isascii() and symbol.isalnum() and symbol == symbol.upper()
        for symbol in watchlist
    ):
        return {"ready": False, "status": "FALCON_PAPER_EPOCH_WATCHLIST_INVALID"}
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
    timeframe = getattr(falcon_module, "TIMEFRAME", None)
    if not epoch_entry_timeframe_valid(timeframe):
        return {"ready": False, "status": "FALCON_PAPER_EPOCH_MANAGER_TIMEFRAME_INVALID"}
    return {
        "ready": True,
        "manager_limit": limit,
        "timeframe": timeframe,
        "watchlist": watchlist,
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
        decode = epoch_json_loads if path.parent.parent.name == "paper_epochs" else json.loads
        return decode(read_paper_text(path, encoding="utf-8"))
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


def _epoch_seen_matches_positions(positions, seen, *, allow_missing_tail=False):
    """Receipt-backed rows require their exact marker, even after a later fill.

    Only an interrupted final opening can lack its marker. Its missing log
    must still be proved against the PENDING receipt before any repair.
    """
    by_key = {row["idempotency_key"]: row for row in positions}
    for key, row in by_key.items():
        if "epoch_projection_sha256" not in row:
            continue
        if allow_missing_tail and row is positions[-1] and key not in seen:
            continue
        try:
            if not _paper_json_values_match_exactly(seen.get(key), _opening_marker(row)):
                return False
        except KeyError:
            return False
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


def _epoch_trailing_progression(previous, current):
    """Both rows already have individually validated stops and the same opening."""
    if previous.get("trailing_active") is not True:
        return True
    if current.get("trailing_active") is not True:
        return False
    old_stop, new_stop = previous["sl_current"], current["sl_current"]
    # Only the first trailing adjustment is logged. The manager may tighten
    # again without an event, but only on a strictly newer ticker AND cycle.
    old_tick, tick = previous.get("last_ticker_ms"), current.get("last_ticker_ms")
    old_cycle, cycle = previous.get("management_cycles"), current.get("management_cycles")
    if any(type(n) is not int or n <= 0 for n in (old_tick, tick, old_cycle, cycle)):
        return False
    if old_tick == tick and old_cycle == cycle:
        return new_stop == old_stop
    if old_tick >= tick or old_cycle >= cycle:
        return False
    return new_stop >= old_stop if previous["side"] == "LONG" else new_stop <= old_stop


def _epoch_lifecycle_snapshots_match(event, position):
    """Bind snapshots to the opening and validate the direction of moving stops."""
    before, after = event.get("before"), event.get("after")
    opening = {key: position[key] for key in _OPENING_FIELDS}
    for snapshot in (before, after):
        if (
            not falcon_paper_epoch_modes_are_paper(snapshot)
            or not falcon_paper_epoch_stop_is_consistent(snapshot)
            or "_lifecycle_pending_events" in snapshot
            or not _paper_json_values_match_exactly(
                {key: snapshot[key] for key in _OPENING_FIELDS}, opening
            )
        ):
            return False
    closed = event["paper_event"] == "PAPER_TRADE_CLOSED"
    if before.get("status") != "OPEN" or (closed and after.get("status") != "CLOSED"):
        return False
    if event["paper_event"] == "PAPER_TRAILING_STOP_SET" and (
        before.get("trailing_active") is True or after.get("trailing_active") is not True
    ):
        return False
    if (
        not _epoch_trailing_progression(before, after)
        or not _epoch_trailing_progression(after, position)
    ):
        return False

    # These are the public fields written by _build_lifecycle_event. Older
    # transitions need not have the final stop, flags or price of the trade.
    expected = {
        "position_id": position["trade_id"], "trade_id": position["trade_id"],
        "bot": "FALCON", "mode": "PAPER", "paper_epoch_id": position["paper_epoch_id"],
        "source": "paper_lifecycle", "closed": closed,
        "quantity": position["requested_qty"], "qty": position["requested_qty"],
        "entry_time": position["opened_at"], "entry_epoch": position["opened_epoch"],
        "price": after["last_price"], "tp50_price": after.get("tp50_price"),
    }
    for key in ("setup", "symbol", "side", "status", "entry", "sl_initial", "sl_current",
                "tp50", "tp50_hit", "breakeven", "last_price", "pnl_pct", "r_result", "opened_at"):
        expected[key] = after[key]
    for field, aliases in (
        ("entry", ("entry_price", "entrada")),
        ("sl_initial", ("stop", "sl", "initial_sl")),
        ("sl_current", ("stop_current",)),
        ("pnl_pct", ("result_pct",)),
        ("r_result", ("result_r", "r")),
    ):
        for alias in aliases:
            expected[alias] = after[field]
    if closed:
        pnl = after["pnl_pct"]
        expected.update(exit=after["exit_price"], close_price=after["exit_price"],
                        exit_time=after["closed_at"], reason=after["close_reason"],
                        result="WIN" if pnl > 0 else "LOSS" if pnl < 0 else "BREAKEVEN")
    else:
        expected.update(exit=None, exit_price=None, close_price=None)
    return _paper_json_values_match_exactly({key: event[key] for key in expected}, expected)


def validated_epoch_lifecycle_batch(epoch_id, positions, lifecycle_text):
    """Prove the entire batch before admitting a signal, reporting or replaying."""
    events, pending, persisted = _epoch_lifecycle_records(epoch_id, positions, lifecycle_text)
    _validate_epoch_trade_events(positions, events.values())
    return events, pending, persisted


def _epoch_lifecycle_records(epoch_id, positions, lifecycle_text):
    if lifecycle_text and not lifecycle_text.endswith("\n"):
        raise ValueError("FALCON_PAPER_EPOCH_LIFECYCLE_LOG_UNTERMINATED")
    lifecycle_events = {}
    for line in lifecycle_text.split("\n")[:-1]:
        event = epoch_json_loads(line)
        if (
            not isinstance(event, dict)
            or not isinstance(event.get("event_id"), str)
            or not event["event_id"].strip()
            or str(event.get("bot") or "").strip().upper() != "FALCON"
            or not falcon_paper_epoch_modes_are_paper(event)
            or event.get("paper_epoch_id") != epoch_id
            or not str(event.get("trade_id") or "").strip()
            or event["event_id"] in lifecycle_events
        ):
            raise ValueError("FALCON_PAPER_EPOCH_LIFECYCLE_LOG_OWNERSHIP_INVALID")
        lifecycle_events[event["event_id"]] = event

    pending = []
    pending_event_ids = set()
    persisted_ids = set(lifecycle_events)
    for position in positions:
        batch = position.get("_lifecycle_pending_events", [])
        if not isinstance(batch, list):
            raise ValueError("FALCON_PAPER_EPOCH_LIFECYCLE_OUTBOX_INVALID")
        for event in batch:
            event_id = event.get("event_id") if isinstance(event, dict) else None
            if (
                not isinstance(event, dict)
                or not isinstance(event_id, str)
                or not event_id.strip()
                or str(event.get("bot") or "").strip().upper() != "FALCON"
                or not falcon_paper_epoch_modes_are_paper(event)
                or event.get("paper_epoch_id") != epoch_id
                or not str(event.get("trade_id") or "").strip()
                or event.get("trade_id") != position.get("trade_id")
                or event_id in pending_event_ids
            ):
                raise ValueError(
                    "FALCON_PAPER_EPOCH_LIFECYCLE_OUTBOX_OWNERSHIP_INVALID"
                )
            pending_event_ids.add(event_id)
            pending.append(event)
            saved = lifecycle_events.get(event_id)
            if saved is not None and not _paper_json_values_match_exactly(saved, event):
                raise ValueError("FALCON_PAPER_EPOCH_LIFECYCLE_EVENT_ID_CONFLICT")
            lifecycle_events[event_id] = event
    return lifecycle_events, pending, persisted_ids


def _validate_epoch_trade_events(positions, events):
    positions_by_trade_id = {
        str(position.get("trade_id") or ""): position
        for position in positions
    }
    if len(positions_by_trade_id) != len(positions):
        raise ValueError("FALCON_PAPER_EPOCH_POSITION_TRADE_ID_DUPLICATE")
    lifecycle_by_trade_id = {}
    event_types = {
        "PAPER_TP50_HIT": "TP50_HIT",
        "PAPER_BREAKEVEN_SET": "BREAKEVEN",
        "PAPER_TRADE_CLOSED": "TRADE_CLOSED",
        "PAPER_PRICE_UPDATED": "PAPER_PRICE_UPDATED",
        "PAPER_TRAILING_STOP_SET": "PAPER_TRAILING_STOP_SET",
    }
    for event in events:
        trade_id = str(event.get("trade_id") or "")
        owner_position = positions_by_trade_id.get(trade_id)
        paper_event = event.get("paper_event")
        if (
            owner_position is None
            or not falcon_paper_epoch_stop_is_consistent(owner_position)
            or paper_event not in event_types
            or event.get("event") != event_types[paper_event]
            or event.get("event_type") != event_types[paper_event]
            or event.get("raw_event") != paper_event
            or not _epoch_lifecycle_snapshots_match(event, owner_position)
        ):
            raise ValueError("FALCON_PAPER_EPOCH_LIFECYCLE_EVENT_INVALID")
        lifecycle_by_trade_id.setdefault(trade_id, []).append(event)

    for trade_id, position in positions_by_trade_id.items():
        trade_events = lifecycle_by_trade_id.get(trade_id, [])
        # The log preserves append order; merging by ID appends only missing
        # events. Validate the resulting order per owner, never by wall clock
        # or across trades. Older price samples are not transitions.
        expected = [name for name, required in (
            ("PAPER_TP50_HIT", position.get("tp50_hit") is True),
            ("PAPER_BREAKEVEN_SET", position.get("breakeven") is True),
            ("PAPER_TRAILING_STOP_SET", position.get("trailing_active") is True),
            ("PAPER_TRADE_CLOSED", position.get("status") == "CLOSED"),
        ) if required]
        transitions = [
            e["paper_event"] for e in trade_events if e["paper_event"] != "PAPER_PRICE_UPDATED"
        ]
        if transitions != expected:
            raise ValueError("FALCON_PAPER_EPOCH_LIFECYCLE_TRANSITION_SEQUENCE_INVALID")

        # The writer clears a whole queue, not individual events. A crash can
        # leave any prefix of it on disk, but never a stale or reordered queue.
        batch = position.get("_lifecycle_pending_events", [])
        if batch and [e["event_id"] for e in trade_events[-len(batch):]] != [
            e["event_id"] for e in batch
        ]:
            raise ValueError("FALCON_PAPER_EPOCH_LIFECYCLE_OUTBOX_SEQUENCE_INVALID")
        close_events = [
            event
            for event in trade_events
            if event.get("paper_event") == "PAPER_TRADE_CLOSED"
        ]
        if close_events:
            close_event = close_events[0]
            after = close_event["after"]
            if position.get("trailing_active") is True:
                # The sequence check guarantees one trailing transition.
                # On a gap, activation and close share both snapshots. On
                # a later close, also check the last known *open* stop.
                trail = next(e for e in trade_events if e["paper_event"] == "PAPER_TRAILING_STOP_SET")
                if trail["after"].get("status") == "CLOSED":
                    if not all(
                        _paper_json_values_match_exactly(trail[key], close_event[key])
                        for key in ("before", "after")
                    ):
                        raise ValueError("FALCON_PAPER_EPOCH_LIFECYCLE_CLOSE_SNAPSHOT_MISMATCH")
                elif not _epoch_trailing_progression(trail["after"], close_event["before"]):
                    raise ValueError("FALCON_PAPER_EPOCH_LIFECYCLE_TRAILING_MISMATCH")
            for field in (
                "closed_at",
                "closed_epoch",
                "exit_price",
                "sl_current",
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


def _epoch_conflicting_trail_stops(epoch_id, positions, lifecycle_text):
    """Check ownership globally; prove protection independently per open trade."""
    try:
        events, _, _ = _epoch_lifecycle_records(epoch_id, positions, lifecycle_text)
        by_trade = {row["trade_id"]: [] for row in positions}
        if len(by_trade) != len(positions):
            return {}
        for event in events.values():
            by_trade[event["trade_id"]].append(event)
    except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
        return {}
    conflicts = {}
    for row in positions:
        if not isinstance(row, dict) or row.get("status") != "OPEN" or row.get("trailing_active") is not True:
            continue
        trade_id = row["trade_id"]
        history = by_trade[trade_id]
        try:
            saved, = (e["after"] for e in history if e["paper_event"] == "PAPER_TRAILING_STOP_SET")
            if _epoch_trailing_progression(saved, row):
                _validate_epoch_trade_events([row], history)
                conflicts[trade_id] = None  # This trade's own evidence is intact.
                continue
            # Only the stop may differ. Check both snapshots, opening, event
            # order, outbox and ticker without ever writing a substituted row.
            checked = dict(row, sl_current=saved["sl_current"])
            _validate_epoch_trade_events([checked], history)
            conflicts[trade_id] = saved["sl_current"]
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError, RecursionError):
            continue
    return conflicts


def _falcon_paper_epoch_lifecycle_storage_state(context, positions, *, for_http=False):
    """Validate isolated lifecycle events and any durable, unflushed outbox."""
    lifecycle_text = None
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
            lifecycle_path, encoding="utf-8", max_bytes=_EPOCH_LOG_READ_BYTES
        )
        lifecycle_events, pending, _ = validated_epoch_lifecycle_batch(
            context.epoch_id, positions, lifecycle_text
        )
        pending_count = len(pending)
        return {
            "ready": True,
            "status": (
                "FALCON_PAPER_EPOCH_LIFECYCLE_OUTBOX_PENDING"
                if pending_count
                else "FALCON_PAPER_EPOCH_LIFECYCLE_STORAGE_READY"
            ),
            "pending_count": pending_count,
            # Retain this exact validated read only for HTTP projections.
            # A queued event is not yet a published log entry.
            **({"http_events": list(lifecycle_events.values())} if for_http and not pending_count else {}),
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
            "conflicting_trail_stops": (
                _epoch_conflicting_trail_stops(context.epoch_id, positions, lifecycle_text)
                if lifecycle_text is not None and not for_http else {}
            ),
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


_OPENING_FIELDS = (
    "trade_id", "idempotency_key", "bot", "mode", "paper_epoch_id", "symbol", "side",
    "setup", "ny_date", "risk_pct", "entry", "sl_initial", "tp50", "requested_qty",
    "capital_allocated", "raw_plan", "source", "opened_at", "opened_epoch",
    "simulated_disaster_stop", "simulated_fill", "epoch_projection_sha256",
    "exchange_executor_called", "real_exchange_order_id",
)


def _epoch_opening_record_matches(event, position):
    """Compare V2 evidence with the fill, not with later lifecycle transitions."""
    original = {key: position[key] for key in _OPENING_FIELDS}
    original.update(
        status="OPEN", sl_current=position["sl_initial"], tp50_hit=False, breakeven=False,
        trailing_active=False, exit_price=None, closed_at=None, close_reason=None,
        pnl_pct=None, r_result=None, lifecycle_registered=False, outcome_evaluated=False,
        notes=position.get("notes"),
    )
    warnings = validate_paper_plan(original["raw_plan"])["warnings"]
    return _paper_json_values_match_exactly(event, _opening_record(original, warnings))


_DENIAL_BASE = frozenset({
    "ok", "status", "reason", "version", "generated_at", "errors", "warnings",
    "exchange_executor_called", "paper_executor_called",
})
_DENIAL_KEYS = {
    "PAPER_BLOCKED": _DENIAL_BASE,
    "PAPER_INVALID_PLAN": _DENIAL_BASE,
    "PAPER_DUPLICATE_BLOCKED": _DENIAL_BASE | {"idempotency_key", "previous_seen_at", "trade_id"},
    "PAPER_MAX_OPEN_POSITIONS_REACHED": _DENIAL_BASE | {
        "idempotency_key", "open_positions", "max_open_positions",
    },
}


def _epoch_denial_matches(event, positions_by_key=None):
    """Only executor refusals can coexist with durable opening records."""
    kind = event.get("event")
    data = event.get("payload")
    if (not isinstance(kind, str) or kind not in _DENIAL_KEYS
            or set(event) != {"event", "bot", "mode", "paper_epoch_id", "payload"}
            or event["bot"] != "FALCON" or event["mode"] != "PAPER"
            or not isinstance(data, dict) or data.keys() != _DENIAL_KEYS[kind]
            or data["status"] != kind or data["ok"] is not False
            or data["exchange_executor_called"] is not False or data["paper_executor_called"] is not True
            or not data["errors"]):
        return False
    for key in ("errors", "warnings"):
        if not isinstance(data[key], list) or not all(isinstance(s, str) for s in data[key]):
            return False
    for key in ("version", "generated_at", "reason", "idempotency_key", "trade_id", "previous_seen_at"):
        if key in data and not (isinstance(data[key], str) and data[key].strip()):
            return False
    if kind == "PAPER_DUPLICATE_BLOCKED" and positions_by_key is not None:
        row = positions_by_key.get(data["idempotency_key"])
        if not row or row["trade_id"] != data["trade_id"]:
            return False
        if "epoch_projection_sha256" in row and row["opened_at"] != data["previous_seen_at"]:
            return False
    if kind == "PAPER_MAX_OPEN_POSITIONS_REACHED":
        return (type(data["open_positions"]) is int and type(data["max_open_positions"]) is int
                and data["open_positions"] >= data["max_open_positions"] >= 0)
    return True


def _epoch_log_record_readable(item):
    # A diagnostic line is displayable, never admission evidence.
    if item.get("event") == "DENIED":
        return (set(item) <= {"event", "bot", "mode", "paper_epoch_id", "detail"}
                and isinstance(item.get("detail", ""), str))
    return item.get("event") == "PAPER_TRADE_OPENED" or _epoch_denial_matches(item)


def _falcon_paper_epoch_entry_log_state(context, positions, *, for_http=False):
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
            log_path, encoding="utf-8", max_bytes=_EPOCH_LOG_READ_BYTES
        )
        # A valid last object without LF would merge with the next append.
        if log_text and not log_text.endswith("\n"):
            raise ValueError("FALCON_PAPER_EPOCH_ENTRY_LOG_UNTERMINATED")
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
        opening_conflict = False
        refusal_conflict = False
        prefix = hashlib.sha256()
        log_before = None
        for line in log_text.split("\n")[:-1]:
            event = epoch_json_loads(line)
            if (
                not isinstance(event, dict)
                or str(event.get("bot") or "").strip().upper() != "FALCON"
                or not falcon_paper_epoch_modes_are_paper(event)
                or event.get("paper_epoch_id") != context.epoch_id
            ):
                raise ValueError("FALCON_PAPER_EPOCH_ENTRY_LOG_OWNERSHIP_INVALID")
            event_count += 1
            if log_before is None and positions:
                if (event.get("event") == "PAPER_TRADE_OPENED"
                        and event.get("trade_id") == positions[-1]["trade_id"]):
                    log_before = prefix.hexdigest()
                else:
                    prefix.update(line.encode("utf-8"))
                    prefix.update(b"\n")
            if event.get("event") != "PAPER_TRADE_OPENED":
                if not _epoch_denial_matches(event, positions_by_idempotency_key):
                    # Still validate every fill before allowing any protection.
                    refusal_conflict = True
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
                    for field in _OPENING_FIELDS
                )
                or not _paper_json_values_match_exactly(
                    result.get("trade_id"), trade_id
                )
                or not _paper_json_values_match_exactly(
                    result.get("idempotency_key"), idem
                )
            ):
                raise ValueError("FALCON_PAPER_EPOCH_ENTRY_LOG_EVENT_INVALID")
            if ("epoch_projection_sha256" in position
                    and not _epoch_opening_record_matches(event, position)):
                # Stable identity, fill and protection already matched. Check every
                # remaining entry before allowing even protective management.
                opening_conflict = True
            if positions[len(opened_by_trade_id)]["trade_id"] != trade_id:
                opening_conflict = True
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

        if opening_conflict or refusal_conflict:
            status = ("FALCON_PAPER_EPOCH_OPENING_RECORD_CONFLICT" if opening_conflict
                      else "FALCON_PAPER_EPOCH_REFUSAL_RECORD_CONFLICT")
            return {"ready": False, "status": status,
                    "event_count": event_count}
        return {
            "ready": True,
            "status": "FALCON_PAPER_EPOCH_ENTRY_LOG_READY",
            "log_before": log_before,
            "event_count": event_count,
        }
    except Exception as exc:
        return {
            "ready": False,
            "status": f"FALCON_PAPER_EPOCH_ENTRY_LOG_INVALID:{type(exc).__name__}",
            "event_count": None,
        }


_ENTRY_RECEIPT_VERSION = "FALCON_PAPER_OPENING_V2"


class EpochProjectionConflict(ValueError):
    """A persisted negative acknowledgement is not a retryable interruption."""


def _entry_bytes(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False,
                      separators=(",", ":")).encode("utf-8")


class EpochAdmissionEvidence(NamedTuple):
    trade_ids: tuple
    event_count: int
    event_sha256: str
    receipt_sha256: Optional[str]

    @classmethod
    def capture(cls, positions, events, proposed, receipt_sha256):
        """Commit the exact ordered history through this proposed SIGNAL."""
        prefix = [*events, proposed]
        return cls(tuple(p["trade_id"] for p in positions), len(prefix),
                   hashlib.sha256(_entry_bytes(prefix)).hexdigest(), receipt_sha256)


def _valid_sha256(digest):
    return (isinstance(digest, str) and len(digest) == 64
            and all(c in "0123456789abcdef" for c in digest))


def _valid_event_prefix(count, digest):
    return type(count) is int and count > 0 and _valid_sha256(digest)


def epoch_event_prefix_matches(context, positions, events):
    """Allow later denials but never a missing or rewritten prefix ending at the fill."""
    with _PAPER_EXECUTION_LOCK:
        doc = _bound_receipt(context, positions)
    if not doc:
        return not positions
    count = doc["event_count"]
    return (count <= len(events)
            and _paper_json_values_match_exactly(events[count - 1], doc["event"])
            and hashlib.sha256(_entry_bytes(events[:count])).hexdigest() == doc["event_sha256"])


def _entry_binding(context):
    return dict(version=_ENTRY_RECEIPT_VERSION, epoch=context.epoch_id,
                source_commit=context.source_commit, cutoff=context.signal_candle_cutoff_ms,
                legacy_latch_sha256=context.legacy_latch_sha256)


def _receipt_path(context):
    path = context.epoch_dir / "paper_opening_receipt.json"
    if not _paper_file_access_verified(path):
        raise ValueError("PAPER_DATA_MOUNT_NOT_VERIFIED")
    return path


def _save_receipt(context, body, *, before_publish=None):
    raw = _entry_bytes(dict(body, sha256=hashlib.sha256(_entry_bytes(body)).hexdigest()))
    if len(raw) > 65536 or load_configured_active_falcon_paper_epoch_context(data_root=DATA_DIR) != context:
        raise ValueError("FALCON_PAPER_EPOCH_RECEIPT_INVALID")
    path = _receipt_path(context)
    write_paper_bytes_atomically(path, raw, after_temp_fsync=before_publish)
    if before_publish is not None:
        # A valid checksum alone cannot prove this is still our pending opening.
        if read_paper_text(path, encoding="utf-8", max_bytes=65536).encode("utf-8") != raw:
            raise EpochProjectionConflict("FALCON_PAPER_EPOCH_RECEIPT_CHANGED")


def _read_receipt(context):
    path = _receipt_path(context)
    if not paper_file_exists(path):
        return None
    doc = epoch_json_loads(read_paper_text(path, encoding="utf-8", max_bytes=65536))
    bound = _entry_binding(context)
    fields = {*bound, "sha256", "status", "trade_id", "event_count", "event_sha256",
              "projection", "marker", "opening", "signal", "event", "before", "log_before"}
    if (not isinstance(doc, dict) or set(doc) != fields
            or not all(_valid_sha256(doc[k]) for k in ("before", "log_before", "projection"))
            or not all(isinstance(doc[k], dict) for k in ("marker", "opening", "signal", "event"))):
        raise ValueError("FALCON_PAPER_EPOCH_RECEIPT_INVALID")
    digest = doc.pop("sha256")
    if (digest != hashlib.sha256(_entry_bytes(doc)).hexdigest()
            or not _valid_event_prefix(doc.get("event_count"), doc.get("event_sha256"))
            or not _paper_json_values_match_exactly(bound, {key: doc[key] for key in bound})
            or doc["status"] not in ("PENDING", "ATTEMPTED", "ACKNOWLEDGED", "VERIFIED", "CONFLICT")):
        raise ValueError("FALCON_PAPER_EPOCH_RECEIPT_INVALID")
    return doc


def _bound_receipt(context, positions, *, local_ledger=False):
    """A Redis conflict alone cannot invalidate a proved local fill or its stop."""
    doc = _read_receipt(context)
    if not doc:
        # An empty epoch has no receipt. Losing the receipt and its
        # references together must never certify a non-empty ledger.
        if positions:
            raise ValueError("FALCON_PAPER_EPOCH_RECEIPT_MISSING")
        return None
    if not positions:
        raise ValueError("FALCON_PAPER_EPOCH_RECEIPT_WITHOUT_POSITION")
    last = positions[-1]
    if (doc["trade_id"] != last["trade_id"]
            or (not local_ledger and doc["status"] == "CONFLICT")
            or doc["projection"] != last.get("epoch_projection_sha256")):
        raise EpochProjectionConflict("FALCON_PAPER_EPOCH_RECEIPT_CONFLICT")
    if (not _paper_json_values_match_exactly(doc["marker"], _opening_marker(last))
            or not _epoch_opening_record_matches(doc["opening"], last)
            or not epoch_entry_projections_match(context, [last], [doc["signal"]], [doc["event"]])):
        raise ValueError("FALCON_PAPER_EPOCH_RECEIPT_MISMATCH")
    return doc


def _receipt_marker_matches(context, last, doc):
    seen = _read_state_json(context.state_path("paper_seen"), {}, required=True)
    return _paper_json_values_match_exactly(seen.get(last["idempotency_key"]), doc["marker"])


def _opening_status(context, positions):
    try:
        receipt = _bound_receipt(context, positions)
        if receipt and not _receipt_marker_matches(context, positions[-1], receipt):
            return "FALCON_PAPER_EPOCH_SEEN_IDENTITY_CONFLICT"
        if receipt and receipt["status"] in ("PENDING", "ATTEMPTED", "ACKNOWLEDGED"):
            return "FALCON_PAPER_EPOCH_REDIS_PROJECTION_PENDING"
    except EpochProjectionConflict:
        return "FALCON_PAPER_EPOCH_REDIS_PROJECTION_CONFLICT"
    except Exception:
        return "FALCON_PAPER_EPOCH_OPENING_UNCONFIRMED"
    return None


def _epoch_opening_denial(context, payload, open_count):
    """Recheck both independently revocable limits and the current manager."""
    if RUNTIME_DRAIN.is_draining():
        return "ENTRY_BLOCKED_RUNTIME_DRAIN"
    manager = _falcon_paper_epoch_manager_gate(context)
    if not manager["ready"]:
        return manager["status"]
    central_limit = _paper_max_open_positions()
    if central_limit is None:
        return "PAPER_POSITION_LIMIT_CONFIG_INVALID"
    if open_count >= min(central_limit, manager["manager_limit"]):
        return "PAPER_MAX_OPEN_POSITIONS_REACHED"
    if _clean_symbol(payload.get("symbol")) not in manager["watchlist"]:
        return "FALCON_PAPER_EPOCH_SYMBOL_NOT_WATCHED"
    if not epoch_entry_candle_is_current(payload, manager["timeframe"]):
        return "FALCON_PAPER_ENTRY_CANDLE_NOT_CURRENT"
    return None


def _check_epoch_opening_prefix(context, positions, seen, log_before, receipt, *,
                                staged_prefix=None, admission=None):
    """Validate the exact predecessor after fsync, before replacing any opening file."""
    current = _read_state_json(context.state_path("paper_positions"), [], required=True)
    markers = _read_state_json(context.state_path("paper_seen"), {}, required=True)
    log = read_paper_text(context.state_path("paper_log"), encoding="utf-8", max_bytes=_EPOCH_LOG_READ_BYTES)
    if (not _paper_json_values_match_exactly(current, positions)
            or not _paper_json_values_match_exactly(markers, seen)
            or (staged_prefix is not None and staged_prefix != log.encode())
            or hashlib.sha256(log.encode()).hexdigest() != log_before):
        raise ValueError("FALCON_PAPER_EPOCH_LEDGER_CHANGED")
    lifecycle = _falcon_paper_epoch_lifecycle_storage_state(context, positions)
    if (not lifecycle["ready"] or lifecycle["pending_count"] != 0
            or _epoch_result_error(context, positions)
            or not _paper_persistence_guard()["allowed"]
            or load_configured_active_falcon_paper_epoch_context(data_root=DATA_DIR) != context
            or not _paper_json_values_match_exactly(_read_receipt(context), receipt)):
        raise ValueError("FALCON_PAPER_EPOCH_RECOVERY_CONFLICT")
    latch = epoch_json_loads(read_paper_text(
        context.state_path("reconciliation_latch"), encoding="utf-8", max_bytes=16384,
    ))
    # Only the position is a new admission. After it exists, finish the
    # evidence under the drain lease just like recovery of that exact fill.
    if (not _epoch_latch_matches(context, latch) or latch["reconciliation_required"]
            or not PAPER_EXECUTION_ENABLED or REAL_EXECUTION_ENABLED
            or _epoch_memory_block(persistence_only=admission is None)
            or (admission is not None and _epoch_opening_denial(context, *admission))):
        raise ValueError("FALCON_PAPER_EPOCH_AUTHORITY_EXPIRED")


def _prepare_opening(context, positions, seen, position, marker, opening, projection, evidence):
    previous = _bound_receipt(context, positions)
    if (not isinstance(evidence, EpochAdmissionEvidence)
            or evidence.receipt_sha256 != _projection_digest(previous)
            or not _valid_event_prefix(evidence.event_count, evidence.event_sha256)
            or evidence.event_count <= (previous["event_count"] if previous else len(positions))):
        raise ValueError("FALCON_PAPER_EPOCH_EVENT_PREFIX_INVALID")
    if previous and previous["status"] != "VERIFIED":
        raise ValueError("FALCON_PAPER_EPOCH_OPENING_UNFINISHED")
    signal, event = projection
    position["epoch_projection_sha256"] = epoch_projection_digest(signal, event)
    if not epoch_entry_projections_match(context, [position], [signal], [event]):
        raise ValueError("FALCON_PAPER_EPOCH_PROPOSAL_INVALID")
    log = read_paper_text(context.state_path("paper_log"), encoding="utf-8", max_bytes=_EPOCH_LOG_READ_BYTES)
    if len(log.encode()) + len(json.dumps(opening, ensure_ascii=False).encode()) + 1 > _EPOCH_LOG_READ_BYTES:
        raise ValueError("FALCON_PAPER_EPOCH_LOG_FULL")
    open_count = sum(row["status"] == "OPEN" for row in positions)

    admission = position["raw_plan"]["payload"], open_count
    doc = dict(
        _entry_binding(context), status="PENDING", trade_id=position["trade_id"],
        event_count=evidence.event_count, event_sha256=evidence.event_sha256,
        projection=position["epoch_projection_sha256"], marker=marker, opening=opening,
        signal=signal, event=event, before=hashlib.sha256(_entry_bytes([positions, seen])).hexdigest(),
        log_before=hashlib.sha256(log.encode()).hexdigest(),
    )

    def before_publish():
        _check_epoch_opening_prefix(context, positions, seen, doc["log_before"], previous, admission=admission)

    _save_receipt(context, doc, before_publish=before_publish)
    # Do not undo a published receipt, even if the following fill is refused.
    _check_epoch_opening_prefix(context, positions, seen, doc["log_before"], doc, admission=admission)
    return doc


def _projection_digest(doc):
    return hashlib.sha256(_entry_bytes(doc)).hexdigest() if doc is not None else None


def _pending_token(doc):
    return doc["status"], doc["signal"], doc["event"], _projection_digest(doc)


def _checked_projection_receipt(context, positions):
    with _PAPER_EXECUTION_LOCK:
        if load_configured_active_falcon_paper_epoch_context(data_root=DATA_DIR) != context:
            raise ValueError("FALCON_PAPER_EPOCH_CONTEXT_CHANGED")
        doc = _bound_receipt(context, positions)
        if not doc:
            return None
        if not _receipt_marker_matches(context, positions[-1], doc):
            raise ValueError("FALCON_PAPER_EPOCH_SEEN_MISMATCH")
        if doc["status"] == "VERIFIED":
            return doc
        # A pending projection authorizes recovery only while the new epoch
        # latch, positions, logs and outcomes still agree with this sample.
        current, _ = falcon_paper_epoch_report_snapshot(context.epoch_id)
        if not _paper_json_values_match_exactly(current, positions):
            raise ValueError("FALCON_PAPER_EPOCH_LEDGER_CHANGED")
        if _epoch_memory_block(persistence_only=True):
            raise ValueError("FALCON_PAPER_RECONCILIATION_REQUIRED_IN_MEMORY")
        return doc


def epoch_projection_version(context, positions):
    """Bind a sample to the whole receipt, including an already confirmed opening."""
    doc = _checked_projection_receipt(context, positions)
    if doc and doc["status"] != "VERIFIED":
        token = _pending_token(doc)
        return token, token[-1]
    return None, _projection_digest(doc)


def _transition_receipt(context, positions, doc, finish):
    """Do not overwrite a successor or return a reservation after revocation."""
    updated = dict(doc, status=finish)

    def before_publish():
        if not _paper_json_values_match_exactly(_checked_projection_receipt(context, positions), doc):
            raise EpochProjectionConflict("FALCON_PAPER_EPOCH_RECEIPT_CHANGED")

    _save_receipt(context, updated, before_publish=before_publish)
    if finish != "CONFLICT" and not _paper_json_values_match_exactly(
        _checked_projection_receipt(context, positions), updated
    ):
        raise EpochProjectionConflict("FALCON_PAPER_EPOCH_RECEIPT_CHANGED")
    return updated


def epoch_pending_projection(context, positions, *, finish=None, expected=None):
    """Serialize transitions on the same receipt. ACK allows only readback, never another write."""
    with _PAPER_EXECUTION_LOCK:
        doc = _checked_projection_receipt(context, positions)
        if not doc or doc["status"] == "VERIFIED":
            if finish is not None:
                raise EpochProjectionConflict("FALCON_PAPER_EPOCH_RECEIPT_CHANGED")
            return None
        observed = _pending_token(doc)
        if finish is None:
            return observed
        if not _paper_json_values_match_exactly(expected, observed):
            raise EpochProjectionConflict("FALCON_PAPER_EPOCH_RECEIPT_CHANGED")
        transitions = {
            "PENDING": ("ATTEMPTED", "VERIFIED"),
            "ATTEMPTED": ("ACKNOWLEDGED", "VERIFIED"),
            "ACKNOWLEDGED": ("VERIFIED", "CONFLICT"),
        }
        if finish not in transitions[doc["status"]]:
            raise ValueError("FALCON_PAPER_EPOCH_RECEIPT_INVALID")
        updated = _transition_receipt(context, positions, doc, finish)
        if finish in ("ATTEMPTED", "ACKNOWLEDGED"):
            return _pending_token(updated)
        if finish == "VERIFIED":
            return _projection_digest(updated)
        return None


def confirm_epoch_projection(context, positions, receipt_digest, *, pair_unchanged):
    """Finish the readback of this publication only, after Redis I/O has ended."""
    with _PAPER_EXECUTION_LOCK:
        if load_configured_active_falcon_paper_epoch_context(data_root=DATA_DIR) != context:
            raise ValueError("FALCON_PAPER_EPOCH_CONTEXT_CHANGED")
        current, _ = falcon_paper_epoch_report_snapshot(context.epoch_id)
        if not _paper_json_values_match_exactly(current, positions):
            raise ValueError("FALCON_PAPER_EPOCH_LEDGER_CHANGED")
        doc = _bound_receipt(context, current)
        if not current and doc is None and receipt_digest is None and pair_unchanged is True:
            return
        if (not doc or doc["status"] != "VERIFIED"
                or _projection_digest(doc) != receipt_digest):
            raise EpochProjectionConflict("FALCON_PAPER_EPOCH_RECEIPT_CHANGED")
        if not _receipt_marker_matches(context, current[-1], doc):
            raise ValueError("FALCON_PAPER_EPOCH_SEEN_MISMATCH")
        # Only a proven divergence can mark this exact publication as
        # conflicted. Never rewrite a successor or mark a timeout as a loss.
        if pair_unchanged is False:
            _transition_receipt(context, current, doc, "CONFLICT")
            raise EpochProjectionConflict("FALCON_PAPER_EPOCH_RECEIPT_CONFLICT")
        if pair_unchanged is not True:
            raise ValueError("FALCON_PAPER_EPOCH_SAMPLE_INVALID")


def _recover_opening_prefix(context, positions, seen):
    """Complete an exact interrupted disk prefix. Never create a position."""
    doc = _bound_receipt(context, positions)
    if not doc or doc["status"] != "PENDING":
        return False
    last = positions[-1]
    key = last["idempotency_key"]
    marker = doc["marker"]
    proposal = doc["opening"]
    log = context.state_path("paper_log")
    prefix = read_paper_text(log, encoding="utf-8", max_bytes=_EPOCH_LOG_READ_BYTES)
    before_seen = {k: v for k, v in seen.items() if k != key}
    lifecycle = _falcon_paper_epoch_lifecycle_storage_state(context, positions)
    if (last.get("status") != "OPEN" or not PAPER_EXECUTION_ENABLED or REAL_EXECUTION_ENABLED
            or not _paper_json_values_match_exactly(last, proposal["result"]["position"])
            or not _paper_json_values_match_exactly(marker, _opening_marker(last))
            or not _paper_json_values_match_exactly(proposal, _opening_record(last, proposal["result"]["warnings"]))
            or not _epoch_opening_matches_birth(context, last)
            or not falcon_paper_epoch_stop_is_consistent(last)
            or not all(_epoch_http_execution_matches_plan(p) for p in positions)
            or doc["before"] != hashlib.sha256(_entry_bytes([positions[:-1], before_seen])).hexdigest()
            or doc["log_before"] != hashlib.sha256(prefix.encode()).hexdigest()
            or not _falcon_paper_epoch_entry_log_state(context, positions[:-1])["ready"]
            or not lifecycle["ready"] or lifecycle["pending_count"] != 0
            or _epoch_result_error(context, positions[:-1])
            or not _paper_persistence_guard()["allowed"]
            or load_configured_active_falcon_paper_epoch_context(data_root=DATA_DIR) != context):
        return False
    seen_path = context.state_path("paper_seen")
    complete = {**seen, key: marker}

    def check_prefix(expected_seen, staged_prefix=None):
        _check_epoch_opening_prefix(context, positions, expected_seen, doc["log_before"], doc,
                                    staged_prefix=staged_prefix)

    if _epoch_memory_block(persistence_only=True):
        return False
    if key in seen:
        if not _paper_json_values_match_exactly(marker, seen[key]):
            return False
    elif not _write_json(seen_path, complete, before_publish=lambda: check_prefix(seen)):
        return False
    if not _append_jsonl(log, proposal, before_publish=lambda prior: check_prefix(complete, prior)):
        return False
    return _paper_json_values_match_exactly(_read_receipt(context), doc)


def recover_falcon_epoch_opening(context):
    with _PAPER_EXECUTION_LOCK:
        try:
            if context is None or _epoch_memory_block(persistence_only=True):
                return False
            state = _falcon_paper_epoch_runtime_state(_repair_context=context, require_opening_proof=True)
            return (state.get("ready") is True and state.get("epoch_id") == context.epoch_id
                    and _opening_status(context, state["positions"]) in (
                        None, "FALCON_PAPER_EPOCH_REDIS_PROJECTION_PENDING"
                    )
                    and load_configured_active_falcon_paper_epoch_context(data_root=DATA_DIR) == context
                    and not _epoch_memory_block(persistence_only=True))
        except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError, ArithmeticError):
            return False


def _opening_marker(row):
    return dict(seen_at=row["opened_at"], **{k: row[k] for k in (
        "trade_id", "symbol", "side", "bot", "setup", "mode", "paper_epoch_id"
    )})


def _opening_record(row, warnings):
    shared = dict(version=VERSION, generated_at=row["opened_at"], trade_id=row["trade_id"],
                  idempotency_key=row["idempotency_key"])
    result = dict(shared, ok=True, status="PAPER_OPENED", position=row, errors=[],
                  warnings=list(warnings), exchange_executor_called=False, paper_executor_called=True,
                  real_execution_enabled=False, paper_execution_enabled=True)
    return dict(shared, event="PAPER_TRADE_OPENED", epoch=row["opened_epoch"], bot="FALCON",
                mode="PAPER", paper_epoch_id=row["paper_epoch_id"], result=result)


def _falcon_paper_epoch_runtime_state(
    *, allow_projection_latch_for_management: bool = False, for_http=False, _repair_context=None,
    require_opening_proof=False,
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
    if _repair_context is not None and _repair_context != context:
        return {"ready": False, "status": "FALCON_PAPER_EPOCH_CONTEXT_CHANGED"}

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
        latch = epoch_json_loads(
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
    if not _epoch_latch_matches(context, latch, authority_only=True):
        return {"ready": False, "status": "FALCON_PAPER_EPOCH_LATCH_INVALID"}
    management_only = False
    if latch["reconciliation_required"] or not _epoch_latch_matches(context, latch):
        # Failure fields contradict a clear latch. Never admit or repair;
        # retain the same limited protection as for a raised projection latch.
        projection_failure_reasons = (
            "FALCON_EPOCH_EVENT_HISTORY_WRITE_FAILED",
            "FALCON_EPOCH_SIGNAL_HISTORY_WRITE_FAILED",
        )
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
    diagnostic = {"for_http": True} if for_http else {}
    entry_log_state = _falcon_paper_epoch_entry_log_state(context, positions, **diagnostic)
    interrupted = entry_log_state.get("status") == "FALCON_PAPER_EPOCH_ENTRY_LOG_INVALID:ValueError"
    if not _epoch_seen_matches_positions(positions, seen, allow_missing_tail=interrupted):
        if not allow_projection_latch_for_management:
            return {"ready": False, "status": "FALCON_PAPER_EPOCH_SEEN_IDENTITY_CONFLICT"}
        # The manager can still protect an audited position. Require the same
        # opening log and lifecycle checks as for a failed Redis projection.
        management_only = True
    proof_required = (require_opening_proof or allow_projection_latch_for_management
                      or bool(positions and "epoch_projection_sha256" in positions[-1]))
    opening_proved = False
    if entry_log_state.get("ready") and (proof_required or for_http):
        # A completed log must still match the exact bytes committed before
        # the last opening. Later refusals do not belong to that prefix.
        try:
            receipt = _bound_receipt(context, positions, local_ledger=True)
            opening_proved = receipt is None or receipt["log_before"] == entry_log_state["log_before"]
        except Exception:
            opening_proved = False
        # Keep older diagnostic ledgers visible without certifying settlement.
        if proof_required and not opening_proved:
            entry_log_state = dict(entry_log_state, ready=False,
                                   status="FALCON_PAPER_EPOCH_OPENING_UNCONFIRMED")
    if (allow_projection_latch_for_management
            and entry_log_state.get("status") in (
                "FALCON_PAPER_EPOCH_OPENING_RECORD_CONFLICT", "FALCON_PAPER_EPOCH_REFUSAL_RECORD_CONFLICT",
                "FALCON_PAPER_EPOCH_OPENING_UNCONFIRMED",
            )):
        management_only = True
    elif entry_log_state.get("ready") is not True:
        if (not for_http and not management_only and _repair_context == context
                and interrupted
                and _recover_opening_prefix(context, positions, seen)):
            return _falcon_paper_epoch_runtime_state(require_opening_proof=True)
        return {
            "ready": False,
            "status": entry_log_state.get("status"),
            "entry_log_ready": False,
            "entry_log_status": entry_log_state.get("status"),
            "entry_log_event_count": entry_log_state.get("event_count"),
        }
    lifecycle_state = _falcon_paper_epoch_lifecycle_storage_state(context, positions, **diagnostic)
    try:
        matches = all(_epoch_http_execution_matches_plan(p) for p in positions)
    except (KeyError, ValueError, TypeError, ArithmeticError, AttributeError):
        matches = False
    if not matches:
        return {"ready": False, "epoch_id": context.epoch_id, "entry_log_ready": False,
                "status": "FALCON_PAPER_EPOCH_EXECUTION_PLAN_MISMATCH"}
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
        "conflicting_trail_stops": lifecycle_state.get("conflicting_trail_stops", {}),
        "lifecycle_outbox_pending_count": lifecycle_state.get("pending_count"),
        "transitions": lifecycle_state.get("transitions"),
        **({"http_events": lifecycle_state.get("http_events")} if for_http else {}),
        "opening_proved": opening_proved,
        "entry_log_ready": entry_log_state["ready"],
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
        state = _falcon_paper_epoch_runtime_state(require_opening_proof=True)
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


def _epoch_http_version(context):
    """Stamp the executor read set, including replacements of same-size ledgers."""
    from falcon_paper_epoch_registry import EPOCH_STATE_FILES

    stamp = [context.epoch_id, context.epoch_dir, context.signal_candle_cutoff_ms,
             context.source_commit, context.legacy_latch_sha256]
    paths = {name: context.state_path(name) for name in EPOCH_STATE_FILES}
    paths["opening_receipt"] = _receipt_path(context)
    paths.update(legacy_positions=PAPER_POSITIONS_FILE, legacy_seen=PAPER_SEEN_FILE)
    files = {}
    for name, path in paths.items():
        try:
            info = paper_file_stat(path)
        except FileNotFoundError:
            files[name] = None
        else:
            files[name] = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    return stamp, files


def _epoch_log_capacity(files):
    """Read headroom, not free disk space or permission to append."""
    limit = _EPOCH_LOG_READ_BYTES
    capacity = {}
    for name in ("paper_log", "lifecycle_log", "outcome_log"):
        meta = files.get(name)
        if meta is None:
            capacity[name] = None
            continue
        used = meta[2]
        capacity[name] = {
            "bytes": used,
            "read_limit_bytes": limit,
            "remaining_bytes": max(0, limit - used),
            "status": "EXCEEDED" if used > limit else "AT_LIMIT" if used == limit else "BELOW_LIMIT",
        }
    return capacity


def _executor_http_snapshot(read, *, include_log_capacity=False, **kwargs):
    """A queued GET can retry once after a burst; never pin management during an active epoch read."""
    busy = {"ok": False, "status": "FALCON_PAPER_EPOCH_READ_BUSY"}

    def writer_active(*, wait=False):
        # A queued GET can yield to subsequent lock holders before taking
        # either stamp. A writer must never wait for our file reads.
        if not PAPER_STATE_LOCK.acquire(timeout=1.0 if wait else 0):
            return True
        PAPER_STATE_LOCK.release()
        return False

    # A reader queued behind an entry can also overlap the manager's first
    # tick. Only that queued reader gets a second, entirely fresh snapshot.
    queued = writer_active()
    for _ in range(2 if queued else 1):
        with _PAPER_EXECUTION_LOCK:
            if not _falcon_paper_epoch_selection_present():
                return read(**kwargs)
        try:
            context = load_configured_active_falcon_paper_epoch_context(data_root=DATA_DIR)
        except Exception:
            context = None
        if context is None:
            # Keep the existing blocked diagnostics for PREPARED/invalid selectors.
            result = read(**kwargs)
            if result.get("ok") or result.get("falcon_paper_epoch_id") is not None:
                return busy
            return result
        try:
            if writer_active(wait=queued):
                continue
            before = _epoch_http_version(context)
            if writer_active(wait=queued):
                continue
            result = read(**kwargs)
            if writer_active(wait=queued):
                continue
            current = load_configured_active_falcon_paper_epoch_context(data_root=DATA_DIR)
            if current is None or _epoch_http_version(current) != before or writer_active(wait=queued):
                continue
            if result.get("falcon_paper_epoch_id") not in (None, context.epoch_id):
                return busy
            if include_log_capacity and result.get("falcon_paper_epoch_id") == context.epoch_id:
                result["falcon_paper_epoch_log_capacity"] = _epoch_log_capacity(before[1])
            return result
        except Exception:
            return {"ok": False, "status": "FALCON_PAPER_EPOCH_READ_UNAVAILABLE"}
    return busy


def _epoch_http_execution_matches_plan(row):
    """Compare immutable execution fields, never today's sizing or a moved stop."""
    plan = row["raw_plan"]
    payload = plan["payload"]
    fill = row["simulated_fill"]
    risk = payload.get("risk_pct")
    if risk is not None and (isinstance(risk, bool) or _safe_float(risk) is None):
        return False
    entry, qty, capital = payload["entry"], plan["requested_qty"], plan["capital_allocated"]
    for number in (entry, qty, capital, payload["sl"], payload["tp50"], payload["paper_notional_usdt"]):
        if type(number) is not float or not math.isfinite(number) or number <= 0:
            return False
    if (capital != payload["paper_notional_usdt"] or qty != capital / entry
            or _build_trade_id(plan) != row["trade_id"]
            or not (payload["tp50"] > entry if row["side"] == "LONG" else payload["tp50"] < entry)):
        return False
    expected = (entry, payload["sl"], payload["tp50"], _safe_float(risk), qty, capital, entry, qty, qty)
    actual = (row["entry"], row["sl_initial"], row["tp50"], row["risk_pct"], row["requested_qty"],
              row["capital_allocated"], fill["price"], fill["requested_quantity"], fill["filled_quantity"])
    return _paper_json_values_match_exactly(actual, expected)


def _epoch_http_ledger_state():
    return _falcon_paper_epoch_runtime_state(for_http=True)


def confirmed_epoch_http_ledger(context):
    """Read the proven epoch rows and transitions under the route's version checks."""
    state = _epoch_http_ledger_state()
    if (
        state.get("ready") is True
        and state.get("epoch_id") == context.epoch_id
        and state.get("opening_proved") is True
        and state.get("lifecycle_log_ready") is True
        and state.get("lifecycle_outbox_pending_count") == 0
        and isinstance(state.get("positions"), list)
        and isinstance(state.get("http_events"), list)
        and load_configured_active_falcon_paper_epoch_context(data_root=DATA_DIR) == context
    ):
        return {"positions": state["positions"], "events": state["http_events"]}
    return None


def epoch_http_ledger_confirmed(context, positions):
    """Require opening and lifecycle evidence for the exact HTTP result snapshot."""
    ledger = confirmed_epoch_http_ledger(context)
    return ledger is not None and _paper_json_values_match_exactly(ledger["positions"], positions)


def get_falcon_paper_epoch_state(*, for_http=False) -> Dict[str, Any]:
    """Return the ledger. Only HTTP additionally checks proof of settlement."""
    if for_http:
        return _executor_http_snapshot(_read_falcon_paper_epoch_state, for_http=True)
    with _PAPER_EXECUTION_LOCK:
        return _read_falcon_paper_epoch_state()


def _read_falcon_paper_epoch_state(*, for_http=False):
    state = _epoch_http_ledger_state() if for_http else _falcon_paper_epoch_runtime_state()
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
    result = {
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
    if for_http:
        # A missing result does not erase exposure. Do not tell operators
        # settlement is complete based solely on the flag on a position.
        try:
            context = load_configured_active_falcon_paper_epoch_context(data_root=DATA_DIR)
            confirmed = (
                context is not None and context.epoch_id == state["epoch_id"]
                and state.get("opening_proved") is True
                and state.get("lifecycle_log_ready") is True
                and state.get("lifecycle_outbox_pending_count") == 0
                and _epoch_result_error(context, state["positions"], for_http=True) is None
            )
        except Exception:
            confirmed = False
        result["outcome_confirmed"] = confirmed
        if not confirmed:
            result["pending_outcome"] = None
    return result


def _epoch_result_error(context, positions, *, for_http=False):
    """Internal callers hold the lock; HTTP must revalidate the read set before display."""
    if any(row["status"] == "CLOSED" and row.get("outcome_evaluated") is not True
           for row in positions):
        return "FALCON_PAPER_EPOCH_OUTCOME_PENDING"
    try:
        from outcome_evaluator import require_reconciled_falcon_epoch_results

        require_reconciled_falcon_epoch_results(context, positions, for_http=for_http)
    except Exception:
        return "FALCON_PAPER_EPOCH_OUTCOME_RECONCILIATION_INVALID"
    return None


def falcon_paper_epoch_report_snapshot(expected_epoch_id):
    """One reconciled read for summaries; never use Redis or legacy fallback."""
    with _PAPER_EXECUTION_LOCK:
        state = _falcon_paper_epoch_runtime_state(require_opening_proof=True)
        if state.get("status") == "FALCON_PAPER_EPOCH_SEEN_IDENTITY_CONFLICT":
            raise ValueError("FALCON_PAPER_EPOCH_SEEN_MISMATCH")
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
    explicit derived-Redis failure reasons, conflicting seen cache or contradictory
    opening metadata (with immutable identity, fill and protection verified)
    may use this path. Unknown, malformed, or position latches remain unavailable.
    """
    with _PAPER_EXECUTION_LOCK:
        state = _falcon_paper_epoch_runtime_state(
            allow_projection_latch_for_management=True
        )
        # Protection is independent of admission. Never advertise a pending
        # or unconfirmed opening as ready, even if the lifecycle log is intact.
        admission_clear = False
        if state.get("ready") and not state.get("management_only") and not _epoch_memory_block():
            try:
                ctx = load_configured_active_falcon_paper_epoch_context(data_root=DATA_DIR)
                admission_clear = (ctx.epoch_id == state["epoch_id"]
                                   and _opening_status(ctx, state["positions"]) is None)
            except Exception:
                admission_clear = False
        # Do not disable stops on other positions while settlement is
        # incomplete. Only the evaluator may repair a validated prefix.
        needs_result_check = False
        if (state.get("ready") and not state.get("management_only")
                and not state.get("pending_outcome_count")
                and any(p["status"] == "CLOSED" for p in state["positions"])):
            ctx = load_configured_active_falcon_paper_epoch_context(data_root=DATA_DIR)
            needs_result_check = bool(_epoch_result_error(ctx, state["positions"]))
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
        "falcon_paper_epoch_result_check_needed": needs_result_check,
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
            admission_clear
            and state["lifecycle_log_ready"] is True
            and state["lifecycle_outbox_pending_count"] == 0
        ),
        "source": "validated_epoch_management_ledger",
    }


def _write_json(path: Path, payload: Any, *, before_publish=None) -> bool:
    """Durably replace one PAPER state file; report failures to the caller."""
    if before_publish is not None:
        try:
            encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False, indent=2).encode("utf-8")
            write_paper_bytes_atomically(path, encoded, after_temp_fsync=before_publish)
            return True
        except Exception:
            # Match write_json_atomically: even a directory fsync failure
            # after replacement is unconfirmed, never an invitation to retry.
            return False
    return write_json_atomically(path, payload)


def _append_jsonl(path: Path, payload: Dict[str, Any], *, before_publish=None) -> bool:
    if not _paper_file_access_verified(path):
        return False
    append_paper_text(
        path,
        json.dumps(payload, ensure_ascii=False) + "\n",
        encoding="utf-8",
        **({"before_publish": before_publish} if before_publish is not None else {}),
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


def execute_paper_from_engine(engine_payload: Dict[str, Any], *, _epoch_projection=None) -> Dict[str, Any]:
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
    # Capture freshness before any I/O. A still-forming candle cannot
    # become admissible just because this call waits across the boundary.
    current_on_arrival = (
        "paper_epoch_id" in payload
        and epoch_entry_candle_is_current(payload, payload.get("timeframe"))
    )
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
    opened_at = _now_br() if epoch_context is None else None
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
        "opened_epoch": time.time() if epoch_context is None else None,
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

    # Obtain a fresh sample before taking the disk lock; recheck the exact
    # admitted identities under that lock, including direct engine calls.
    projection_ids = None
    evidence = None
    if (
        epoch_context is not None
        and not RUNTIME_DRAIN.is_draining()
        and _falcon_paper_epoch_manager_gate(epoch_context)["ready"]
    ):
        try:
            falcon = sys.modules["main"].LOADED_BOTS["FALCON"]
            if _epoch_projection is not None:
                # Freeze the proposed event while its byte budget is checked
                # against the same pair used to admit this fill.
                _epoch_projection = epoch_json_loads(_entry_bytes(_epoch_projection))
                if (not isinstance(_epoch_projection, list) or len(_epoch_projection) != 2
                        or not all(isinstance(row, dict) for row in _epoch_projection)):
                    raise ValueError("FALCON_PAPER_EPOCH_PROPOSAL_INVALID")
                evidence = falcon._falcon_epoch_entry_evidence(
                    epoch_context, proposed_event=_epoch_projection[1]
                )
                if isinstance(evidence, EpochAdmissionEvidence):
                    projection_ids = evidence.trade_ids
            else:
                projection_ids = falcon._falcon_epoch_entry_evidence(epoch_context)
        except EpochHistoryFull:
            return {"ok": False, "payload": {
                "ok": False, "status": "FALCON_PAPER_EPOCH_HISTORY_FULL",
                "exchange_executor_called": False, "paper_executor_called": True,
            }}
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
            if (existing_position is not None and idem not in seen
                    and not (epoch_context is not None and "epoch_projection_sha256" in existing_position)):
                # Never replace a receipt-bound marker with this older shape.
                # Only validated prefix recovery may restore a missing one.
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

        if epoch_context is not None and (
            projection_ids != tuple(row["trade_id"] for row in positions)
            or _opening_status(epoch_context, positions)
        ):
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
        if epoch_context is not None:
            # The last disk probe may block. Do not spend stale admission
            # authority, or date the simulated fill back to the start of I/O.
            error = _epoch_opening_denial(epoch_context, payload, open_position_count)
            opened_epoch = time.time()
            if not error and not current_on_arrival:
                error = "FALCON_PAPER_ENTRY_CANDLE_NOT_CURRENT"
            if not error and _epoch_projection is None:
                # A direct plan can identify a duplicate, not supply the
                # scanner observations required to recover a new admission.
                error = "FALCON_PAPER_EPOCH_PROJECTION_REQUIRED"
            if error:
                return {"ok": False, "payload": {
                    "ok": False, "status": error, "errors": [error],
                    "version": VERSION, "generated_at": _now_br(),
                    "idempotency_key": idem,
                    "exchange_executor_called": False, "paper_executor_called": True,
                }}

            opened_at = datetime.fromtimestamp(opened_epoch).strftime("%d/%m/%Y %H:%M:%S")
            position["opened_epoch"] = opened_epoch
            position["opened_at"] = simulated_fill["filled_at"] = opened_at
            position["simulated_disaster_stop"] = build_epoch_disaster_stop(position)
            if not falcon_paper_epoch_stop_is_consistent(position):
                return {"ok": False, "payload": {
                    "ok": False,
                    "status": "FALCON_PAPER_EPOCH_PROTECTION_INVALID",
                    "exchange_executor_called": False,
                    "paper_executor_called": True,
                }}
        proposed_opening = None
        if epoch_context is not None:
            proposed_opening = _opening_record(position, validation["warnings"])
            try:
                pending = _prepare_opening(epoch_context, positions, seen, position, _opening_marker(position),
                                           proposed_opening, _epoch_projection, evidence)
            except Exception:
                return {"ok": False, "payload": {
                    "ok": False, "status": "FALCON_PAPER_EPOCH_OPENING_NOT_PREPARED",
                    # A receipt may already have replaced the previous one.
                    # Never append a denial to an unverified opening prefix.
                    "reconciliation_required": _opening_status(epoch_context, positions) is not None,
                    "exchange_executor_called": False, "paper_executor_called": True,
                }}
        new_positions = [*positions, position]
        if epoch_context is None:
            position_persisted = _write_json(positions_file, new_positions)
        else:
            position_persisted = _write_json(
                positions_file, new_positions, before_publish=lambda: _check_epoch_opening_prefix(
                    epoch_context, positions, seen, pending["log_before"], pending,
                    admission=(payload, open_position_count),
                ),
            )
        if not position_persisted:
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
            if epoch_context is not None:
                # PENDING is not proof of a fill. A failed directory fsync can
                # also leave the replaced position visible. Only recovery can tell.
                result.update(
                    reason="gravação da posição PAPER não confirmada; reconciliação necessária",
                    position_persisted=None, reconciliation_required=True,
                    entry_audit_log_persisted=False,
                )
            return {"ok": False, "payload": result}

        marker = _opening_marker(position) if proposed_opening else {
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
        new_seen = {**seen, idem: marker}
        if epoch_context is None:
            seen_persisted = _write_json(seen_file, new_seen)
        else:
            seen_persisted = _write_json(
                seen_file, new_seen, before_publish=lambda: _check_epoch_opening_prefix(
                    epoch_context, new_positions, seen, pending["log_before"], pending,
                ),
            )
        if epoch_context is not None and not seen_persisted:
            # The replace may or may not have completed. Leave the log at
            # the exact prefix committed in the pending receipt. Management
            # can prove both cases before appending the opening exactly once.
            error = "FALCON_PAPER_EPOCH_SEEN_WRITE_UNCONFIRMED"
            return {"ok": False, "payload": {
                "ok": False, "status": error, "errors": [error],
                "version": VERSION, "generated_at": _now_br(),
                "trade_id": trade_id, "idempotency_key": idem,
                "position_persisted": True, "entry_audit_log_persisted": False,
                "exchange_executor_called": False, "paper_executor_called": True,
            }}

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
            record = proposed_opening or {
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
            }
            if epoch_context is None:
                entry_log_persisted = _append_jsonl(log_file, record)
            else:
                entry_log_persisted = _append_jsonl(
                    log_file, record, before_publish=lambda staged: _check_epoch_opening_prefix(
                        epoch_context, new_positions, new_seen, pending["log_before"], pending,
                        staged_prefix=staged,
                    ),
                )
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


def _read_paper_integrated_health(*, for_http=False, open_only=False) -> Dict[str, Any]:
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
        (_epoch_http_ledger_state() if for_http else _falcon_paper_epoch_runtime_state())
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
            "FALCON_PAPER_EPOCH_OPENING_RECORD_CONFLICT",
            "FALCON_PAPER_EPOCH_REFUSAL_RECORD_CONFLICT",
            "FALCON_PAPER_EPOCH_OPENING_UNCONFIRMED",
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
                # Both readers must use the positions checked against the
                # opening log, not a second copy validated only for shape.
                epoch_positions = epoch_runtime_state.get("positions")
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

    if (epoch_configured and state_files_present and mount_verified
            and epoch_runtime_state.get("ready") is not True
            and (for_http or epoch_runtime_state.get("status") == "FALCON_PAPER_EPOCH_OPENING_UNCONFIRMED")):
        state_files_valid = False
        state_files_status = epoch_runtime_state.get("status") or "FALCON_PAPER_EPOCH_STATE_UNAVAILABLE"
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

    if open_only:
        if not state_files_valid:
            return {"ok": False, "status": state_files_status, "generated_at": _now_br(),
                    "count": None, "positions": None}
        if not epoch_configured and not for_http:
            # Preserve the shared-only endpoint's second required read.
            try:
                rows = _read_state_json(PAPER_POSITIONS_FILE, [], required=True)
                markers = _read_state_json(PAPER_SEEN_FILE, {}, required=True)
                if not _paper_state_shape_is_valid(rows, markers):
                    raise ValueError("PAPER_STATE_FILES_INVALID")
            except Exception:
                return {"ok": False, "status": "PAPER_STATE_FILES_INVALID",
                        "generated_at": _now_br(), "count": None, "positions": None}
            open_positions = [p for p in rows if p.get("status") == "OPEN"]
        return {"ok": True, "generated_at": _now_br(), "count": len(open_positions), "positions": open_positions}

    # HTTP may only claim zero pending results after checking the actual
    # outcome markers. An earlier rejection can skip that check altogether.
    result_error = "NOT_CHECKED"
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
    elif result_error := _epoch_result_error(
        epoch_context, epoch_runtime_state["positions"], for_http=for_http
    ):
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
    elif opening_error := _opening_status(epoch_context, epoch_runtime_state["positions"]):
        epoch_admission_ready = False
        epoch_runtime_integration_ready = False
        epoch_admission_status = opening_error
        if opening_error in ("FALCON_PAPER_EPOCH_OPENING_UNCONFIRMED",
                             "FALCON_PAPER_EPOCH_REDIS_PROJECTION_CONFLICT",
                             "FALCON_PAPER_EPOCH_SEEN_IDENTITY_CONFLICT"):
            falcon_reconciliation = {"blocked": True, "status": opening_error}
    else:
        # Receipt and outcome reads can outlast a heartbeat or overlap drain.
        # Never upgrade a manager that was already unavailable at the start.
        if epoch_manager.get("ready") is True:
            epoch_manager = _falcon_paper_epoch_manager_gate(epoch_context)
        if RUNTIME_DRAIN.is_draining():
            epoch_admission_ready = False
            epoch_runtime_integration_ready = False
            epoch_admission_status = "ENTRY_BLOCKED_RUNTIME_DRAIN"
        elif epoch_manager.get("ready") is not True and (
            epoch_runtime_state["positions"] or epoch_manager.get("capacity_blocked") is True
        ):
            # A disabled capacity also vetoes the very first entry.
            # A crash can leave a durable VERIFIED receipt before the paired
            # readback finishes. Keep the ledger visible for protective closes.
            epoch_admission_ready = False
            epoch_runtime_integration_ready = False
            epoch_admission_status = epoch_manager.get("status") or "FALCON_PAPER_EPOCH_MANAGER_NOT_READY"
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
    # A late receipt conflict must be reflected in both the summary and its reason.
    admission_ready = bool(
        not PAPER_EXECUTION_ENABLED
        or (
            mount_verified
            and state_files_valid
            and max_open_positions is not None
            and falcon_reconciliation.get("blocked") is not True
        )
    )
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

    epoch_pending = (epoch_runtime_state.get("pending_outcome_count")
                     if epoch_configured and epoch_runtime_state.get("ready") is True else None)
    if for_http and epoch_configured and (
        result_error is not None or epoch_runtime_state.get("opening_proved") is not True
    ):
        epoch_pending = pending_outcome_count = None
    # Valid shared files cannot vouch for the active epoch after a restart.
    # Keep a prior shared veto and leave position reads available for protection.
    if epoch_configured and admission_ready and epoch_runtime_integration_ready is not True:
        admission_ready = False
        admission_status = epoch_admission_status if not epoch_admission_ready else epoch_runtime_integration_status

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
            epoch_manager.get("manager_status", epoch_manager.get("status"))
            if epoch_configured else "NOT_CONFIGURED"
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
        "falcon_paper_epoch_pending_outcome": epoch_pending,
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


def paper_integrated_health(*, for_http=False) -> Dict[str, Any]:
    if for_http:
        return _executor_http_snapshot(_read_paper_integrated_health, include_log_capacity=True, for_http=True)
    # The shared in-process lock prevents a reader from combining positions
    # and idempotency snapshots across an executor/lifecycle/outcome write.
    with _PAPER_EXECUTION_LOCK:
        return _read_paper_integrated_health()


def get_paper_integrated_open_positions(*, for_http=False) -> Dict[str, Any]:
    if for_http:
        return _executor_http_snapshot(_read_paper_integrated_health, for_http=True, open_only=True)
    with _PAPER_EXECUTION_LOCK:
        return _read_paper_integrated_health(open_only=True)


def _read_paper_integrated_log(limit: int = 20, *, for_http=False) -> Dict[str, Any]:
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
        text = read_paper_text(
            log_path,
            encoding="utf-8",
            **({"max_bytes": _EPOCH_LOG_READ_BYTES} if epoch_configured else {}),
        )
        if epoch_configured:
            if text and not text.endswith("\n"):
                raise ValueError("FALCON_PAPER_EPOCH_ENTRY_LOG_UNTERMINATED")
            lines = text.split("\n")[:-1]
        else:
            lines = text.splitlines()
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
            item = epoch_json_loads(line) if epoch_configured else json.loads(line)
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
            or not _epoch_log_record_readable(item)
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


def read_paper_integrated_log(limit: int = 20, *, for_http=False) -> Dict[str, Any]:
    if for_http:
        return _executor_http_snapshot(_read_paper_integrated_log, limit=limit, for_http=True)
    with _PAPER_EXECUTION_LOCK:
        return _read_paper_integrated_log(limit)
