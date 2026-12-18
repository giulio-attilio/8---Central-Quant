"""Read-only loader for an explicitly staged Falcon PAPER epoch.

This module does not create or activate epochs and never mutates a Registry.
The active context binds the unchanged historical latch and a pre-existing
epoch Registry; Falcon PAPER positions, management and outcomes use the
isolated integrated-paper file ledger. Generic Central Registry sync excludes
epoch Falcon by design, so that Registry is not the authority for epoch
execution and must not be presented as containing its trades.
"""

from __future__ import annotations

import importlib.util
import hashlib
import json
import math
import os
import re
import sys
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType

from paper_state_storage import paper_data_mount_verified, paper_file_exists, read_paper_text
from paper_state_storage import resolve_paper_data_dir, verify_epoch_file_isolation


MANIFEST_VERSION = "FALCON_PAPER_EPOCH_AUTHORITY_V2"
ACTIVATION_RECEIPT_VERSION = "FALCON_PAPER_EPOCH_ACTIVATION_V2"
REDIS_NAMESPACE_AUDIT_VERSION = "FALCON_PAPER_EPOCH_REDIS_NAMESPACE_AUDIT_V2"
REDIS_PROJECTION_READ_PROOF = "SIGNALS_EVENTS_EVAL_RO_ABSENT_V1"
REDIS_NAMESPACE_SCAN_MAX_CALLS = 64
PERSISTENCE_LATCH_VERSION = "FALCON_PAPER_EPOCH_PERSISTENCE_LATCH_V1"
MANIFEST_FILENAME = "manifest.json"
ACTIVATION_RECEIPT_FILENAME = "activation_receipt.json"
ACTIVATION_ATTEMPT_FILENAME = "activation_attempt.json"
GLOBAL_ACTIVATION_GUARD_FILENAME = ".activation.guard"
REGISTRY_FILENAME = "trade_registry.json"
LEGACY_LATCH_FILENAME = "falcon_paper_persistence_reconciliation.json"
EPOCHS_DIRECTORY = "paper_epochs"
REGISTRY_MODULE_FILENAME = "trade_registry.py"
MANIFEST_MAX_BYTES = 16 * 1024
LEGACY_LATCH_MAX_BYTES = 16 * 1024
EPOCH_ID_ENV = "CENTRAL_FALCON_PAPER_EPOCH_ID"
EPOCH_SOURCE_COMMIT_ENV = "CENTRAL_FALCON_PAPER_EPOCH_SOURCE_COMMIT"
_TRUE_ENV_VALUES = frozenset({"1", "true", "yes", "sim", "on"})
_FALSE_ENV_VALUES = frozenset({"0", "false", "no", "off"})
EPOCH_STATE_FILES = {
    "paper_positions": "paper_integrated_positions.json",
    "paper_seen": "paper_integrated_seen.json",
    "paper_log": "paper_integrated_executor_log.jsonl",
    "lifecycle_log": "paper_lifecycle_log.jsonl",
    "outcome_log": "outcome_evaluator_log.jsonl",
    "outcome_stats": "outcome_stats.json",
    "reconciliation_latch": "falcon_paper_epoch_reconciliation.json",
}
EPOCH_REDIS_KEYS = {
    "falcon:positions": "positions",
    "falcon:signals": "signals",
    "falcon:trades": "trades",
    "falcon:events": "events",
    "falcon:funnel": "funnel",
    "falcon:last_scanned_candles_by_symbol": "last_scanned_candles_by_symbol",
    "falcon:cooldowns": "cooldowns",
    "falcon:management_alert_guard:v1": "management_alert_guard_v1",
    "falcon:central_only_reconcile:tombstones:v1": "central_only_reconcile_tombstones_v1",
}
# Runtime bindings, not the global event stream or Telegram dedup markers.
EPOCH_REDIS_BINDINGS = {
    "POSITIONS_KEY": "falcon:positions",
    "SIGNALS_KEY": "falcon:signals",
    "TRADES_KEY": "falcon:trades",
    "FALCON_PAPER_EPOCH_EVENTS_KEY": "falcon:events",
    "FUNNEL_KEY": "falcon:funnel",
    "LAST_CANDLES_KEY": "falcon:last_scanned_candles_by_symbol",
    "COOLDOWN_KEY": "falcon:cooldowns",
    "FALCON_MANAGEMENT_ALERT_GUARD_KEY": "falcon:management_alert_guard:v1",
    "FALCON_CENTRAL_ONLY_TOMBSTONES_KEY": "falcon:central_only_reconcile:tombstones:v1",
}

_SAFE_EPOCH_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{2,63}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_GIT_SHA = re.compile(r"^[0-9a-f]{40}$")
_MODULE_CACHE: dict[tuple[str, str], ModuleType] = {}
_MODULE_CACHE_LOCK = threading.RLock()


def falcon_redis_route_allowed(key, bindings):
    """Check a reserved key against the loaded epoch AND its exact runtime slot.

    This is a namespace guard, not proof of on-disk authority or admission.
    Non-epoch keys remain subject to the separate legacy and account rules.
    """
    if type(key) is not str:
        return False
    if not key.startswith("falcon:paper_epochs:"):
        return key != "falcon:paper_epochs"
    context = bindings.get("FALCON_PAPER_EPOCH_CONTEXT")
    epoch_id = getattr(context, "epoch_id", None)
    if (bindings.get("FALCON_PAPER_EPOCH_CONFIGURED") is not True
            or type(epoch_id) is not str or not epoch_id or ":" in epoch_id):
        return False
    # A slot collision must not turn a funnel update into a history write.
    # Positions are bound for integrity checks but live only in the disk ledger.
    matches = [legacy for slot, legacy in EPOCH_REDIS_BINDINGS.items() if bindings.get(slot) == key]
    if len(matches) != 1 or matches[0] == "falcon:positions":
        return False
    return key == f"falcon:paper_epochs:{epoch_id}:{EPOCH_REDIS_KEYS[matches[0]]}"


def _has_render_metadata(env) -> bool:
    """Even an empty service marker is not evidence of a local process."""
    return any(key in env for key in ("RENDER_SERVICE_ID", "RENDER_INSTANCE_ID", "RENDER_GIT_COMMIT"))


def falcon_paper_epoch_isolation_required(*, data_root=None, environ=None) -> bool:
    """A selector or any epoch footprint forbids fallback, never grants admission.

    Inspect the directory entry only. A partial preparation, dangling link or
    inaccessible storage must not make the shared ledger current on restart.
    """
    env = os.environ if environ is None else environ
    if env.get(EPOCH_ID_ENV) or env.get(EPOCH_SOURCE_COMMIT_ENV):
        return True
    try:
        root = Path(data_root) if data_root is not None else resolve_paper_data_dir(__file__)
        if root.is_symlink():
            return True
        if env.get("RENDER", "").strip().lower() == "true":
            # A subdirectory can pass the mount check while hiding /data/paper_epochs.
            # Both the configured root and the caller's cached root must agree.
            configured = env.get("CENTRAL_DATA_DIR") or env.get("DATA_DIR") or "/data"
            if root != Path("/data") or Path(configured) != root or not paper_data_mount_verified(root):
                return True
        elif _has_render_metadata(env):
            # A service that lost both selectors and its host flag must not
            # start using the legacy ledger, even with an empty local root.
            return True
        try:
            (root / EPOCHS_DIRECTORY).lstat()
        except FileNotFoundError:
            return False
    except (OSError, RuntimeError, ValueError, TypeError):
        return True
    return True


def prepared_epoch_sha256(documents: dict[str, str]) -> str:
    """Pin the nine original UTF-8 documents, including the PREPARED manifest."""
    if set(documents) != {MANIFEST_FILENAME, REGISTRY_FILENAME, *EPOCH_STATE_FILES.values()}:
        raise ValueError("FALCON_PAPER_EPOCH_INVENTORY_INVALID")
    fingerprints = {
        name: hashlib.sha256(text.encode("utf-8")).hexdigest()
        for name, text in documents.items()
    }
    encoded = json.dumps(fingerprints, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("ascii")).hexdigest()


def parse_epoch_admin_args(parser, argv):
    """Require explicit, single-use long options before any epoch inspection or write."""
    parser.allow_abbrev = False
    parser.add_argument("--data-root", required=True)
    parser.add_argument("--epoch-id", required=True)
    parser.add_argument("--source-commit", required=True)
    tokens = list(sys.argv[1:] if argv is None else argv)
    options = [token.partition("=")[0] for token in tokens if token.startswith("--")]
    if len(options) != len(set(options)):
        parser.error("each epoch option must be specified only once")
    return parser.parse_args(tokens)


def render_source_commit_matches(source_commit: str) -> bool:
    """Require Render epoch operations to name the commit actually deployed."""
    if os.environ.get("RENDER", "").strip().lower() != "true":
        # The hosted mount checks also depend on RENDER. A matching SHA
        # alone is insufficient when that flag and the service disagree.
        return not _has_render_metadata(os.environ)
    deployed_commit = os.environ.get("RENDER_GIT_COMMIT", "")
    return bool(
        _GIT_SHA.fullmatch(source_commit)
        and _GIT_SHA.fullmatch(deployed_commit)
        and deployed_commit == source_commit
    )


def _unique_fields(pairs):
    record = {}
    for name, value in pairs:
        if name in record:
            raise ValueError("FALCON_PAPER_EPOCH_DUPLICATE_FIELD")
        record[name] = value
    return record


def _reject_number(_):
    raise ValueError("FALCON_PAPER_EPOCH_INVALID_NUMBER")


def _finite_float(text):
    value = float(text)
    return value if math.isfinite(value) else _reject_number(text)


def epoch_json_loads(text, *, integers_only=False):
    """Reject ambiguous evidence at every depth, including escaped duplicate keys."""
    return json.loads(text, object_pairs_hook=_unique_fields, parse_constant=_reject_number,
                      parse_float=_reject_number if integers_only else _finite_float)


def epoch_latch_matches(context, latch, *, authority_only=False):
    """A clear latch must be exactly the document produced by staging."""
    if not isinstance(latch, dict) or type(latch.get("reconciliation_required")) is not bool:
        return False
    authority = {
        "version": PERSISTENCE_LATCH_VERSION,
        "paper_epoch_id": context.epoch_id,
        "legacy_history_status": context.legacy_history_status,
        "legacy_latch_sha256": context.legacy_latch_sha256,
        "source_commit": context.source_commit,
    }
    if any(latch.get(k) != v for k, v in authority.items()):
        return False
    # Only a raised latch may carry failure details (reason, timestamp, receipt).
    return (authority_only or latch["reconciliation_required"]
            or set(latch) == {*authority, "reconciliation_required"})


_PREPARED_FIELDS = frozenset({
    "version", "epoch_id", "source_commit", "status", "legacy_history_status",
    "legacy_latch_sha256", "signal_candle_cutoff_ms", "prepared_at_utc",
})
_ACTIVATION_FIELDS = frozenset({
    "version", "activated_at_utc", "pre_activation_manifest_sha256",
    "signal_candle_cutoff_ms", "redis_namespace_audit", "epoch_id_confirmation",
    "source_commit_confirmation",
})


def _epoch_utc(value: object, error: str) -> datetime:
    """Accept only the UTC representation emitted by the epoch writers."""
    if not isinstance(value, str):
        raise ValueError(error)
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError(error) from None
    if moment.tzinfo != timezone.utc or moment.isoformat() != value:
        raise ValueError(error)
    return moment


def _epoch_cutoff_ms(moment: datetime) -> int:
    elapsed = moment - datetime(1970, 1, 1, tzinfo=timezone.utc)
    return (elapsed.days * 86400 + elapsed.seconds) * 1000 + elapsed.microseconds // 1000


def _validate_manifest(
    payload: object,
    epoch_id: str,
    expected_source_commit: str,
    *,
    expected_status: str,
) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("FALCON_PAPER_EPOCH_MANIFEST_INVALID")
    if (
        payload.get("version") != MANIFEST_VERSION
        or payload.get("epoch_id") != epoch_id
        or payload.get("status") != expected_status
        or payload.get("legacy_history_status") != "QUARANTINED_UNRECONCILED"
    ):
        raise ValueError("FALCON_PAPER_EPOCH_MANIFEST_INVALID")

    latch_digest = payload.get("legacy_latch_sha256")
    source_commit = payload.get("source_commit")
    if not isinstance(latch_digest, str) or not _SHA256.fullmatch(latch_digest):
        raise ValueError("FALCON_PAPER_EPOCH_MANIFEST_INVALID")
    if (
        not isinstance(source_commit, str)
        or not _GIT_SHA.fullmatch(source_commit)
        or source_commit != expected_source_commit
    ):
        raise ValueError("FALCON_PAPER_EPOCH_SOURCE_COMMIT_MISMATCH")
    fields = _PREPARED_FIELDS | {"activation"} if expected_status == "ACTIVE" else _PREPARED_FIELDS
    if set(payload) != fields:
        raise ValueError("FALCON_PAPER_EPOCH_MANIFEST_INVALID")
    prepared_at = _epoch_utc(payload["prepared_at_utc"], "FALCON_PAPER_EPOCH_MANIFEST_INVALID")
    if expected_status == "ACTIVE":
        activation = payload.get("activation")
        activated_at = activation.get("activated_at_utc") if isinstance(activation, dict) else None
        parsed_activated_at = _epoch_utc(
            activated_at, "FALCON_PAPER_EPOCH_ACTIVATION_RECEIPT_INVALID"
        )
        if (
            not isinstance(activation, dict)
            or set(activation) != _ACTIVATION_FIELDS
            or activation.get("version") != ACTIVATION_RECEIPT_VERSION
            or activation.get("epoch_id_confirmation") != epoch_id
            or activation.get("source_commit_confirmation") != source_commit
            or not isinstance(activation.get("pre_activation_manifest_sha256"), str)
            or not _SHA256.fullmatch(activation["pre_activation_manifest_sha256"])
            or isinstance(activation.get("signal_candle_cutoff_ms"), bool)
            or not isinstance(activation.get("signal_candle_cutoff_ms"), int)
            or activation.get("signal_candle_cutoff_ms") <= 0
            or activation.get("signal_candle_cutoff_ms")
            != payload.get("signal_candle_cutoff_ms")
            or _epoch_cutoff_ms(parsed_activated_at) != activation.get("signal_candle_cutoff_ms")
        ):
            raise ValueError("FALCON_PAPER_EPOCH_ACTIVATION_RECEIPT_INVALID")
        _validate_redis_namespace_audit(
            activation.get("redis_namespace_audit"), epoch_id,
            earliest=prepared_at, latest=parsed_activated_at,
        )
    signal_candle_cutoff_ms = payload.get("signal_candle_cutoff_ms")
    if (
        isinstance(signal_candle_cutoff_ms, bool)
        or not isinstance(signal_candle_cutoff_ms, int)
        or signal_candle_cutoff_ms <= 0
    ):
        raise ValueError("FALCON_PAPER_EPOCH_SIGNAL_CUTOFF_INVALID")
    return payload


def _validate_redis_namespace_audit(
    audit: object, epoch_id: str, *,
    earliest: datetime | None = None, latest: datetime | None = None,
) -> dict:
    """Validate the versioned, empty-namespace proof bound into activation."""
    if not isinstance(audit, dict) or set(audit) != {
        "version",
        "epoch_id",
        "key_prefix",
        "status",
        "key_count",
        "scan_calls",
        "projection_read",
        "completed_at_utc",
    }:
        raise ValueError("FALCON_PAPER_EPOCH_REDIS_NAMESPACE_AUDIT_INVALID")
    checked_at = _epoch_utc(
        audit["completed_at_utc"], "FALCON_PAPER_EPOCH_REDIS_NAMESPACE_AUDIT_INVALID"
    )
    key_count = audit.get("key_count")
    scan_calls = audit.get("scan_calls")
    if (
        audit.get("version") != REDIS_NAMESPACE_AUDIT_VERSION
        or audit.get("projection_read") != REDIS_PROJECTION_READ_PROOF
        or audit.get("epoch_id") != epoch_id
        or audit.get("key_prefix") != f"falcon:paper_epochs:{epoch_id}:"
        or audit.get("status") != "EMPTY"
        or isinstance(key_count, bool)
        or not isinstance(key_count, int)
        or key_count != 0
        or isinstance(scan_calls, bool)
        or not isinstance(scan_calls, int)
        or not 1 <= scan_calls <= REDIS_NAMESPACE_SCAN_MAX_CALLS
        or (earliest is not None and checked_at < earliest)
        or (latest is not None and checked_at > latest)
    ):
        raise ValueError("FALCON_PAPER_EPOCH_REDIS_NAMESPACE_AUDIT_INVALID")
    return audit


def falcon_paper_epoch_modes_are_paper(record: object) -> bool:
    """Require all explicitly declared mode fields to agree on PAPER."""
    if not isinstance(record, dict):
        return False
    metadata = record.get("metadata")
    containers = (record, metadata if isinstance(metadata, dict) else {})
    declared_modes = [
        str(value).strip().upper()
        for container in containers
        for field in ("mode", "execution_mode", "registry_mode")
        for value in (container.get(field),)
        if value is not None and str(value).strip()
    ]
    return bool(declared_modes) and all(mode == "PAPER" for mode in declared_modes)


PAPER_DISASTER_REASON = "PAPER_DISASTER_STOP"


def build_epoch_disaster_stop(position: dict) -> dict:
    """Fixed, zero-buffer PAPER backstop. This is not a venue order or ACK."""
    return {
        "version": "FALCON_PAPER_DISASTER_STOP_V1",
        "paper_epoch_id": position["paper_epoch_id"],
        "trade_id": position["trade_id"],
        "symbol": position["symbol"],
        "position_side": position["side"],
        "close_side": "SELL" if position["side"] == "LONG" else "BUY",
        "trigger_price": position["sl_initial"],
        "quantity": position["requested_qty"],
        "armed_at": position["opened_at"],
        "price_source": "PAPER_LIFECYCLE_SAMPLE",
        "exchange_order_sent": False,
    }


def epoch_disaster_stop_hit(position: dict, price: float) -> bool:
    """Only call with a validated epoch row and a finite positive price."""
    stop = position["simulated_disaster_stop"]
    trigger = stop["trigger_price"]
    return price <= trigger if stop["position_side"] == "LONG" else price >= trigger


def _epoch_protection_matches(position: dict) -> bool:
    if (
        position.get("source") != "PAPER_EXECUTOR_INTEGRATED_V2"
        or position.get("exchange_executor_called") is not False
        or position.get("real_exchange_order_id") is not None
        or any(
            not isinstance(position.get(key), str) or not position[key].strip()
            for key in ("paper_epoch_id", "trade_id", "symbol", "opened_at")
        )
    ):
        return False
    qty = position.get("requested_qty")
    try:
        if type(qty) not in (int, float) or qty <= 0 or not math.isfinite(qty):
            return False
    except OverflowError:
        return False
    stop = position.get("simulated_disaster_stop")
    expected = build_epoch_disaster_stop(position)
    if not isinstance(stop, dict) or stop.keys() != expected.keys() or any(
        type(stop[k]) is not type(v) or stop[k] != v for k, v in expected.items()
    ):
        return False
    status = position.get("status")
    if status == "OPEN":
        if position.get("close_reason") is not None or position.get("exit_price") is not None:
            return False
        sample = position.get("last_price")
        if sample is None:
            return True
    elif status == "CLOSED":
        sample = position.get("exit_price")
        if type(sample) is not type(position.get("last_price")) or sample != position.get("last_price"):
            return False
    else:
        return False
    try:
        if type(sample) not in (float, int) or sample <= 0 or not math.isfinite(sample):
            return False
    except OverflowError:
        return False
    return epoch_disaster_stop_hit(position, sample) == (
        status == "CLOSED" and position.get("close_reason") == PAPER_DISASTER_REASON
    )


def falcon_paper_epoch_stop_is_consistent(position: object) -> bool:
    """Check the persisted stop against the allowed PAPER lifecycle stages."""
    if not isinstance(position, dict):
        return False
    side = position.get("side")
    if side not in ("LONG", "SHORT"):
        return False
    entry, initial, current = (
        position.get(key) for key in ("entry", "sl_initial", "sl_current")
    )
    for value in (entry, initial, current):
        if type(value) not in (int, float) or value <= 0:
            return False
        try:
            if not math.isfinite(value):
                return False
        except OverflowError:
            return False
    if (initial >= entry if side == "LONG" else initial <= entry):
        return False
    if not _epoch_protection_matches(position):
        return False
    breakeven = position.get("breakeven", False)
    trailing = position.get("trailing_active", False)
    if type(breakeven) is not bool or type(trailing) is not bool:
        return False
    if not breakeven:
        return not trailing and current == initial
    if not trailing:
        return current == entry
    return current > entry if side == "LONG" else current < entry


def _validate_legacy_latch(root: Path, manifest: dict) -> None:
    latch_path = root / LEGACY_LATCH_FILENAME
    _assert_regular_path(
        latch_path, missing_error="FALCON_PAPER_EPOCH_LEGACY_LATCH_MISSING"
    )
    try:
        latch_text = read_paper_text(
            latch_path, encoding="utf-8", max_bytes=LEGACY_LATCH_MAX_BYTES
        )
        latch = epoch_json_loads(latch_text)
    except Exception as exc:
        raise ValueError("FALCON_PAPER_EPOCH_LEGACY_LATCH_INVALID") from exc
    if (
        not isinstance(latch, dict)
        or latch.get("version") != "FALCON_PAPER_PERSISTENCE_LATCH_V1"
        or latch.get("reconciliation_required") is not True
    ):
        raise ValueError("FALCON_PAPER_EPOCH_LEGACY_LATCH_INVALID")
    actual_digest = hashlib.sha256(latch_text.encode("utf-8")).hexdigest()
    if actual_digest != manifest.get("legacy_latch_sha256"):
        raise ValueError("FALCON_PAPER_EPOCH_LEGACY_LATCH_MISMATCH")


def _assert_regular_path(path: Path, *, missing_error: str) -> None:
    if path.is_symlink():
        raise OSError("FALCON_PAPER_EPOCH_SYMLINK_REJECTED")
    if not paper_data_mount_verified(path):
        raise OSError("PAPER_DATA_MOUNT_NOT_VERIFIED")
    if not paper_file_exists(path):
        raise FileNotFoundError(missing_error)
    verify_epoch_file_isolation(path)


def _verify_prepared_sibling(child: Path) -> None:
    """An unselected epoch must be unambiguously staged, never mid-activation."""
    path = child / MANIFEST_FILENAME
    review = "FALCON_PAPER_EPOCH_DIRECTORY_REVIEW_REQUIRED"
    try:
        _assert_regular_path(path, missing_error=review)
        manifest = epoch_json_loads(
            read_paper_text(path, encoding="utf-8", max_bytes=MANIFEST_MAX_BYTES), integers_only=True
        )
    except (OSError, ValueError, RecursionError) as exc:
        raise ValueError(review) from exc
    if not isinstance(manifest, dict):
        raise ValueError(review)
    if manifest.get("status") == "ACTIVE":
        raise ValueError("FALCON_PAPER_EPOCH_OTHER_ACTIVE_EPOCH_EXISTS")
    if not _SAFE_EPOCH_ID.fullmatch(child.name) or "activation" in manifest:
        raise ValueError(review)
    # A staged candidate may belong to another release; it confers no authority.
    try:
        _validate_manifest(
            manifest, child.name, manifest.get("source_commit"), expected_status="PREPARED"
        )
    except ValueError as exc:
        raise ValueError(review) from exc
    for name in (ACTIVATION_RECEIPT_FILENAME, ACTIVATION_ATTEMPT_FILENAME):
        try:
            (child / name).lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise ValueError("FALCON_PAPER_EPOCH_ACTIVATION_LOCKED_FOR_REVIEW") from exc
        raise ValueError("FALCON_PAPER_EPOCH_ACTIVATION_LOCKED_FOR_REVIEW")


def _verify_single_active_epoch(
    root: Path, target_epoch_id: str, *, allow_global_guard: bool = False
) -> None:
    """Check all siblings on activation and every ACTIVE load, even cache hits."""
    epochs_root = root / EPOCHS_DIRECTORY
    if epochs_root.is_symlink():
        raise ValueError("FALCON_PAPER_EPOCH_SYMLINK_REJECTED")
    try:
        with os.scandir(epochs_root) as entries:
            for entry in entries:
                if entry.name == GLOBAL_ACTIVATION_GUARD_FILENAME:
                    if allow_global_guard and entry.is_file(follow_symlinks=False):
                        continue
                    raise ValueError("FALCON_PAPER_EPOCH_ACTIVATION_LOCKED_FOR_REVIEW")
                if not entry.is_dir(follow_symlinks=False):
                    raise ValueError("FALCON_PAPER_EPOCH_DIRECTORY_REVIEW_REQUIRED")
                if entry.name != target_epoch_id:
                    _verify_prepared_sibling(Path(entry.path))
    except FileNotFoundError as exc:
        raise ValueError("FALCON_PAPER_EPOCH_DIRECTORY_MISSING") from exc
    except OSError as exc:
        raise ValueError("FALCON_PAPER_EPOCH_DIRECTORY_UNREADABLE") from exc


def _load_registry_module(epoch_id: str, registry_path: Path, module_path: Path) -> ModuleType:
    cache_key = (epoch_id, str(registry_path))
    with _MODULE_CACHE_LOCK:
        cached = _MODULE_CACHE.get(cache_key)
        if cached is not None:
            return cached

        module_name = "_falcon_paper_epoch_registry_" + re.sub(
            r"[^a-zA-Z0-9_]", "_", f"{epoch_id}_{abs(hash(str(registry_path)))}"
        )
        spec = importlib.util.spec_from_file_location(module_name, module_path)
        if spec is None or spec.loader is None:
            raise ImportError("FALCON_PAPER_EPOCH_REGISTRY_MODULE_UNAVAILABLE")
        module = importlib.util.module_from_spec(spec)
        # The alias receives its own Registry lock and storage globals. The
        # legacy path is set equal to the epoch path, so load_registry cannot
        # copy or migrate the central/legacy Registry into this epoch.
        module.DATA_DIR = str(registry_path.parent)
        module.TRADE_REGISTRY_FILE = str(registry_path)
        module.TRADE_REGISTRY_LEGACY_FILE = str(registry_path)
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
            # exec_module initializes the module globals from source; reapply
            # the isolated paths before any Registry API can run.
            module.DATA_DIR = str(registry_path.parent)
            module.TRADE_REGISTRY_FILE = str(registry_path)
            module.TRADE_REGISTRY_LEGACY_FILE = str(registry_path)
            snapshot = module.load_registry_read_only()
            if not isinstance(snapshot, dict):
                raise ValueError("FALCON_PAPER_EPOCH_REGISTRY_INVALID")
        except Exception:
            sys.modules.pop(module_name, None)
            raise
        _MODULE_CACHE[cache_key] = module
        return module


def _load_falcon_paper_epoch_registry(
    epoch_id: str,
    *,
    expected_source_commit: str,
    data_root: Path | str | None = None,
    require_empty_registry: bool = False,
    allow_activation_guarded_state: bool = False,
    expected_status: str,
) -> ModuleType:
    """Load an already-staged epoch Registry without creating storage.

    The manifest must explicitly quarantine the unreconciled legacy history,
    bind the epoch to the expected code commit, and be accompanied by an
    already-existing Registry file. Any missing file, malformed manifest,
    symlink or unverified storage mount fails closed. No legacy Registry
    fallback or automatic empty-file initialization is permitted here. Set
    ``require_empty_registry=True`` only while validating the initial staging
    state; normal runtime reloads must allow the Registry to contain trades
    written by this epoch.
    """
    if not isinstance(epoch_id, str) or not _SAFE_EPOCH_ID.fullmatch(epoch_id):
        raise ValueError("FALCON_PAPER_EPOCH_ID_INVALID")
    if not isinstance(expected_source_commit, str) or not _GIT_SHA.fullmatch(
        expected_source_commit
    ):
        raise ValueError("FALCON_PAPER_EPOCH_SOURCE_COMMIT_INVALID")

    root = Path(data_root) if data_root is not None else resolve_paper_data_dir(__file__)
    if root.is_symlink():
        raise OSError("FALCON_PAPER_EPOCH_SYMLINK_REJECTED")
    try:
        root = root.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise OSError("FALCON_PAPER_EPOCH_DATA_ROOT_UNAVAILABLE") from exc
    if not root.is_dir() or root.is_symlink() or not paper_data_mount_verified(root):
        raise OSError("PAPER_DATA_MOUNT_NOT_VERIFIED")

    epochs_root = root / EPOCHS_DIRECTORY
    epoch_dir = epochs_root / epoch_id
    if epochs_root.is_symlink() or epoch_dir.is_symlink():
        raise OSError("FALCON_PAPER_EPOCH_SYMLINK_REJECTED")
    try:
        resolved_epochs = epochs_root.resolve(strict=True)
        resolved_epoch = epoch_dir.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise FileNotFoundError("FALCON_PAPER_EPOCH_DIRECTORY_MISSING") from exc
    if resolved_epoch.parent != resolved_epochs or not resolved_epoch.is_dir():
        raise OSError("FALCON_PAPER_EPOCH_PATH_INVALID")

    manifest_path = resolved_epoch / MANIFEST_FILENAME
    registry_path = resolved_epoch / REGISTRY_FILENAME
    _assert_regular_path(
        manifest_path, missing_error="FALCON_PAPER_EPOCH_MANIFEST_MISSING"
    )
    _assert_regular_path(
        registry_path, missing_error="FALCON_PAPER_EPOCH_REGISTRY_MISSING"
    )
    # The Registry module can be cached. Recheck the durable bindings on
    # every reload, without creating missing ledgers or inspecting temp files.
    if expected_status == "ACTIVE":
        for name in (*EPOCH_STATE_FILES.values(), "paper_opening_receipt.json"):
            verify_epoch_file_isolation(resolved_epoch / name)

    try:
        manifest_text = read_paper_text(
            manifest_path, encoding="utf-8", max_bytes=MANIFEST_MAX_BYTES
        )
        manifest = epoch_json_loads(manifest_text, integers_only=True)
    except Exception as exc:
        raise ValueError("FALCON_PAPER_EPOCH_MANIFEST_INVALID") from exc
    _validate_manifest(
        manifest,
        epoch_id,
        expected_source_commit,
        expected_status=expected_status,
    )
    if expected_status == "ACTIVE":
        receipt_path = resolved_epoch / ACTIVATION_RECEIPT_FILENAME
        _assert_regular_path(
            receipt_path, missing_error="FALCON_PAPER_EPOCH_ACTIVATION_RECEIPT_MISSING"
        )
        try:
            receipt = epoch_json_loads(
                read_paper_text(
                    receipt_path, encoding="utf-8", max_bytes=MANIFEST_MAX_BYTES
                ), integers_only=True
            )
        except Exception as exc:
            raise ValueError("FALCON_PAPER_EPOCH_ACTIVATION_RECEIPT_INVALID") from exc
        activation = manifest["activation"]
        if (
            not isinstance(receipt, dict)
            or set(receipt) != _ACTIVATION_FIELDS | {"epoch_id", "source_commit", "legacy_latch_sha256"}
            or type(receipt.get("signal_candle_cutoff_ms")) is not int
            or receipt.get("version") != ACTIVATION_RECEIPT_VERSION
            or receipt.get("epoch_id") != epoch_id
            or receipt.get("source_commit") != expected_source_commit
            or receipt.get("legacy_latch_sha256") != manifest["legacy_latch_sha256"]
            or receipt.get("pre_activation_manifest_sha256")
            != activation.get("pre_activation_manifest_sha256")
            or receipt.get("activated_at_utc") != activation.get("activated_at_utc")
            or receipt.get("signal_candle_cutoff_ms")
            != activation.get("signal_candle_cutoff_ms")
            or receipt.get("redis_namespace_audit")
            != activation.get("redis_namespace_audit")
            or receipt.get("epoch_id_confirmation") != epoch_id
            or receipt.get("source_commit_confirmation") != expected_source_commit
        ):
            raise ValueError("FALCON_PAPER_EPOCH_ACTIVATION_RECEIPT_INVALID")
        _validate_redis_namespace_audit(
            receipt.get("redis_namespace_audit"), epoch_id
        )
        # A committed manifest and receipt alone do not prove activation reached
        # its final guarded post-check. Reject interrupted attempts and preserve
        # the runtime fail-closed until an operator reviews the durable artifacts.
        global_guard = root / EPOCHS_DIRECTORY / GLOBAL_ACTIVATION_GUARD_FILENAME
        guard_present = global_guard.exists() or global_guard.is_symlink()
        if allow_activation_guarded_state and not guard_present:
            raise ValueError("FALCON_PAPER_EPOCH_ACTIVATION_GUARD_MISSING")
        if guard_present:
            if not allow_activation_guarded_state:
                raise ValueError("FALCON_PAPER_EPOCH_ACTIVATION_REVIEW_REQUIRED")
            _assert_regular_path(
                global_guard,
                missing_error="FALCON_PAPER_EPOCH_ACTIVATION_GUARD_MISSING",
            )
            try:
                guard = epoch_json_loads(
                    read_paper_text(
                        global_guard, encoding="utf-8", max_bytes=MANIFEST_MAX_BYTES
                    ), integers_only=True
                )
            except Exception as exc:
                raise ValueError(
                    "FALCON_PAPER_EPOCH_ACTIVATION_GUARD_INVALID"
                ) from exc
            if (
                not isinstance(guard, dict)
                or set(guard) != {"version", "epoch_id", "source_commit", "status"}
                or guard.get("version") != ACTIVATION_RECEIPT_VERSION
                or guard.get("epoch_id") != epoch_id
                or guard.get("source_commit") != expected_source_commit
                or guard.get("status") != "ACTIVATION_IN_PROGRESS_REVIEW_IF_PRESENT"
            ):
                raise ValueError("FALCON_PAPER_EPOCH_ACTIVATION_REVIEW_REQUIRED")
        attempt_path = resolved_epoch / ACTIVATION_ATTEMPT_FILENAME
        _assert_regular_path(
            attempt_path,
            missing_error="FALCON_PAPER_EPOCH_ACTIVATION_ATTEMPT_MISSING",
        )
        try:
            attempt = epoch_json_loads(
                read_paper_text(
                    attempt_path, encoding="utf-8", max_bytes=MANIFEST_MAX_BYTES
                ), integers_only=True
            )
        except Exception as exc:
            raise ValueError(
                "FALCON_PAPER_EPOCH_ACTIVATION_ATTEMPT_INVALID"
            ) from exc
        if (
            not isinstance(attempt, dict)
            or set(attempt) != {
                "version", "epoch_id", "source_commit", "status", "pre_activation_manifest_sha256"
            }
            or attempt.get("version") != ACTIVATION_RECEIPT_VERSION
            or attempt.get("epoch_id") != epoch_id
            or attempt.get("source_commit") != expected_source_commit
            or attempt.get("status") != "ACTIVE"
            or attempt.get("pre_activation_manifest_sha256")
            != activation.get("pre_activation_manifest_sha256")
        ):
            raise ValueError("FALCON_PAPER_EPOCH_ACTIVATION_REVIEW_REQUIRED")
        _verify_single_active_epoch(
            root, epoch_id, allow_global_guard=allow_activation_guarded_state
        )
    _validate_legacy_latch(root, manifest)

    module_path = Path(__file__).resolve().with_name(REGISTRY_MODULE_FILENAME)
    if module_path.is_symlink() or not module_path.is_file():
        raise ImportError("FALCON_PAPER_EPOCH_REGISTRY_MODULE_UNAVAILABLE")
    module = _load_registry_module(epoch_id, registry_path, module_path)
    module.FALCON_PAPER_EPOCH_SIGNAL_CANDLE_CUTOFF_MS = manifest[
        "signal_candle_cutoff_ms"
    ]
    module.FALCON_PAPER_EPOCH_SOURCE_COMMIT = manifest["source_commit"]
    module.FALCON_PAPER_EPOCH_LEGACY_LATCH_SHA256 = manifest[
        "legacy_latch_sha256"
    ]
    module.FALCON_PAPER_EPOCH_LEGACY_HISTORY_STATUS = manifest[
        "legacy_history_status"
    ]
    if require_empty_registry:
        # The ordinary loader normalizes missing fields and legacy collections.
        # Neither is evidence that the staged ledger was explicitly empty.
        try:
            snapshot = epoch_json_loads(
                read_paper_text(registry_path, encoding="utf-8", max_bytes=MANIFEST_MAX_BYTES)
            )
        except Exception as exc:
            raise ValueError("FALCON_PAPER_EPOCH_REGISTRY_INVALID") from exc
        if (
            not isinstance(snapshot, dict)
            or set(snapshot) != {"ok", "version", "updated_at", "open_trades", "closed_trades"}
            or snapshot.get("open_trades") != {}
            or snapshot.get("closed_trades") != []
            or snapshot.get("ok") is not True
            or snapshot.get("version") != module.VERSION
            or _epoch_utc(snapshot["updated_at"], "FALCON_PAPER_EPOCH_REGISTRY_INVALID")
            > _epoch_utc(manifest["prepared_at_utc"], "FALCON_PAPER_EPOCH_MANIFEST_INVALID")
        ):
            raise ValueError("FALCON_PAPER_EPOCH_REGISTRY_NOT_EMPTY")
    return module


def load_prepared_falcon_paper_epoch_registry(
    epoch_id: str,
    *,
    expected_source_commit: str,
    data_root: Path | str | None = None,
    require_empty_registry: bool = False,
) -> ModuleType:
    """Load a staged, non-active epoch for local validation only."""
    return _load_falcon_paper_epoch_registry(
        epoch_id,
        expected_source_commit=expected_source_commit,
        data_root=data_root,
        require_empty_registry=require_empty_registry,
        expected_status="PREPARED",
    )


@dataclass(frozen=True)
class FalconPaperEpochContext:
    """Validated active epoch paths and its isolated Registry module.

    Constructing a context never creates files or changes the legacy latch.
    Callers remain responsible for validating every state reader and writer.
    """

    epoch_id: str
    epoch_dir: Path
    registry: ModuleType
    signal_candle_cutoff_ms: int
    source_commit: str
    legacy_latch_sha256: str
    legacy_history_status: str

    def state_path(self, name: str) -> Path:
        filename = EPOCH_STATE_FILES.get(name)
        if filename is None:
            raise ValueError("FALCON_PAPER_EPOCH_STATE_NAME_INVALID")
        return self.epoch_dir / filename

    def redis_key(self, legacy_key: str) -> str:
        suffix = EPOCH_REDIS_KEYS.get(legacy_key)
        if suffix is None:
            raise ValueError("FALCON_PAPER_EPOCH_REDIS_KEY_NOT_ISOLATABLE")
        return f"falcon:paper_epochs:{self.epoch_id}:{suffix}"


def load_active_falcon_paper_epoch_context(
    epoch_id: str,
    *,
    expected_source_commit: str,
    data_root: Path | str | None = None,
    require_empty_registry: bool = False,
    _allow_activation_guarded_state: bool = False,
) -> FalconPaperEpochContext:
    """Load an explicitly ACTIVE epoch; PREPARED epochs remain unusable."""
    if not render_source_commit_matches(expected_source_commit):
        raise ValueError("FALCON_PAPER_EPOCH_RUNTIME_SOURCE_COMMIT_MISMATCH")
    registry = _load_falcon_paper_epoch_registry(
        epoch_id,
        expected_source_commit=expected_source_commit,
        data_root=data_root,
        require_empty_registry=require_empty_registry,
        allow_activation_guarded_state=_allow_activation_guarded_state,
        expected_status="ACTIVE",
    )
    root = Path(data_root) if data_root is not None else resolve_paper_data_dir(__file__)
    epoch_dir = (root.resolve(strict=True) / EPOCHS_DIRECTORY / epoch_id).resolve(
        strict=True
    )
    return FalconPaperEpochContext(
        epoch_id=epoch_id,
        epoch_dir=epoch_dir,
        registry=registry,
        signal_candle_cutoff_ms=int(
            registry.FALCON_PAPER_EPOCH_SIGNAL_CANDLE_CUTOFF_MS
        ),
        source_commit=str(registry.FALCON_PAPER_EPOCH_SOURCE_COMMIT),
        legacy_latch_sha256=str(
            registry.FALCON_PAPER_EPOCH_LEGACY_LATCH_SHA256
        ),
        legacy_history_status=str(
            registry.FALCON_PAPER_EPOCH_LEGACY_HISTORY_STATUS
        ),
    )


def load_configured_active_falcon_paper_epoch_context(
    *, data_root: Path | str | None = None
) -> FalconPaperEpochContext | None:
    """Resolve an explicitly configured PAPER epoch without changing mode.

    Only a legacy-only data root permits an unconfigured runtime. Partial
    configuration, an invalid/absent ACTIVE manifest, or any LIVE-capable
    mode/flag fails closed. The returned context does not itself establish
    end-to-end routing; callers must integrate every reader and writer.
    """
    epoch_id = os.environ.get(EPOCH_ID_ENV)
    source_commit = os.environ.get(EPOCH_SOURCE_COMMIT_ENV)
    if not epoch_id and not source_commit:
        if falcon_paper_epoch_isolation_required(data_root=data_root):
            raise ValueError("FALCON_PAPER_EPOCH_SELECTORS_REQUIRED")
        return None
    if not epoch_id or not source_commit:
        raise ValueError("FALCON_PAPER_EPOCH_CONFIGURATION_INCOMPLETE")

    validate_falcon_paper_epoch_environment(
        epoch_id=epoch_id, source_commit=source_commit, data_root=data_root
    )
    return load_active_falcon_paper_epoch_context(
        epoch_id,
        expected_source_commit=source_commit,
        data_root=data_root,
    )


def validate_falcon_paper_epoch_environment(
    *, epoch_id: str, source_commit: str, data_root: Path | str | None
) -> None:
    """Activation and cold start must agree before granting any authority."""
    if (
        not _SAFE_EPOCH_ID.fullmatch(epoch_id)
        or not _GIT_SHA.fullmatch(source_commit)
        or os.environ.get(EPOCH_ID_ENV) != epoch_id
        or os.environ.get(EPOCH_SOURCE_COMMIT_ENV) != source_commit
    ):
        raise ValueError("FALCON_PAPER_EPOCH_SELECTOR_MISMATCH")
    if not render_source_commit_matches(source_commit):
        raise ValueError("FALCON_PAPER_EPOCH_RUNTIME_SOURCE_COMMIT_MISMATCH")
    if os.environ.get("RENDER", "").strip().lower() == "true":
        runtime_root = resolve_paper_data_dir(__file__)
        if runtime_root != Path("/data") or (
            data_root is not None and Path(data_root) != runtime_root
        ):
            raise ValueError("FALCON_PAPER_EPOCH_RUNTIME_DATA_ROOT_MISMATCH")
    falcon_mode = os.environ.get("FALCON_MODE", "").strip().upper()
    if falcon_mode != "PAPER":
        raise ValueError("FALCON_PAPER_EPOCH_REQUIRES_PAPER_MODE")
    # Use exactly the parser in paper_executor_integrated.PAPER_EXECUTION_ENABLED.
    if os.environ.get("CENTRAL_PAPER_EXECUTION_ENABLED", "").lower() != "true":
        raise ValueError("FALCON_PAPER_EPOCH_REQUIRES_PAPER_EXECUTION")
    if os.environ.get("BROKER_DRY_RUN", "").strip().lower() not in _TRUE_ENV_VALUES:
        raise ValueError("FALCON_PAPER_EPOCH_REQUIRES_BROKER_DRY_RUN")
    for variable in (
        "ENABLE_REAL_TRADING",
        "CENTRAL_REAL_EXECUTION_ENABLED",
        "CENTRAL_REAL_PILOT_ENABLED",
    ):
        raw_value = os.environ.get(variable)
        if raw_value is None:
            raise ValueError("FALCON_PAPER_EPOCH_REAL_CAPABILITY_SETTING_INVALID")
        normalized_value = raw_value.strip().lower()
        if normalized_value in _TRUE_ENV_VALUES:
            raise ValueError("FALCON_PAPER_EPOCH_REJECTS_LIVE_CAPABILITY")
        if normalized_value not in _FALSE_ENV_VALUES:
            raise ValueError("FALCON_PAPER_EPOCH_REAL_CAPABILITY_SETTING_INVALID")


__all__ = [
    "validate_falcon_paper_epoch_environment",
    "falcon_paper_epoch_isolation_required",
    "falcon_paper_epoch_modes_are_paper",
    "falcon_paper_epoch_stop_is_consistent",
    "MANIFEST_FILENAME",
    "MANIFEST_VERSION",
    "PERSISTENCE_LATCH_VERSION",
    "LEGACY_LATCH_FILENAME",
    "REGISTRY_FILENAME",
    "FalconPaperEpochContext",
    "load_active_falcon_paper_epoch_context",
    "load_configured_active_falcon_paper_epoch_context",
    "load_prepared_falcon_paper_epoch_registry",
]
