"""Explicit, fail-closed staging for a new Falcon PAPER epoch.

Staging creates isolated empty state and a PREPARED manifest only. It never
activates an epoch, edits the legacy latch, configures environment variables,
contacts Redis/Upstash, or submits orders. An existing epoch directory is
never overwritten or cleaned up.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from typing import Any

from falcon_paper_epoch_registry import (
    EPOCHS_DIRECTORY,
    EPOCH_STATE_FILES,
    LEGACY_LATCH_FILENAME,
    MANIFEST_FILENAME,
    MANIFEST_VERSION,
    PERSISTENCE_LATCH_VERSION,
    REGISTRY_FILENAME,
    epoch_json_loads,
    parse_epoch_admin_args,
    prepared_epoch_sha256,
    _validate_legacy_latch,
    _verify_single_active_epoch,
    render_source_commit_matches,
)
from paper_state_storage import (
    falcon_epoch_admin_lock,
    fsync_paper_directory,
    paper_data_mount_verified,
    paper_file_exists,
    read_paper_text,
    write_paper_bytes_atomically,
)
from trade_registry import VERSION as TRADE_REGISTRY_VERSION


_SAFE_EPOCH_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{2,63}$")
_GIT_SHA = re.compile(r"^[0-9a-f]{40}$")
_LATCH_MAX_BYTES = 16 * 1024


class EpochPreparationError(RuntimeError):
    """Sanitized staging error that never embeds latch contents or paths."""


def _validate_inputs(
    data_root: Path | str,
    epoch_id: Any,
    source_commit: Any,
    signal_candle_cutoff_ms: Any,
) -> tuple[Path, str, str, int, str, dict[str, Any]]:
    if not isinstance(epoch_id, str) or not _SAFE_EPOCH_ID.fullmatch(epoch_id):
        raise EpochPreparationError("FALCON_PAPER_EPOCH_ID_INVALID")
    if not isinstance(source_commit, str) or not _GIT_SHA.fullmatch(source_commit):
        raise EpochPreparationError("FALCON_PAPER_EPOCH_SOURCE_COMMIT_INVALID")
    if not render_source_commit_matches(source_commit):
        raise EpochPreparationError(
            "FALCON_PAPER_EPOCH_RUNTIME_SOURCE_COMMIT_MISMATCH"
        )
    if (
        isinstance(signal_candle_cutoff_ms, bool)
        or not isinstance(signal_candle_cutoff_ms, int)
        or signal_candle_cutoff_ms <= 0
    ):
        raise EpochPreparationError("FALCON_PAPER_EPOCH_SIGNAL_CUTOFF_INVALID")

    root = Path(data_root)
    if root.is_symlink():
        raise EpochPreparationError("PAPER_DATA_ROOT_SYMLINK_REJECTED")
    try:
        root = root.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise EpochPreparationError("PAPER_DATA_ROOT_UNAVAILABLE") from exc
    if not root.is_dir() or not paper_data_mount_verified(root):
        raise EpochPreparationError("PAPER_DATA_MOUNT_NOT_VERIFIED")
    if os.environ.get("RENDER", "").strip().lower() == "true" and root != Path("/data"):
        raise EpochPreparationError("RENDER_DATA_ROOT_MUST_BE_PERSISTENT_MOUNT")

    latch_path = root / LEGACY_LATCH_FILENAME
    if latch_path.is_symlink() or not paper_data_mount_verified(latch_path):
        raise EpochPreparationError("FALCON_PAPER_EPOCH_LEGACY_LATCH_UNAVAILABLE")
    try:
        if not paper_file_exists(latch_path):
            raise EpochPreparationError("FALCON_PAPER_EPOCH_LEGACY_LATCH_MISSING")
        latch_text = read_paper_text(
            latch_path, encoding="utf-8", max_bytes=_LATCH_MAX_BYTES
        )
        latch = epoch_json_loads(latch_text)
    except EpochPreparationError:
        raise
    except Exception as exc:
        raise EpochPreparationError("FALCON_PAPER_EPOCH_LEGACY_LATCH_INVALID") from exc
    if (
        not isinstance(latch, dict)
        or latch.get("version") != "FALCON_PAPER_PERSISTENCE_LATCH_V1"
        or latch.get("reconciliation_required") is not True
    ):
        raise EpochPreparationError("FALCON_PAPER_EPOCH_LEGACY_LATCH_NOT_QUARANTINED")

    epochs_root = root / EPOCHS_DIRECTORY
    epoch_dir = epochs_root / epoch_id
    if epochs_root.is_symlink() or epoch_dir.is_symlink():
        raise EpochPreparationError("FALCON_PAPER_EPOCH_SYMLINK_REJECTED")
    if epochs_root.exists() and not epochs_root.is_dir():
        raise EpochPreparationError("FALCON_PAPER_EPOCH_PARENT_INVALID")
    if epoch_dir.exists():
        raise EpochPreparationError("FALCON_PAPER_EPOCH_ALREADY_EXISTS")
    if not paper_data_mount_verified(epochs_root) or not paper_data_mount_verified(epoch_dir):
        raise EpochPreparationError("PAPER_DATA_MOUNT_NOT_VERIFIED")
    if epochs_root.exists():
        try:
            _verify_single_active_epoch(root, epoch_id)
        except ValueError as exc:
            raise EpochPreparationError(str(exc)) from exc

    latch_digest = hashlib.sha256(latch_text.encode("utf-8")).hexdigest()
    return root, epoch_id, source_commit, signal_candle_cutoff_ms, latch_digest, latch


def inspect_falcon_paper_epoch_staging(
    *,
    data_root: Path | str,
    epoch_id: str,
    source_commit: str,
    signal_candle_cutoff_ms: int | None = None,
) -> dict[str, Any]:
    """Validate staging inputs without creating any file or directory."""
    root, normalized_id, commit, cutoff, _digest, _latch = _validate_inputs(
        data_root, epoch_id, source_commit, signal_candle_cutoff_ms
    )
    return {
        "ok": True,
        "status": "FALCON_PAPER_EPOCH_STAGING_PREFLIGHT_OK",
        "epoch_id": normalized_id,
        "source_commit": commit,
        "signal_candle_cutoff_ms": cutoff,
        "target_is_new": True,
        "manifest_status_after_stage": "PREPARED",
        "activation_performed": False,
        "legacy_history_status": "QUARANTINED_UNRECONCILED",
        "files_to_create": len(EPOCH_STATE_FILES) + 2,
        "data_root_is_persistent": paper_data_mount_verified(root),
    }


def prepare_falcon_paper_epoch(
    *,
    data_root: Path | str,
    epoch_id: str,
    source_commit: str,
    signal_candle_cutoff_ms: int | None = None,
) -> dict[str, Any]:
    """Create a new empty, non-active epoch; never overwrite or remove data.

    Interrupted staging leaves evidence for review, including a possible manifest
    if publication reached the filesystem before confirmation. Never auto-resume.
    """
    root, *_ = _validate_inputs(
        data_root, epoch_id, source_commit, signal_candle_cutoff_ms
    )
    with falcon_epoch_admin_lock(root, EpochPreparationError):
        return _prepare_locked(root, epoch_id, source_commit, signal_candle_cutoff_ms)


def _prepare_locked(root: Path, epoch_id: str, source_commit: str, cutoff_ms: int | None) -> dict:
    # A concurrent activation may have completed after the first inspection.
    root, normalized_id, commit, cutoff, latch_digest, _latch = _validate_inputs(
        root, epoch_id, source_commit, cutoff_ms
    )
    epochs_root = root / EPOCHS_DIRECTORY
    epoch_dir = epochs_root / normalized_id

    if not epochs_root.exists():
        try:
            epochs_root.mkdir(mode=0o700)
        except FileExistsError:
            pass
        except Exception as exc:
            raise EpochPreparationError("FALCON_PAPER_EPOCH_PARENT_CREATE_FAILED") from exc
    if epochs_root.is_symlink() or not epochs_root.is_dir():
        raise EpochPreparationError("FALCON_PAPER_EPOCH_PARENT_INVALID")
    if not paper_data_mount_verified(epochs_root):
        raise EpochPreparationError("PAPER_DATA_MOUNT_NOT_VERIFIED")
    try:
        epoch_dir.mkdir(mode=0o700, exist_ok=False)
    except FileExistsError as exc:
        raise EpochPreparationError("FALCON_PAPER_EPOCH_ALREADY_EXISTS") from exc
    except Exception as exc:
        raise EpochPreparationError("FALCON_PAPER_EPOCH_CREATE_FAILED") from exc

    try:
        epoch_dir_resolved = epoch_dir.resolve(strict=True)
        if epoch_dir_resolved.parent != epochs_root.resolve(strict=True):
            raise EpochPreparationError("FALCON_PAPER_EPOCH_PATH_INVALID")
        if not paper_data_mount_verified(epoch_dir_resolved):
            raise EpochPreparationError("PAPER_DATA_MOUNT_NOT_VERIFIED")

        paths = {
            name: epoch_dir_resolved / filename
            for name, filename in EPOCH_STATE_FILES.items()
        }
        registry_path = epoch_dir_resolved / REGISTRY_FILENAME
        manifest_path = epoch_dir_resolved / MANIFEST_FILENAME
        # A durable child entry needs its parent directory synced too.
        storage = {} if os.name == "nt" else {
            "data_root": root, "require_mount": root == Path("/data"),
        }
        fsync_paper_directory(root, **storage)
        fsync_paper_directory(epochs_root, **storage)

        updated_at = datetime.now(timezone.utc)
        documents = {
            paths["paper_positions"]: [],
            paths["paper_seen"]: {},
            paths["outcome_stats"]: {
                "falcon_paper_epoch_id": normalized_id,
                "by_bot": {},
                "evaluated_trade_ids": [],
                "evaluated_closed_execution_keys": [],
                "evaluated_closed_executions": [],
            },
            paths["reconciliation_latch"]: {
                "version": PERSISTENCE_LATCH_VERSION,
                "paper_epoch_id": normalized_id,
                "reconciliation_required": False,
                "legacy_history_status": "QUARANTINED_UNRECONCILED",
                "legacy_latch_sha256": latch_digest,
                "source_commit": commit,
            },
            registry_path: {
                "ok": True,
                "version": TRADE_REGISTRY_VERSION,
                "updated_at": updated_at.isoformat(),
                "open_trades": {},
                "closed_trades": [],
            },
        }
        expected = {
            path: json.dumps(documents[path], ensure_ascii=False, indent=2) if path in documents else ""
            for path in (*paths.values(), registry_path)
        }
        try:
            for path, content in expected.items():
                write_paper_bytes_atomically(path, content.encode("utf-8"), create_only=True, **storage)
        except FileExistsError as exc:
            raise EpochPreparationError("FALCON_PAPER_EPOCH_TARGET_FILE_EXISTS") from exc
        except OSError as exc:
            raise EpochPreparationError("FALCON_PAPER_EPOCH_STATE_WRITE_FAILED") from exc

        prepared_at = datetime.now(timezone.utc)
        if prepared_at < updated_at:
            raise EpochPreparationError("FALCON_PAPER_EPOCH_PREPARATION_CLOCK_INVALID")
        manifest = {
            "version": MANIFEST_VERSION,
            "epoch_id": normalized_id,
            "status": "PREPARED",
            "legacy_history_status": "QUARANTINED_UNRECONCILED",
            "legacy_latch_sha256": latch_digest,
            "source_commit": commit,
            "signal_candle_cutoff_ms": cutoff,
            "prepared_at_utc": prepared_at.isoformat(),
        }

        def verify_snapshot() -> None:
            _verify_single_active_epoch(root, normalized_id)
            for path, content in expected.items():
                if path.is_symlink() or read_paper_text(path, max_bytes=len(content.encode("utf-8"))) != content:
                    raise EpochPreparationError("FALCON_PAPER_EPOCH_PREPARATION_CHANGED")
            _validate_legacy_latch(root, manifest)
            if not render_source_commit_matches(commit):
                raise EpochPreparationError("FALCON_PAPER_EPOCH_RUNTIME_SOURCE_COMMIT_MISMATCH")

        # Do not replace another writer's manifest between the check and publication.
        encoded = json.dumps(manifest, ensure_ascii=False, indent=2)
        try:
            write_paper_bytes_atomically(
                manifest_path, encoded.encode("utf-8"), create_only=True,
                after_temp_fsync=verify_snapshot, **storage,
            )
            expected[manifest_path] = encoded
            verify_snapshot()
        except FileExistsError as exc:
            raise EpochPreparationError("FALCON_PAPER_EPOCH_TARGET_FILE_EXISTS") from exc
        except (OSError, ValueError) as exc:
            raise EpochPreparationError("FALCON_PAPER_EPOCH_PREPARATION_UNVERIFIED") from exc
    except OSError as exc:
        # Preserve partial evidence for explicit operator review; never delete.
        raise EpochPreparationError("FALCON_PAPER_EPOCH_STATE_WRITE_FAILED") from exc

    return {
        "ok": True,
        "status": "FALCON_PAPER_EPOCH_PREPARED_NOT_ACTIVE",
        "prepared_sha256": prepared_epoch_sha256({p.name: text for p, text in expected.items()}),
        "epoch_id": normalized_id,
        "source_commit": commit,
        "signal_candle_cutoff_ms": cutoff,
        "legacy_history_status": "QUARANTINED_UNRECONCILED",
        "files_created": len(EPOCH_STATE_FILES) + 2,
        "activation_performed": False,
        "runtime_configuration_changed": False,
        "legacy_latch_modified": False,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Stage a fresh Falcon PAPER epoch; never activates or imports history."
    )
    parser.add_argument("--signal-candle-cutoff-ms", type=int, required=True)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Create a new PREPARED epoch directory; default is read-only preflight.",
    )
    args = parse_epoch_admin_args(parser, argv)
    try:
        if args.apply:
            result = prepare_falcon_paper_epoch(
                data_root=args.data_root,
                epoch_id=args.epoch_id,
                source_commit=args.source_commit,
                signal_candle_cutoff_ms=args.signal_candle_cutoff_ms,
            )
        else:
            result = inspect_falcon_paper_epoch_staging(
                data_root=args.data_root,
                epoch_id=args.epoch_id,
                source_commit=args.source_commit,
                signal_candle_cutoff_ms=args.signal_candle_cutoff_ms,
            )
        print(json.dumps(result, sort_keys=True))
        return 0
    except Exception as exc:
        print(
            json.dumps(
                {
                    "ok": False,
                    # Even a failed write confirmation can leave a published
                    # PREPARED manifest. Do not suggest an automatic retry.
                    "status": (
                        "FALCON_PAPER_EPOCH_STAGING_OUTCOME_UNKNOWN_REVIEW_REQUIRED"
                        if args.apply else "FALCON_PAPER_EPOCH_STAGING_FAILED"
                    ),
                    "activation_performed": False,
                    "writes_performed": None if args.apply else False,
                    "review_required": args.apply,
                    "error_type": type(exc).__name__,
                    "error_code": getattr(exc, "args", [None])[0]
                    if isinstance(exc, EpochPreparationError)
                    else None,
                },
                sort_keys=True,
            )
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
