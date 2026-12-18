"""Explicit, fail-closed promotion of a validated PAPER epoch.

The default operation is read-only. Applying activation writes a versioned
receipt first and changes only the epoch manifest as the final commit marker.
The legacy reconciliation latch and all trade/state ledgers remain untouched.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from typing import Any

from falcon_paper_epoch_registry import (
    ACTIVATION_ATTEMPT_FILENAME,
    ACTIVATION_RECEIPT_FILENAME,
    ACTIVATION_RECEIPT_VERSION,
    EPOCHS_DIRECTORY,
    EPOCH_STATE_FILES,
    GLOBAL_ACTIVATION_GUARD_FILENAME,
    LEGACY_LATCH_FILENAME,
    MANIFEST_FILENAME,
    MANIFEST_MAX_BYTES,
    MANIFEST_VERSION,
    PERSISTENCE_LATCH_VERSION,
    REDIS_NAMESPACE_AUDIT_VERSION,
    REDIS_NAMESPACE_SCAN_MAX_CALLS,
    REDIS_PROJECTION_READ_PROOF,
    REGISTRY_FILENAME,
    _assert_regular_path,
    _epoch_cutoff_ms,
    _epoch_utc,
    _validate_redis_namespace_audit,
    _verify_single_active_epoch as _verify_epoch_directory,
    epoch_json_loads,
    load_active_falcon_paper_epoch_context,
    load_prepared_falcon_paper_epoch_registry,
    parse_epoch_admin_args,
    prepared_epoch_sha256,
    validate_falcon_paper_epoch_environment,
)
from paper_state_storage import (
    _open_parent_under_root,
    falcon_epoch_admin_lock,
    paper_data_mount_verified,
    paper_file_exists,
    read_paper_text,
    write_json_atomically,
)
from redis_bandwidth import install_redis_get_timeout, read_falcon_epoch_projection, read_falcon_epoch_scan_page


_SAFE_EPOCH_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{2,63}$")
_GIT_SHA = re.compile(r"^[0-9a-f]{40}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_ACTIVATION_ATTEMPT_FILENAME = ACTIVATION_ATTEMPT_FILENAME
_GLOBAL_ACTIVATION_GUARD_FILENAME = GLOBAL_ACTIVATION_GUARD_FILENAME


class EpochActivationError(RuntimeError):
    """Sanitized activation failure without state contents or credentials."""


def _redis_client_from_env():
    url = os.environ.get("UPSTASH_REDIS_REST_URL", "").strip()
    token = os.environ.get("UPSTASH_REDIS_REST_TOKEN", "").strip()
    if not url or not token:
        raise EpochActivationError("FALCON_PAPER_EPOCH_REDIS_AUDIT_UNAVAILABLE")
    try:
        from upstash_redis import Redis

        client = Redis(
            url=url,
            token=token,
            rest_retries=0,
            allow_telemetry=False,
        )
        install_redis_get_timeout(client, timeout_seconds=7.5)
        return client
    except Exception as exc:
        raise EpochActivationError(
            "FALCON_PAPER_EPOCH_REDIS_AUDIT_UNAVAILABLE"
        ) from exc


def _audit_empty_epoch_redis_namespace(epoch_id: str) -> dict[str, Any]:
    """Bounded SCAN plus the runtime's read-only probe; no writes or fallback."""
    prefix = f"falcon:paper_epochs:{epoch_id}:"
    client = None
    try:
        client = _redis_client_from_env()
        scan = getattr(client, "scan", None)
        if not callable(scan):
            raise EpochActivationError("FALCON_PAPER_EPOCH_REDIS_SCAN_UNSUPPORTED")
        cursor = 0
        seen_cursors = set()
        scan_calls = 0
        while scan_calls < REDIS_NAMESPACE_SCAN_MAX_CALLS:
            if cursor in seen_cursors:
                raise EpochActivationError("FALCON_PAPER_EPOCH_REDIS_SCAN_INCOMPLETE")
            seen_cursors.add(cursor)
            response = read_falcon_epoch_scan_page(client, epoch_id, cursor)
            if not isinstance(response, (tuple, list)) or len(response) != 2:
                raise EpochActivationError("FALCON_PAPER_EPOCH_REDIS_SCAN_INVALID")
            next_cursor, keys = response
            if (
                isinstance(next_cursor, bool)
                or not isinstance(next_cursor, int)
                or not 0 <= next_cursor < (1 << 64)
                or not isinstance(keys, (tuple, list))
            ):
                raise EpochActivationError("FALCON_PAPER_EPOCH_REDIS_SCAN_INVALID")
            scan_calls += 1
            for key in keys:
                if not isinstance(key, str) or not key.startswith(prefix):
                    raise EpochActivationError(
                        "FALCON_PAPER_EPOCH_REDIS_SCAN_INVALID"
                    )
                raise EpochActivationError(
                    "FALCON_PAPER_EPOCH_REDIS_NAMESPACE_NOT_EMPTY"
                )
            if next_cursor == 0:
                break
            if next_cursor in seen_cursors:
                raise EpochActivationError("FALCON_PAPER_EPOCH_REDIS_SCAN_INCOMPLETE")
            cursor = next_cursor
        else:
            raise EpochActivationError("FALCON_PAPER_EPOCH_REDIS_SCAN_INCOMPLETE")
        try:
            pair = read_falcon_epoch_projection(client, epoch_id, caller=__name__)
        except Exception:
            raise EpochActivationError("FALCON_PAPER_EPOCH_REDIS_PROJECTION_UNAVAILABLE") from None
        if pair != ("", ""):
            raise EpochActivationError("FALCON_PAPER_EPOCH_REDIS_PROJECTION_NOT_EMPTY")
        audit = {
            "version": REDIS_NAMESPACE_AUDIT_VERSION,
            "epoch_id": epoch_id,
            "key_prefix": prefix,
            "status": "EMPTY",
            "key_count": 0,
            "scan_calls": scan_calls,
            "projection_read": REDIS_PROJECTION_READ_PROOF,
            "completed_at_utc": datetime.now(timezone.utc).isoformat(),
        }
        return _validate_redis_namespace_audit(audit, epoch_id)
    except EpochActivationError:
        raise
    except Exception:
        raise EpochActivationError("FALCON_PAPER_EPOCH_REDIS_AUDIT_FAILED") from None
    finally:
        close = getattr(client, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                raise EpochActivationError("FALCON_PAPER_EPOCH_REDIS_CLOSE_FAILED") from None


def _strict_json(path: Path, *, max_bytes: int = 2 * 1024 * 1024) -> Any:
    if path.is_symlink() or not paper_data_mount_verified(path):
        raise EpochActivationError("FALCON_PAPER_EPOCH_PATH_UNVERIFIED")
    if not paper_file_exists(path):
        raise EpochActivationError("FALCON_PAPER_EPOCH_STATE_FILE_MISSING")
    try:
        return epoch_json_loads(read_paper_text(path, encoding="utf-8", max_bytes=max_bytes),
                                integers_only=True)
    except Exception as exc:
        raise EpochActivationError("FALCON_PAPER_EPOCH_STATE_FILE_INVALID") from exc


def _create_exclusive_json(path: Path, root: Path, payload: dict[str, Any]) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    parent_fd = -1
    root_fd = -1
    try:
        if os.name == "nt":
            fd = os.open(path, flags, 0o600)
        else:
            parent_fd, name, root_fd, _device, _mount_id = _open_parent_under_root(
                path,
                root,
                create_parent=False,
                require_mount=root == Path("/data"),
            )
            fd = os.open(
                name,
                flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
                0o600,
                dir_fd=parent_fd,
            )
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, sort_keys=True, separators=(",", ":")))
            handle.flush()
            os.fsync(handle.fileno())
        if parent_fd >= 0:
            os.fsync(parent_fd)
    except FileExistsError as exc:
        raise EpochActivationError("FALCON_PAPER_EPOCH_ACTIVATION_ALREADY_STARTED") from exc
    except EpochActivationError:
        raise
    except Exception as exc:
        raise EpochActivationError("FALCON_PAPER_EPOCH_ACTIVATION_ARTIFACT_WRITE_FAILED") from exc
    finally:
        if parent_fd >= 0:
            os.close(parent_fd)
        if root_fd >= 0:
            os.close(root_fd)


def _unlink_regular_under_root(path: Path, root: Path) -> None:
    if os.name == "nt":
        if path.is_symlink() or not path.is_file():
            raise OSError("FALCON_PAPER_EPOCH_GUARD_INVALID")
        path.unlink()
        return
    parent_fd = -1
    root_fd = -1
    try:
        parent_fd, name, root_fd, _device, _mount_id = _open_parent_under_root(
            path,
            root,
            create_parent=False,
            require_mount=root == Path("/data"),
        )
        metadata = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if not stat.S_ISREG(metadata.st_mode):
            raise OSError("FALCON_PAPER_EPOCH_GUARD_INVALID")
        os.unlink(name, dir_fd=parent_fd)
        os.fsync(parent_fd)
    finally:
        if parent_fd >= 0:
            os.close(parent_fd)
        if root_fd >= 0:
            os.close(root_fd)


def _validate_paper_environment(
    *, epoch_id: str, source_commit: str, data_root: Path | str
) -> None:
    try:
        validate_falcon_paper_epoch_environment(
            epoch_id=epoch_id, source_commit=source_commit, data_root=data_root
        )
    except ValueError as exc:
        raise EpochActivationError(str(exc)) from exc


def _resolve_root(data_root: Path | str) -> Path:
    root = Path(data_root)
    if root.is_symlink():
        raise EpochActivationError("FALCON_PAPER_EPOCH_SYMLINK_REJECTED")
    try:
        root = root.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise EpochActivationError("FALCON_PAPER_EPOCH_DATA_ROOT_UNAVAILABLE") from exc
    if not root.is_dir() or not paper_data_mount_verified(root):
        raise EpochActivationError("PAPER_DATA_MOUNT_NOT_VERIFIED")
    if (
        os.environ.get("RENDER", "").strip().lower() == "true"
        and root != Path("/data")
    ):
        raise EpochActivationError("RENDER_DATA_ROOT_MUST_BE_PERSISTENT_MOUNT")
    return root


def _verify_single_active_epoch(
    root: Path, target_epoch_id: str, *, allow_global_guard: bool = False
) -> None:
    try:
        _verify_epoch_directory(root, target_epoch_id, allow_global_guard=allow_global_guard)
    except ValueError as exc:
        raise EpochActivationError(str(exc)) from exc


def _check_initial_inventory(epoch_dir: Path, *, attempt: bool, receipt: bool) -> None:
    """Only for an empty epoch before handoff, never for a running ledger."""
    names = {MANIFEST_FILENAME, REGISTRY_FILENAME, *EPOCH_STATE_FILES.values()}
    if attempt:
        names.add(ACTIVATION_ATTEMPT_FILENAME)
    if receipt:
        names.add(ACTIVATION_RECEIPT_FILENAME)
    root = epoch_dir.parent.parent
    parent_fd = root_fd = -1
    error = "FALCON_PAPER_EPOCH_INVENTORY_INVALID"
    try:
        if os.name != "nt":
            parent_fd, _, root_fd, _, _ = _open_parent_under_root(
                epoch_dir / MANIFEST_FILENAME, root, require_mount=root == Path("/data")
            )
        with os.scandir(parent_fd if parent_fd >= 0 else epoch_dir) as entries:
            for entry in entries:
                if entry.name not in names:
                    raise EpochActivationError(error)
                info = entry.stat(follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise EpochActivationError(error)
                names.remove(entry.name)
        if names:
            raise EpochActivationError(error)
    except OSError:
        raise EpochActivationError(error) from None
    finally:
        if parent_fd >= 0:
            os.close(parent_fd)
        if root_fd >= 0:
            os.close(root_fd)


def _check_prepared_snapshot(
    epoch_dir: Path, manifest_text: str, expected: str | None = None
) -> str:
    """Recheck exact empty ledgers, keeping the original manifest across promotion."""
    documents = {MANIFEST_FILENAME: manifest_text}
    try:
        for name in (REGISTRY_FILENAME, *EPOCH_STATE_FILES.values()):
            documents[name] = read_paper_text(epoch_dir / name, max_bytes=MANIFEST_MAX_BYTES)
    except (OSError, UnicodeError) as exc:
        raise EpochActivationError("FALCON_PAPER_EPOCH_PREPARED_SNAPSHOT_UNAVAILABLE") from exc
    current = prepared_epoch_sha256(documents)
    if expected is not None and current != expected:
        raise EpochActivationError("FALCON_PAPER_EPOCH_PREPARED_SNAPSHOT_CHANGED")
    return current


def _validate_epoch_state(
    root: Path,
    epoch_id: str,
    source_commit: str,
    *,
    allow_activation_lock: bool = False,
    expected_receipt: dict | None = None,
    expected_manifest_digest: str | None = None,
    expected_prepared_sha256: str | None = None,
) -> tuple[Path, str, dict, str]:
    epoch_dir = root / EPOCHS_DIRECTORY / epoch_id
    if epoch_dir.is_symlink() or not epoch_dir.is_dir():
        raise EpochActivationError("FALCON_PAPER_EPOCH_DIRECTORY_MISSING")
    try:
        resolved_epoch = epoch_dir.resolve(strict=True)
        if resolved_epoch.parent != (root / EPOCHS_DIRECTORY).resolve(strict=True):
            raise EpochActivationError("FALCON_PAPER_EPOCH_PATH_INVALID")
    except (OSError, RuntimeError) as exc:
        raise EpochActivationError("FALCON_PAPER_EPOCH_PATH_INVALID") from exc

    manifest_path = resolved_epoch / MANIFEST_FILENAME
    if manifest_path.is_symlink() or not paper_data_mount_verified(manifest_path):
        raise EpochActivationError("FALCON_PAPER_EPOCH_MANIFEST_UNAVAILABLE")
    receipt_path = resolved_epoch / ACTIVATION_RECEIPT_FILENAME
    attempt_path = resolved_epoch / _ACTIVATION_ATTEMPT_FILENAME
    _check_initial_inventory(resolved_epoch, attempt=attempt_path.exists(), receipt=receipt_path.exists())
    try:
        manifest_text = read_paper_text(
            manifest_path, encoding="utf-8", max_bytes=16 * 1024
        )
        manifest = epoch_json_loads(manifest_text, integers_only=True)
    except Exception as exc:
        raise EpochActivationError("FALCON_PAPER_EPOCH_MANIFEST_INVALID") from exc
    if (
        not isinstance(manifest, dict)
        or manifest.get("version") != MANIFEST_VERSION
        or manifest.get("epoch_id") != epoch_id
        or manifest.get("status") != "PREPARED"
        or manifest.get("source_commit") != source_commit
        or manifest.get("legacy_history_status") != "QUARANTINED_UNRECONCILED"
    ):
        raise EpochActivationError("FALCON_PAPER_EPOCH_MANIFEST_INVALID")
    if (
        expected_manifest_digest is not None
        and hashlib.sha256(manifest_text.encode("utf-8")).hexdigest() != expected_manifest_digest
    ):
        raise EpochActivationError("FALCON_PAPER_EPOCH_MANIFEST_CHANGED_SINCE_PREFLIGHT")

    legacy_latch_path = root / LEGACY_LATCH_FILENAME
    try:
        legacy_latch_text = read_paper_text(
            legacy_latch_path, encoding="utf-8", max_bytes=16 * 1024
        )
    except Exception as exc:
        raise EpochActivationError(
            "FALCON_PAPER_EPOCH_LEGACY_LATCH_UNAVAILABLE"
        ) from exc
    if hashlib.sha256(legacy_latch_text.encode("utf-8")).hexdigest() != manifest.get(
        "legacy_latch_sha256"
    ):
        raise EpochActivationError("FALCON_PAPER_EPOCH_LEGACY_LATCH_MISMATCH")

    load_prepared_falcon_paper_epoch_registry(
        epoch_id,
        expected_source_commit=source_commit,
        data_root=root,
        require_empty_registry=True,
    )
    _validate_empty_ledgers(resolved_epoch, epoch_id, source_commit, manifest)
    if expected_receipt is not None:
        _verify_activation_record(receipt_path, expected_receipt)
    elif receipt_path.exists() or receipt_path.is_symlink():
        raise EpochActivationError("FALCON_PAPER_EPOCH_ACTIVATION_ALREADY_STARTED")
    if attempt_path.is_symlink() or (attempt_path.exists() and not allow_activation_lock):
        raise EpochActivationError("FALCON_PAPER_EPOCH_ACTIVATION_ALREADY_STARTED")
    _check_initial_inventory(resolved_epoch, attempt=allow_activation_lock, receipt=expected_receipt is not None)
    prepared_sha256 = _check_prepared_snapshot(resolved_epoch, manifest_text, expected_prepared_sha256)
    return resolved_epoch, manifest_text, manifest, prepared_sha256


def _verify_activation_record(path: Path, expected: dict) -> None:
    actual = _strict_json(path, max_bytes=16 * 1024)
    if json.dumps(actual, sort_keys=True) != json.dumps(expected, sort_keys=True):
        raise EpochActivationError("FALCON_PAPER_EPOCH_ACTIVATION_RECORD_CHANGED")


def _validate_empty_ledgers(
    resolved_epoch: Path, epoch_id: str, source_commit: str, manifest: dict
) -> None:
    for key in ("paper_positions", "paper_seen", "outcome_stats", "reconciliation_latch"):
        path = resolved_epoch / EPOCH_STATE_FILES[key]
        state = _strict_json(path)
        if key == "paper_positions" and state != []:
            raise EpochActivationError("FALCON_PAPER_EPOCH_POSITIONS_NOT_EMPTY")
        if key == "paper_seen" and state != {}:
            raise EpochActivationError("FALCON_PAPER_EPOCH_SEEN_NOT_EMPTY")
        if key == "outcome_stats" and (
            not isinstance(state, dict)
            or set(state) != {"falcon_paper_epoch_id", "by_bot", "evaluated_trade_ids",
                              "evaluated_closed_execution_keys", "evaluated_closed_executions"}
            or state.get("falcon_paper_epoch_id") != epoch_id
            or state.get("by_bot") != {}
            or state.get("evaluated_trade_ids") != []
            or state.get("evaluated_closed_execution_keys") != []
            or state.get("evaluated_closed_executions") != []
        ):
            raise EpochActivationError("FALCON_PAPER_EPOCH_OUTCOME_STATS_NOT_EMPTY")
        if key == "reconciliation_latch" and (
            not isinstance(state, dict)
            or set(state) != {"version", "paper_epoch_id", "reconciliation_required",
                              "legacy_history_status", "legacy_latch_sha256", "source_commit"}
            or state.get("version") != PERSISTENCE_LATCH_VERSION
            or state.get("paper_epoch_id") != epoch_id
            or state.get("reconciliation_required") is not False
            or state.get("legacy_history_status") != "QUARANTINED_UNRECONCILED"
            or state.get("legacy_latch_sha256")
            != manifest.get("legacy_latch_sha256")
            or state.get("source_commit") != source_commit
        ):
            raise EpochActivationError("FALCON_PAPER_EPOCH_LATCH_INVALID")

    for key in ("paper_log", "lifecycle_log", "outcome_log"):
        path = resolved_epoch / EPOCH_STATE_FILES[key]
        _assert_regular_path(
            path, missing_error="FALCON_PAPER_EPOCH_STATE_FILE_MISSING"
        )
        try:
            if path.stat().st_size != 0:
                raise EpochActivationError("FALCON_PAPER_EPOCH_LOG_NOT_EMPTY")
        except OSError as exc:
            raise EpochActivationError("FALCON_PAPER_EPOCH_STATE_FILE_UNAVAILABLE") from exc


def _check_audit_clock(audit: dict, epoch_id: str, *, earliest=None, latest=None) -> None:
    try:
        _validate_redis_namespace_audit(audit, epoch_id, earliest=earliest, latest=latest)
    except ValueError:
        raise EpochActivationError("FALCON_PAPER_EPOCH_REDIS_NAMESPACE_AUDIT_INVALID") from None


def _audit_and_recheck_prepared(
    root: Path, epoch_id: str, source_commit: str, manifest_text: str, *, guarded: bool,
    prepared_sha256: str,
) -> dict:
    """Redis I/O can outlive the snapshot. Never certify the pre-I/O view alone."""
    audit = _audit_empty_epoch_redis_namespace(epoch_id)
    _validate_paper_environment(epoch_id=epoch_id, source_commit=source_commit, data_root=root)
    _verify_single_active_epoch(root, epoch_id, allow_global_guard=guarded)
    _, current_text, manifest, _ = _validate_epoch_state(
        root, epoch_id, source_commit, allow_activation_lock=guarded,
        expected_prepared_sha256=prepared_sha256,
    )
    if current_text != manifest_text:
        raise EpochActivationError("FALCON_PAPER_EPOCH_MANIFEST_CHANGED_SINCE_PREFLIGHT")
    prepared_at = _epoch_utc(manifest["prepared_at_utc"], "FALCON_PAPER_EPOCH_MANIFEST_INVALID")
    _check_audit_clock(audit, epoch_id, earliest=prepared_at)
    return audit


def inspect_falcon_paper_epoch_activation(
    *, data_root: Path | str, epoch_id: str, source_commit: str,
    expected_prepared_sha256: str | None = None,
) -> dict[str, Any]:
    """Read-only preflight; reports no readiness unless all invariants hold."""
    if not isinstance(epoch_id, str) or not _SAFE_EPOCH_ID.fullmatch(epoch_id):
        raise EpochActivationError("FALCON_PAPER_EPOCH_ID_INVALID")
    if not isinstance(source_commit, str) or not _GIT_SHA.fullmatch(source_commit):
        raise EpochActivationError("FALCON_PAPER_EPOCH_SOURCE_COMMIT_INVALID")
    _validate_paper_environment(epoch_id=epoch_id, source_commit=source_commit, data_root=data_root)
    root = _resolve_root(data_root)
    _verify_single_active_epoch(root, epoch_id)
    _, manifest_text, manifest, prepared_sha256 = _validate_epoch_state(
        root, epoch_id, source_commit, expected_prepared_sha256=expected_prepared_sha256
    )
    latch_path = root / LEGACY_LATCH_FILENAME
    latch_text = read_paper_text(latch_path, encoding="utf-8", max_bytes=16 * 1024)
    latch_digest = hashlib.sha256(latch_text.encode("utf-8")).hexdigest()
    if latch_digest != manifest.get("legacy_latch_sha256"):
        raise EpochActivationError("FALCON_PAPER_EPOCH_LEGACY_LATCH_MISMATCH")
    redis_namespace_audit = _audit_and_recheck_prepared(
        root, epoch_id, source_commit, manifest_text, guarded=False, prepared_sha256=prepared_sha256
    )
    return {
        "ok": True,
        "status": "FALCON_PAPER_EPOCH_ACTIVATION_PREFLIGHT_OK",
        "prepared_sha256": prepared_sha256,
        "epoch_id": epoch_id,
        "source_commit": source_commit,
        "legacy_history_status": "QUARANTINED_UNRECONCILED",
        "legacy_latch_sha256": latch_digest,
        "pre_activation_manifest_sha256": hashlib.sha256(
            manifest_text.encode("utf-8")
        ).hexdigest(),
        "state_files_valid_and_empty": True,
        "registry_valid_and_empty": True,
        "only_target_epoch_active": True,
        "redis_namespace_audit": redis_namespace_audit,
        "activation_performed": False,
        "writes_performed": False,
    }


def activate_falcon_paper_epoch(
    *,
    data_root: Path | str,
    epoch_id: str,
    source_commit: str,
    confirm_epoch_id: str,
    confirm_source_commit: str,
    confirm_prepared_sha256: str,
) -> dict[str, Any]:
    """Promote one empty PREPARED epoch after explicit typed confirmations."""
    if confirm_epoch_id != epoch_id or confirm_source_commit != source_commit:
        raise EpochActivationError("FALCON_PAPER_EPOCH_CONFIRMATION_MISMATCH")
    if type(confirm_prepared_sha256) is not str or not _SHA256.fullmatch(confirm_prepared_sha256):
        raise EpochActivationError("FALCON_PAPER_EPOCH_PREPARED_CONFIRMATION_REQUIRED")
    preflight = inspect_falcon_paper_epoch_activation(
        data_root=data_root, epoch_id=epoch_id, source_commit=source_commit,
        expected_prepared_sha256=confirm_prepared_sha256,
    )
    # The preflight can spend time scanning Redis. Recheck before creating any guard.
    _validate_paper_environment(epoch_id=epoch_id, source_commit=source_commit, data_root=data_root)
    root = _resolve_root(data_root)
    with falcon_epoch_admin_lock(root, EpochActivationError):
        return _activate_locked(
            root, epoch_id, source_commit, confirm_epoch_id, confirm_source_commit, preflight
        )


def _activate_locked(
    root: Path, epoch_id: str, source_commit: str, confirm_epoch_id: str,
    confirm_source_commit: str, preflight: dict,
) -> dict:
    # A stale preflight must not leave a durable guard on a now ACTIVE epoch.
    _validate_paper_environment(epoch_id=epoch_id, source_commit=source_commit, data_root=root)
    _verify_single_active_epoch(root, epoch_id)
    guarded_manifest_digest = preflight["pre_activation_manifest_sha256"]
    prepared_sha256 = preflight["prepared_sha256"]
    _validate_epoch_state(root, epoch_id, source_commit, expected_manifest_digest=guarded_manifest_digest,
                          expected_prepared_sha256=prepared_sha256)
    epochs_root = root / EPOCHS_DIRECTORY
    global_guard = epochs_root / _GLOBAL_ACTIVATION_GUARD_FILENAME
    guard_record = {
        "version": ACTIVATION_RECEIPT_VERSION,
        "epoch_id": epoch_id,
        "source_commit": source_commit,
        "status": "ACTIVATION_IN_PROGRESS_REVIEW_IF_PRESENT",
    }
    try:
        _create_exclusive_json(global_guard, root, guard_record)
    except EpochActivationError as exc:
        if "ALREADY_STARTED" in str(exc):
            raise EpochActivationError(
                "FALCON_PAPER_EPOCH_ACTIVATION_LOCKED_FOR_REVIEW"
            ) from exc
        raise

    # Serialize activation globally: a second process cannot independently pass
    # the same no-other-active preflight for a different epoch.
    try:
        _verify_single_active_epoch(root, epoch_id, allow_global_guard=True)
        epoch_dir, _, _, _ = _validate_epoch_state(
            root, epoch_id, source_commit, expected_manifest_digest=guarded_manifest_digest,
            expected_prepared_sha256=prepared_sha256,
        )
    except Exception:
        # Keep the global guard as durable evidence; never auto-clean ambiguity.
        raise
    attempt_path = epoch_dir / _ACTIVATION_ATTEMPT_FILENAME
    try:
        attempt_record = {
            "version": ACTIVATION_RECEIPT_VERSION,
            "epoch_id": epoch_id,
            "source_commit": source_commit,
            "pre_activation_manifest_sha256": guarded_manifest_digest,
            "status": "ACTIVATION_IN_PROGRESS_REVIEW_IF_PRESENT",
        }
        _create_exclusive_json(attempt_path, root, attempt_record)
    except EpochActivationError:
        raise

    # Re-run all read-only gates after acquiring the exclusive guard.
    try:
        _verify_single_active_epoch(root, epoch_id, allow_global_guard=True)
        epoch_dir, manifest_text, manifest, _ = _validate_epoch_state(
            root, epoch_id, source_commit, allow_activation_lock=True,
            expected_manifest_digest=guarded_manifest_digest,
            expected_prepared_sha256=prepared_sha256,
        )
    except Exception:
        # Keep the guard as durable evidence; do not auto-clean an interrupted or
        # ambiguous activation attempt.
        raise

    # Verify once more under the durable activation guard. The PREPARED epoch
    # namespace must remain empty immediately before committing the receipt.
    redis_namespace_audit = _audit_and_recheck_prepared(
        root, epoch_id, source_commit, manifest_text, guarded=True, prepared_sha256=prepared_sha256
    )
    _verify_activation_record(global_guard, guard_record)
    _verify_activation_record(attempt_path, attempt_record)
    activated_at_dt = datetime.now(timezone.utc)
    preflight_at = _epoch_utc(
        preflight["redis_namespace_audit"]["completed_at_utc"],
        "FALCON_PAPER_EPOCH_REDIS_NAMESPACE_AUDIT_INVALID",
    )
    _check_audit_clock(redis_namespace_audit, epoch_id, earliest=preflight_at, latest=activated_at_dt)
    activated_at = activated_at_dt.isoformat()
    # The staging cutoff can become stale while a candidate waits for review or
    # deployment. Re-anchor it at the guarded activation instant so no candle
    # that opened before this epoch became ACTIVE can pass the freshness gate.
    activation_cutoff_ms = _epoch_cutoff_ms(activated_at_dt)
    if activation_cutoff_ms <= 0:
        raise EpochActivationError("FALCON_PAPER_EPOCH_SIGNAL_CUTOFF_INVALID")
    manifest_digest = hashlib.sha256(manifest_text.encode("utf-8")).hexdigest()
    receipt = {
        "version": ACTIVATION_RECEIPT_VERSION,
        "epoch_id": epoch_id,
        "source_commit": source_commit,
        "legacy_latch_sha256": manifest["legacy_latch_sha256"],
        "pre_activation_manifest_sha256": manifest_digest,
        "activated_at_utc": activated_at,
        "signal_candle_cutoff_ms": activation_cutoff_ms,
        "redis_namespace_audit": redis_namespace_audit,
        "epoch_id_confirmation": confirm_epoch_id,
        "source_commit_confirmation": confirm_source_commit,
    }
    receipt_path = epoch_dir / ACTIVATION_RECEIPT_FILENAME
    try:
        _create_exclusive_json(receipt_path, root, receipt)
    except Exception as exc:
        # Preserve the attempt/partial receipt for operator review; never unlink or
        # retry automatically after a partially completed persistent write.
        raise EpochActivationError(
            "FALCON_PAPER_EPOCH_ACTIVATION_RECEIPT_WRITE_FAILED"
        ) from exc

    # SCAN and receipt persistence may have taken time. Do not overwrite a
    # different PREPARED snapshot or release another activation's guard.
    _verify_single_active_epoch(root, epoch_id, allow_global_guard=True)
    _, current_text, _, _ = _validate_epoch_state(
        root, epoch_id, source_commit, allow_activation_lock=True, expected_receipt=receipt,
        expected_prepared_sha256=prepared_sha256,
    )
    _verify_activation_record(global_guard, guard_record)
    _verify_activation_record(attempt_path, attempt_record)
    _validate_paper_environment(epoch_id=epoch_id, source_commit=source_commit, data_root=root)
    if current_text != manifest_text:
        raise EpochActivationError(
            "FALCON_PAPER_EPOCH_MANIFEST_CHANGED_SINCE_PREFLIGHT"
        )

    manifest["status"] = "ACTIVE"
    manifest["signal_candle_cutoff_ms"] = activation_cutoff_ms
    manifest["activation"] = {
        "version": ACTIVATION_RECEIPT_VERSION,
        "activated_at_utc": activated_at,
        "pre_activation_manifest_sha256": manifest_digest,
        "signal_candle_cutoff_ms": activation_cutoff_ms,
        "redis_namespace_audit": redis_namespace_audit,
        "epoch_id_confirmation": confirm_epoch_id,
        "source_commit_confirmation": confirm_source_commit,
    }
    try:
        if write_json_atomically(epoch_dir / MANIFEST_FILENAME, manifest) is not True:
            raise OSError("ATOMIC_WRITE_FAILED")
    except Exception as exc:
        raise EpochActivationError(
            "FALCON_PAPER_EPOCH_MANIFEST_ACTIVATION_WRITE_FAILED"
        ) from exc

    _verify_activation_record(attempt_path, attempt_record)
    _verify_activation_record(global_guard, guard_record)
    attempt_record["status"] = "ACTIVE"
    if write_json_atomically(attempt_path, attempt_record) is not True:
        # Active manifest is valid; the immutable receipt remains authoritative,
        # while this attempt record signals that an operator should inspect.
        return {
            "ok": False,
            "status": "FALCON_PAPER_EPOCH_ACTIVE_ATTEMPT_REVIEW_REQUIRED",
            "epoch_id": epoch_id,
            "source_commit": source_commit,
            "legacy_history_status": "QUARANTINED_UNRECONCILED",
            "redis_namespace_audit": redis_namespace_audit,
            "activation_performed": True,
            "writes_performed": True,
            "review_required": True,
        }
    try:
        # A final bounded read under the guard detects late Redis writes.
        # SCAN is not a distributed lock; other writers must remain quiescent.
        final_audit = _audit_empty_epoch_redis_namespace(epoch_id)
        _check_audit_clock(final_audit, epoch_id, earliest=activated_at_dt)
        _validate_paper_environment(epoch_id=epoch_id, source_commit=source_commit, data_root=root)
        _verify_single_active_epoch(root, epoch_id, allow_global_guard=True)
        load_active_falcon_paper_epoch_context(
            epoch_id,
            expected_source_commit=source_commit,
            data_root=root,
            require_empty_registry=True,
            _allow_activation_guarded_state=True,
        )
        _validate_empty_ledgers(epoch_dir, epoch_id, source_commit, manifest)
        _verify_activation_record(epoch_dir / MANIFEST_FILENAME, manifest)
        _verify_activation_record(receipt_path, receipt)
        _verify_activation_record(attempt_path, attempt_record)
        _verify_activation_record(global_guard, guard_record)
        _check_initial_inventory(epoch_dir, attempt=True, receipt=True)
        _check_prepared_snapshot(epoch_dir, manifest_text, prepared_sha256)
    except Exception as exc:
        # The runtime loader rejects the still-present global guard. Preserve the
        # attempt and guard for operator review if this guarded post-check fails.
        return {
            "ok": False,
            "status": "FALCON_PAPER_EPOCH_ACTIVE_POSTCHECK_FAILED",
            "epoch_id": epoch_id,
            "source_commit": source_commit,
            "redis_namespace_audit": redis_namespace_audit,
            "activation_performed": True,
            "writes_performed": True,
            "error_type": type(exc).__name__,
            "review_required": True,
        }
    try:
        _unlink_regular_under_root(global_guard, root)
    except OSError:
        return {
            "ok": False,
            "status": "FALCON_PAPER_EPOCH_ACTIVE_GLOBAL_GUARD_REVIEW_REQUIRED",
            "epoch_id": epoch_id,
            "source_commit": source_commit,
            "legacy_history_status": "QUARANTINED_UNRECONCILED",
            "redis_namespace_audit": redis_namespace_audit,
            "activation_performed": True,
            "writes_performed": True,
            "review_required": True,
        }
    return {
        "ok": True,
        "status": "FALCON_PAPER_EPOCH_ACTIVE",
        "prepared_sha256": prepared_sha256,
        "epoch_id": epoch_id,
        "source_commit": source_commit,
        "legacy_history_status": "QUARANTINED_UNRECONCILED",
        "redis_namespace_audit": redis_namespace_audit,
        "signal_candle_cutoff_ms": activation_cutoff_ms,
        "legacy_latch_modified": False,
        "state_ledgers_modified": False,
        "runtime_configuration_changed": False,
        "activation_performed": True,
        "writes_performed": True,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fail-closed Falcon PAPER epoch activation; default is read-only preflight."
    )
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--confirm-epoch-id")
    parser.add_argument("--confirm-source-commit")
    parser.add_argument("--confirm-prepared-sha256", help="Exact prepared_sha256 from staging; required for --apply.")
    args = parse_epoch_admin_args(parser, argv)
    activation_attempted = False
    try:
        if args.apply:
            if not args.confirm_epoch_id or not args.confirm_source_commit:
                raise EpochActivationError("FALCON_PAPER_EPOCH_CONFIRMATION_REQUIRED")
            if not _SHA256.fullmatch(args.confirm_prepared_sha256 or ""):
                raise EpochActivationError("FALCON_PAPER_EPOCH_PREPARED_CONFIRMATION_REQUIRED")
            activation_attempted = True
            result = activate_falcon_paper_epoch(
                data_root=args.data_root,
                epoch_id=args.epoch_id,
                source_commit=args.source_commit,
                confirm_epoch_id=args.confirm_epoch_id,
                confirm_source_commit=args.confirm_source_commit,
                confirm_prepared_sha256=args.confirm_prepared_sha256,
            )
        else:
            result = inspect_falcon_paper_epoch_activation(
                data_root=args.data_root,
                epoch_id=args.epoch_id,
                source_commit=args.source_commit,
                expected_prepared_sha256=args.confirm_prepared_sha256,
            )
        print(json.dumps(result, sort_keys=True))
        return 0 if result.get("ok") is True else 1
    except Exception as exc:
        print(json.dumps({
            "ok": False,
            "status": (
                "FALCON_PAPER_EPOCH_ACTIVATION_OUTCOME_UNKNOWN_REVIEW_REQUIRED"
                if activation_attempted
                else "FALCON_PAPER_EPOCH_ACTIVATION_FAILED"
            ),
            "error_code": (
                str(exc)[:120]
                if isinstance(exc, EpochActivationError)
                else type(exc).__name__
            ),
            # Once the mutating function has been entered, it may have left a
            # durable guard, attempt record, receipt, or active manifest before
            # raising. Never claim that no write/activation occurred without a
            # successful read-back of the persistent artifacts.
            "activation_performed": None if activation_attempted else False,
            "writes_performed": None if activation_attempted else False,
            "review_required": activation_attempted,
        }, sort_keys=True))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
