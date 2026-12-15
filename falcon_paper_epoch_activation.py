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
    EPOCH_ID_ENV,
    EPOCH_SOURCE_COMMIT_ENV,
    EPOCH_STATE_FILES,
    GLOBAL_ACTIVATION_GUARD_FILENAME,
    LEGACY_LATCH_FILENAME,
    MANIFEST_FILENAME,
    MANIFEST_VERSION,
    PERSISTENCE_LATCH_VERSION,
    REGISTRY_FILENAME,
    _assert_regular_path,
    load_active_falcon_paper_epoch_context,
    load_prepared_falcon_paper_epoch_registry,
    render_source_commit_matches,
)
from paper_state_storage import (
    _open_parent_under_root,
    paper_data_mount_verified,
    paper_file_exists,
    read_paper_text,
    write_json_atomically,
)


_SAFE_EPOCH_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{2,63}$")
_GIT_SHA = re.compile(r"^[0-9a-f]{40}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_TRUE = frozenset({"1", "true", "yes", "sim", "on"})
_FALSE = frozenset({"0", "false", "no", "off"})
_ACTIVATION_ATTEMPT_FILENAME = ACTIVATION_ATTEMPT_FILENAME
_GLOBAL_ACTIVATION_GUARD_FILENAME = GLOBAL_ACTIVATION_GUARD_FILENAME


class EpochActivationError(RuntimeError):
    """Sanitized activation failure without state contents or credentials."""


def _strict_json(path: Path, *, max_bytes: int = 2 * 1024 * 1024) -> Any:
    if path.is_symlink() or not paper_data_mount_verified(path):
        raise EpochActivationError("FALCON_PAPER_EPOCH_PATH_UNVERIFIED")
    if not paper_file_exists(path):
        raise EpochActivationError("FALCON_PAPER_EPOCH_STATE_FILE_MISSING")
    try:
        return json.loads(read_paper_text(path, encoding="utf-8", max_bytes=max_bytes))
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


def _validate_paper_environment(*, epoch_id: str, source_commit: str) -> None:
    if os.environ.get("FALCON_MODE", "").strip().upper() != "PAPER":
        raise EpochActivationError("FALCON_PAPER_EPOCH_REQUIRES_PAPER_MODE")
    if (
        os.environ.get("CENTRAL_PAPER_EXECUTION_ENABLED", "").strip().lower()
        not in _TRUE
    ):
        raise EpochActivationError("FALCON_PAPER_EPOCH_REQUIRES_PAPER_EXECUTION")
    if os.environ.get("BROKER_DRY_RUN", "").strip().lower() not in _TRUE:
        raise EpochActivationError("FALCON_PAPER_EPOCH_REQUIRES_BROKER_DRY_RUN")
    for name in (
        "ENABLE_REAL_TRADING",
        "CENTRAL_REAL_EXECUTION_ENABLED",
        "CENTRAL_REAL_PILOT_ENABLED",
    ):
        value = os.environ.get(name)
        if value is None or value.strip().lower() not in _FALSE:
            raise EpochActivationError("FALCON_PAPER_EPOCH_LIVE_GUARD_INVALID")
    selected_epoch_id = os.environ.get(EPOCH_ID_ENV, "").strip()
    selected_source_commit = os.environ.get(EPOCH_SOURCE_COMMIT_ENV, "").strip()
    if (
        not _SAFE_EPOCH_ID.fullmatch(selected_epoch_id)
        or not _GIT_SHA.fullmatch(selected_source_commit)
        or selected_epoch_id != epoch_id
        or selected_source_commit != source_commit
    ):
        raise EpochActivationError("FALCON_PAPER_EPOCH_SELECTOR_MISMATCH")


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
    epochs_root = root / EPOCHS_DIRECTORY
    if epochs_root.is_symlink():
        raise EpochActivationError("FALCON_PAPER_EPOCH_SYMLINK_REJECTED")
    if not epochs_root.exists():
        raise EpochActivationError("FALCON_PAPER_EPOCH_DIRECTORY_MISSING")
    try:
        children = list(epochs_root.iterdir())
    except OSError as exc:
        raise EpochActivationError("FALCON_PAPER_EPOCH_DIRECTORY_UNREADABLE") from exc
    active_count = 0
    for child in children:
        if child.name == _GLOBAL_ACTIVATION_GUARD_FILENAME:
            if allow_global_guard and child.is_file() and not child.is_symlink():
                continue
            raise EpochActivationError("FALCON_PAPER_EPOCH_ACTIVATION_LOCKED_FOR_REVIEW")
        if child.is_symlink() or not child.is_dir():
            raise EpochActivationError("FALCON_PAPER_EPOCH_DIRECTORY_REVIEW_REQUIRED")
        if child.name == target_epoch_id:
            continue
        manifest_path = child / MANIFEST_FILENAME
        if not manifest_path.exists():
            raise EpochActivationError("FALCON_PAPER_EPOCH_DIRECTORY_REVIEW_REQUIRED")
        manifest = _strict_json(manifest_path, max_bytes=16 * 1024)
        if (
            not isinstance(manifest, dict)
            or manifest.get("status") not in {"PREPARED", "ACTIVE"}
        ):
            raise EpochActivationError("FALCON_PAPER_EPOCH_DIRECTORY_REVIEW_REQUIRED")
        if manifest.get("status") == "ACTIVE":
            active_count += 1
            continue
        # A prior interrupted activation may have lost its global guard while
        # leaving its per-epoch durable receipt/attempt marker. Do not activate
        # a different epoch over that evidence; require explicit operator review.
        for marker_name in (
            ACTIVATION_RECEIPT_FILENAME,
            _ACTIVATION_ATTEMPT_FILENAME,
        ):
            marker_path = child / marker_name
            try:
                marker_path.lstat()
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise EpochActivationError(
                    "FALCON_PAPER_EPOCH_ACTIVATION_LOCKED_FOR_REVIEW"
                ) from exc
            raise EpochActivationError(
                "FALCON_PAPER_EPOCH_ACTIVATION_LOCKED_FOR_REVIEW"
            )
    if active_count:
        raise EpochActivationError("FALCON_PAPER_EPOCH_OTHER_ACTIVE_EPOCH_EXISTS")


def _validate_epoch_state(
    root: Path,
    epoch_id: str,
    source_commit: str,
    *,
    allow_activation_lock: bool = False,
) -> tuple[Path, str, dict]:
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
    try:
        manifest_text = read_paper_text(
            manifest_path, encoding="utf-8", max_bytes=16 * 1024
        )
        manifest = json.loads(manifest_text)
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

    prepared_registry = load_prepared_falcon_paper_epoch_registry(
        epoch_id,
        expected_source_commit=source_commit,
        data_root=root,
        require_empty_registry=True,
    )
    registry_state = prepared_registry.load_registry_read_only()
    if (
        not isinstance(registry_state, dict)
        or registry_state.get("open_trades") != {}
        or registry_state.get("closed_trades") != []
    ):
        raise EpochActivationError("FALCON_PAPER_EPOCH_REGISTRY_NOT_EMPTY")

    for key in ("paper_positions", "paper_seen", "outcome_stats", "reconciliation_latch"):
        path = resolved_epoch / EPOCH_STATE_FILES[key]
        state = _strict_json(path)
        if key == "paper_positions" and state != []:
            raise EpochActivationError("FALCON_PAPER_EPOCH_POSITIONS_NOT_EMPTY")
        if key == "paper_seen" and state != {}:
            raise EpochActivationError("FALCON_PAPER_EPOCH_SEEN_NOT_EMPTY")
        if key == "outcome_stats" and (
            not isinstance(state, dict)
            or state.get("falcon_paper_epoch_id") != epoch_id
            or state.get("by_bot") != {}
            or state.get("evaluated_trade_ids") != []
            or state.get("evaluated_closed_execution_keys") != []
            or state.get("evaluated_closed_executions") != []
        ):
            raise EpochActivationError("FALCON_PAPER_EPOCH_OUTCOME_STATS_NOT_EMPTY")
        if key == "reconciliation_latch" and (
            not isinstance(state, dict)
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

    receipt_path = resolved_epoch / ACTIVATION_RECEIPT_FILENAME
    attempt_path = resolved_epoch / _ACTIVATION_ATTEMPT_FILENAME
    if (
        receipt_path.exists()
        or receipt_path.is_symlink()
        or attempt_path.is_symlink()
        or (attempt_path.exists() and not allow_activation_lock)
    ):
        raise EpochActivationError("FALCON_PAPER_EPOCH_ACTIVATION_ALREADY_STARTED")
    return resolved_epoch, manifest_text, manifest


def inspect_falcon_paper_epoch_activation(
    *, data_root: Path | str, epoch_id: str, source_commit: str
) -> dict[str, Any]:
    """Read-only preflight; reports no readiness unless all invariants hold."""
    if not isinstance(epoch_id, str) or not _SAFE_EPOCH_ID.fullmatch(epoch_id):
        raise EpochActivationError("FALCON_PAPER_EPOCH_ID_INVALID")
    if not isinstance(source_commit, str) or not _GIT_SHA.fullmatch(source_commit):
        raise EpochActivationError("FALCON_PAPER_EPOCH_SOURCE_COMMIT_INVALID")
    if not render_source_commit_matches(source_commit):
        raise EpochActivationError(
            "FALCON_PAPER_EPOCH_RUNTIME_SOURCE_COMMIT_MISMATCH"
        )
    _validate_paper_environment(epoch_id=epoch_id, source_commit=source_commit)
    root = _resolve_root(data_root)
    _verify_single_active_epoch(root, epoch_id)
    epoch_dir, manifest_text, manifest = _validate_epoch_state(
        root, epoch_id, source_commit
    )
    latch_path = root / LEGACY_LATCH_FILENAME
    latch_text = read_paper_text(latch_path, encoding="utf-8", max_bytes=16 * 1024)
    latch_digest = hashlib.sha256(latch_text.encode("utf-8")).hexdigest()
    if latch_digest != manifest.get("legacy_latch_sha256"):
        raise EpochActivationError("FALCON_PAPER_EPOCH_LEGACY_LATCH_MISMATCH")
    return {
        "ok": True,
        "status": "FALCON_PAPER_EPOCH_ACTIVATION_PREFLIGHT_OK",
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
) -> dict[str, Any]:
    """Promote one empty PREPARED epoch after explicit typed confirmations."""
    if confirm_epoch_id != epoch_id or confirm_source_commit != source_commit:
        raise EpochActivationError("FALCON_PAPER_EPOCH_CONFIRMATION_MISMATCH")
    preflight = inspect_falcon_paper_epoch_activation(
        data_root=data_root, epoch_id=epoch_id, source_commit=source_commit
    )
    root = _resolve_root(data_root)
    epochs_root = root / EPOCHS_DIRECTORY
    global_guard = epochs_root / _GLOBAL_ACTIVATION_GUARD_FILENAME
    try:
        _create_exclusive_json(
            global_guard,
            root,
            {
                "version": ACTIVATION_RECEIPT_VERSION,
                "epoch_id": epoch_id,
                "source_commit": source_commit,
                "status": "ACTIVATION_IN_PROGRESS_REVIEW_IF_PRESENT",
            },
        )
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
        epoch_dir, manifest_text, manifest = _validate_epoch_state(
            root, epoch_id, source_commit
        )
        guarded_manifest_digest = hashlib.sha256(
            manifest_text.encode("utf-8")
        ).hexdigest()
        if guarded_manifest_digest != preflight["pre_activation_manifest_sha256"]:
            raise EpochActivationError(
                "FALCON_PAPER_EPOCH_MANIFEST_CHANGED_SINCE_PREFLIGHT"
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
        epoch_dir, manifest_text, manifest = _validate_epoch_state(
            root, epoch_id, source_commit, allow_activation_lock=True
        )
        revalidated_manifest_digest = hashlib.sha256(
            manifest_text.encode("utf-8")
        ).hexdigest()
        if revalidated_manifest_digest != guarded_manifest_digest:
            raise EpochActivationError(
                "FALCON_PAPER_EPOCH_MANIFEST_CHANGED_SINCE_PREFLIGHT"
            )
    except Exception:
        # Keep the guard as durable evidence; do not auto-clean an interrupted or
        # ambiguous activation attempt.
        raise

    activated_at_dt = datetime.now(timezone.utc)
    activated_at = activated_at_dt.isoformat()
    # The staging cutoff can become stale while a candidate waits for review or
    # deployment. Re-anchor it at the guarded activation instant so no candle
    # that opened before this epoch became ACTIVE can pass the freshness gate.
    activation_cutoff_ms = (
        int(activated_at_dt.timestamp()) * 1000 + activated_at_dt.microsecond // 1000
    )
    manifest_digest = hashlib.sha256(manifest_text.encode("utf-8")).hexdigest()
    receipt = {
        "version": ACTIVATION_RECEIPT_VERSION,
        "epoch_id": epoch_id,
        "source_commit": source_commit,
        "legacy_latch_sha256": manifest["legacy_latch_sha256"],
        "pre_activation_manifest_sha256": manifest_digest,
        "activated_at_utc": activated_at,
        "signal_candle_cutoff_ms": activation_cutoff_ms,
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

    # Recheck the preserved legacy latch immediately before promoting the
    # manifest. If it changed during receipt creation, leave all durable review
    # evidence in place and do not activate this epoch.
    try:
        final_legacy_latch_text = read_paper_text(
            root / LEGACY_LATCH_FILENAME, encoding="utf-8", max_bytes=16 * 1024
        )
    except Exception as exc:
        raise EpochActivationError(
            "FALCON_PAPER_EPOCH_LEGACY_LATCH_UNAVAILABLE"
        ) from exc
    if hashlib.sha256(final_legacy_latch_text.encode("utf-8")).hexdigest() != receipt[
        "legacy_latch_sha256"
    ]:
        raise EpochActivationError("FALCON_PAPER_EPOCH_LEGACY_LATCH_MISMATCH")

    manifest["status"] = "ACTIVE"
    manifest["signal_candle_cutoff_ms"] = activation_cutoff_ms
    manifest["activation"] = {
        "version": ACTIVATION_RECEIPT_VERSION,
        "activated_at_utc": activated_at,
        "pre_activation_manifest_sha256": manifest_digest,
        "signal_candle_cutoff_ms": activation_cutoff_ms,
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
            "activation_performed": True,
            "writes_performed": True,
            "review_required": True,
        }
    try:
        load_active_falcon_paper_epoch_context(
            epoch_id,
            expected_source_commit=source_commit,
            data_root=root,
            require_empty_registry=True,
            _allow_activation_guarded_state=True,
        )
    except Exception as exc:
        # The runtime loader rejects the still-present global guard. Preserve the
        # attempt and guard for operator review if this guarded post-check fails.
        return {
            "ok": False,
            "status": "FALCON_PAPER_EPOCH_ACTIVE_POSTCHECK_FAILED",
            "epoch_id": epoch_id,
            "source_commit": source_commit,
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
            "activation_performed": True,
            "writes_performed": True,
            "review_required": True,
        }
    return {
        "ok": True,
        "status": "FALCON_PAPER_EPOCH_ACTIVE",
        "epoch_id": epoch_id,
        "source_commit": source_commit,
        "legacy_history_status": "QUARANTINED_UNRECONCILED",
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
    parser.add_argument("--data-root", required=True)
    parser.add_argument("--epoch-id", required=True)
    parser.add_argument("--source-commit", required=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--confirm-epoch-id")
    parser.add_argument("--confirm-source-commit")
    args = parser.parse_args(argv)
    activation_attempted = False
    try:
        if args.apply:
            if not args.confirm_epoch_id or not args.confirm_source_commit:
                raise EpochActivationError("FALCON_PAPER_EPOCH_CONFIRMATION_REQUIRED")
            activation_attempted = True
            result = activate_falcon_paper_epoch(
                data_root=args.data_root,
                epoch_id=args.epoch_id,
                source_commit=args.source_commit,
                confirm_epoch_id=args.confirm_epoch_id,
                confirm_source_commit=args.confirm_source_commit,
            )
        else:
            result = inspect_falcon_paper_epoch_activation(
                data_root=args.data_root,
                epoch_id=args.epoch_id,
                source_commit=args.source_commit,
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
