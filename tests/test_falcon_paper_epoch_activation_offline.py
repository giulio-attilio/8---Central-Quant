"""Offline contract tests for fail-closed Falcon PAPER epoch activation."""

from __future__ import annotations

import hashlib
import json
import socket
from pathlib import Path

import pytest

import falcon_paper_epoch_activation as activation
import falcon_paper_epoch_registry as registry
import falcon_paper_epoch_staging as staging


EPOCH_ID = "falcon-activation-test"
SOURCE_COMMIT = "a" * 40


def _deny_network(*_args, **_kwargs):
    raise AssertionError("network access is forbidden in this test")


socket.socket.connect = _deny_network
socket.socket.connect_ex = _deny_network
socket.create_connection = _deny_network


def _set_safe_env(monkeypatch):
    monkeypatch.setenv("FALCON_MODE", "PAPER")
    monkeypatch.setenv("CENTRAL_PAPER_EXECUTION_ENABLED", "true")
    monkeypatch.setenv("BROKER_DRY_RUN", "true")
    monkeypatch.setenv("ENABLE_REAL_TRADING", "false")
    monkeypatch.setenv("CENTRAL_REAL_EXECUTION_ENABLED", "false")
    monkeypatch.setenv("CENTRAL_REAL_PILOT_ENABLED", "false")
    monkeypatch.delenv("RENDER", raising=False)


def _prepared_epoch(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    legacy_latch = root / registry.LEGACY_LATCH_FILENAME
    legacy_latch.write_text(
        json.dumps({
            "version": "FALCON_PAPER_PERSISTENCE_LATCH_V1",
            "reconciliation_required": True,
            "reason": "FALCON_ACCEPTED_SIGNAL_RECONCILIATION_REQUIRED",
        }, separators=(",", ":")),
        encoding="utf-8",
    )
    staging.prepare_falcon_paper_epoch(
        data_root=root,
        epoch_id=EPOCH_ID,
        source_commit=SOURCE_COMMIT,
        signal_candle_cutoff_ms=1_800_000_000_000,
    )
    return root, legacy_latch, (root / registry.EPOCHS_DIRECTORY / EPOCH_ID)


def test_preflight_is_read_only_and_activation_requires_typed_confirmation(
    monkeypatch, tmp_path
):
    _set_safe_env(monkeypatch)
    root, legacy_latch, epoch_dir = _prepared_epoch(tmp_path)
    before = {path.name: path.read_bytes() for path in epoch_dir.iterdir()}
    legacy_before = legacy_latch.read_bytes()

    result = activation.inspect_falcon_paper_epoch_activation(
        data_root=root, epoch_id=EPOCH_ID, source_commit=SOURCE_COMMIT
    )

    assert result["ok"] is True
    assert result["status"] == "FALCON_PAPER_EPOCH_ACTIVATION_PREFLIGHT_OK"
    assert result["state_files_valid_and_empty"] is True
    assert result["registry_valid_and_empty"] is True
    assert result["activation_performed"] is False
    assert result["writes_performed"] is False
    assert {path.name: path.read_bytes() for path in epoch_dir.iterdir()} == before
    assert legacy_latch.read_bytes() == legacy_before
    with pytest.raises(activation.EpochActivationError, match="CONFIRMATION_MISMATCH"):
        activation.activate_falcon_paper_epoch(
            data_root=root,
            epoch_id=EPOCH_ID,
            source_commit=SOURCE_COMMIT,
            confirm_epoch_id="wrong-epoch",
            confirm_source_commit=SOURCE_COMMIT,
        )


def test_render_activation_rejects_source_commit_not_running_deploy_before_writes(
    monkeypatch, tmp_path
):
    _set_safe_env(monkeypatch)
    root, legacy_latch, epoch_dir = _prepared_epoch(tmp_path)
    before_manifest = (epoch_dir / registry.MANIFEST_FILENAME).read_bytes()
    staged_cutoff_ms = json.loads(before_manifest.decode("utf-8"))[
        "signal_candle_cutoff_ms"
    ]
    before_latch = legacy_latch.read_bytes()
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.setenv("RENDER_GIT_COMMIT", "b" * 40)

    with pytest.raises(
        activation.EpochActivationError,
        match="FALCON_PAPER_EPOCH_RUNTIME_SOURCE_COMMIT_MISMATCH",
    ):
        activation.inspect_falcon_paper_epoch_activation(
            data_root=root, epoch_id=EPOCH_ID, source_commit=SOURCE_COMMIT
        )

    assert (epoch_dir / registry.MANIFEST_FILENAME).read_bytes() == before_manifest
    assert legacy_latch.read_bytes() == before_latch
    assert not (root / registry.EPOCHS_DIRECTORY / activation._GLOBAL_ACTIVATION_GUARD_FILENAME).exists()


def test_explicit_activation_writes_receipt_and_only_promotes_manifest(
    monkeypatch, tmp_path
):
    _set_safe_env(monkeypatch)
    root, legacy_latch, epoch_dir = _prepared_epoch(tmp_path)
    legacy_before = legacy_latch.read_bytes()
    state_before = {
        name: (epoch_dir / filename).read_bytes()
        for name, filename in registry.EPOCH_STATE_FILES.items()
    }
    manifest_before = (epoch_dir / registry.MANIFEST_FILENAME).read_bytes()
    registry_before = (epoch_dir / registry.REGISTRY_FILENAME).read_bytes()
    staged_cutoff_ms = json.loads(manifest_before.decode("utf-8"))[
        "signal_candle_cutoff_ms"
    ]

    result = activation.activate_falcon_paper_epoch(
        data_root=root,
        epoch_id=EPOCH_ID,
        source_commit=SOURCE_COMMIT,
        confirm_epoch_id=EPOCH_ID,
        confirm_source_commit=SOURCE_COMMIT,
    )

    manifest = json.loads((epoch_dir / registry.MANIFEST_FILENAME).read_text())
    receipt = json.loads(
        (epoch_dir / registry.ACTIVATION_RECEIPT_FILENAME).read_text()
    )
    assert result["ok"] is True
    assert result["status"] == "FALCON_PAPER_EPOCH_ACTIVE"
    assert result["activation_performed"] is True
    assert result["legacy_history_status"] == "QUARANTINED_UNRECONCILED"
    assert result["legacy_latch_modified"] is False
    assert manifest["status"] == "ACTIVE"
    assert manifest["activation"]["version"] == registry.ACTIVATION_RECEIPT_VERSION
    assert manifest["signal_candle_cutoff_ms"] == receipt["signal_candle_cutoff_ms"]
    assert manifest["activation"]["signal_candle_cutoff_ms"] == receipt[
        "signal_candle_cutoff_ms"
    ]
    assert result["signal_candle_cutoff_ms"] == receipt["signal_candle_cutoff_ms"]
    assert receipt["signal_candle_cutoff_ms"] != staged_cutoff_ms
    assert receipt["epoch_id_confirmation"] == EPOCH_ID
    assert receipt["source_commit_confirmation"] == SOURCE_COMMIT
    assert receipt["pre_activation_manifest_sha256"] == hashlib.sha256(
        manifest_before
    ).hexdigest()
    assert legacy_latch.read_bytes() == legacy_before
    assert {
        name: (epoch_dir / filename).read_bytes()
        for name, filename in registry.EPOCH_STATE_FILES.items()
    } == state_before
    assert (epoch_dir / registry.REGISTRY_FILENAME).read_bytes() == registry_before
    attempt = json.loads(
        (epoch_dir / activation._ACTIVATION_ATTEMPT_FILENAME).read_text()
    )
    assert attempt["status"] == "ACTIVE"
    context = registry.load_active_falcon_paper_epoch_context(
        EPOCH_ID, expected_source_commit=SOURCE_COMMIT, data_root=root
    )
    assert context.epoch_id == EPOCH_ID


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("FALCON_MODE", "LIVE"),
        ("CENTRAL_PAPER_EXECUTION_ENABLED", "false"),
        ("BROKER_DRY_RUN", "false"),
        ("ENABLE_REAL_TRADING", "true"),
        ("CENTRAL_REAL_EXECUTION_ENABLED", "true"),
        ("CENTRAL_REAL_PILOT_ENABLED", None),
    ],
)
def test_unsafe_or_ambiguous_environment_blocks_without_writes(
    monkeypatch, tmp_path, name, value
):
    _set_safe_env(monkeypatch)
    root, legacy_latch, epoch_dir = _prepared_epoch(tmp_path)
    if value is None:
        monkeypatch.delenv(name, raising=False)
    else:
        monkeypatch.setenv(name, value)
    before_manifest = (epoch_dir / registry.MANIFEST_FILENAME).read_bytes()
    before_latch = legacy_latch.read_bytes()

    with pytest.raises(activation.EpochActivationError):
        activation.inspect_falcon_paper_epoch_activation(
            data_root=root, epoch_id=EPOCH_ID, source_commit=SOURCE_COMMIT
        )

    assert (epoch_dir / registry.MANIFEST_FILENAME).read_bytes() == before_manifest
    assert legacy_latch.read_bytes() == before_latch


def test_nonempty_epoch_state_blocks_activation_and_preserves_evidence(
    monkeypatch, tmp_path
):
    _set_safe_env(monkeypatch)
    root, legacy_latch, epoch_dir = _prepared_epoch(tmp_path)
    seen_path = epoch_dir / registry.EPOCH_STATE_FILES["paper_seen"]
    seen_path.write_text('{"already-seen":true}', encoding="utf-8")
    before_manifest = (epoch_dir / registry.MANIFEST_FILENAME).read_bytes()
    before_seen = seen_path.read_bytes()
    before_latch = legacy_latch.read_bytes()

    with pytest.raises(activation.EpochActivationError, match="SEEN_NOT_EMPTY"):
        activation.inspect_falcon_paper_epoch_activation(
            data_root=root, epoch_id=EPOCH_ID, source_commit=SOURCE_COMMIT
        )

    assert (epoch_dir / registry.MANIFEST_FILENAME).read_bytes() == before_manifest
    assert seen_path.read_bytes() == before_seen
    assert legacy_latch.read_bytes() == before_latch


def test_partial_activation_guard_blocks_retry_without_cleanup(monkeypatch, tmp_path):
    _set_safe_env(monkeypatch)
    root, legacy_latch, epoch_dir = _prepared_epoch(tmp_path)
    attempt_path = epoch_dir / activation._ACTIVATION_ATTEMPT_FILENAME
    attempt_path.write_text("review", encoding="utf-8")
    before_manifest = (epoch_dir / registry.MANIFEST_FILENAME).read_bytes()
    before_latch = legacy_latch.read_bytes()

    with pytest.raises(activation.EpochActivationError, match="ALREADY_STARTED"):
        activation.inspect_falcon_paper_epoch_activation(
            data_root=root, epoch_id=EPOCH_ID, source_commit=SOURCE_COMMIT
        )
    assert attempt_path.read_text(encoding="utf-8") == "review"
    assert (epoch_dir / registry.MANIFEST_FILENAME).read_bytes() == before_manifest
    assert legacy_latch.read_bytes() == before_latch


def test_preexisting_global_activation_guard_blocks_preflight_without_cleanup(
    monkeypatch, tmp_path
):
    _set_safe_env(monkeypatch)
    root, legacy_latch, _epoch_dir = _prepared_epoch(tmp_path)
    epochs_root = root / registry.EPOCHS_DIRECTORY
    guard_path = epochs_root / activation._GLOBAL_ACTIVATION_GUARD_FILENAME
    guard_path.write_text("operator review required", encoding="utf-8")
    before_latch = legacy_latch.read_bytes()

    with pytest.raises(activation.EpochActivationError, match="LOCKED_FOR_REVIEW"):
        activation.inspect_falcon_paper_epoch_activation(
            data_root=root, epoch_id=EPOCH_ID, source_commit=SOURCE_COMMIT
        )

    assert guard_path.read_text(encoding="utf-8") == "operator review required"
    assert legacy_latch.read_bytes() == before_latch

def test_second_active_epoch_is_rejected_without_changing_its_prepared_artifacts(
    monkeypatch, tmp_path
):
    _set_safe_env(monkeypatch)
    root, legacy_latch, first_dir = _prepared_epoch(tmp_path)
    activation.activate_falcon_paper_epoch(
        data_root=root,
        epoch_id=EPOCH_ID,
        source_commit=SOURCE_COMMIT,
        confirm_epoch_id=EPOCH_ID,
        confirm_source_commit=SOURCE_COMMIT,
    )
    second_id = "falcon-second-test"
    staging.prepare_falcon_paper_epoch(
        data_root=root,
        epoch_id=second_id,
        source_commit=SOURCE_COMMIT,
        signal_candle_cutoff_ms=1_800_000_000_001,
    )
    second_dir = root / registry.EPOCHS_DIRECTORY / second_id
    before = {
        path.name: path.read_bytes()
        for path in second_dir.iterdir()
    }
    legacy_before = legacy_latch.read_bytes()

    with pytest.raises(activation.EpochActivationError, match="OTHER_ACTIVE_EPOCH"):
        activation.inspect_falcon_paper_epoch_activation(
            data_root=root, epoch_id=second_id, source_commit=SOURCE_COMMIT
        )

    assert {
        path.name: path.read_bytes()
        for path in second_dir.iterdir()
    } == before
    assert legacy_latch.read_bytes() == legacy_before
    assert json.loads(
        (first_dir / registry.MANIFEST_FILENAME).read_text()
    )["status"] == "ACTIVE"


def test_manifest_write_failure_preserves_review_artifacts_and_never_retries(
    monkeypatch, tmp_path
):
    _set_safe_env(monkeypatch)
    root, legacy_latch, epoch_dir = _prepared_epoch(tmp_path)
    before_manifest = (epoch_dir / registry.MANIFEST_FILENAME).read_bytes()
    before_latch = legacy_latch.read_bytes()
    monkeypatch.setattr(activation, "write_json_atomically", lambda *_a, **_k: False)

    with pytest.raises(
        activation.EpochActivationError, match="MANIFEST_ACTIVATION_WRITE_FAILED"
    ):
        activation.activate_falcon_paper_epoch(
            data_root=root,
            epoch_id=EPOCH_ID,
            source_commit=SOURCE_COMMIT,
            confirm_epoch_id=EPOCH_ID,
            confirm_source_commit=SOURCE_COMMIT,
        )

    assert (epoch_dir / registry.MANIFEST_FILENAME).read_bytes() == before_manifest
    assert legacy_latch.read_bytes() == before_latch
    assert (epoch_dir / registry.ACTIVATION_RECEIPT_FILENAME).is_file()
    assert (epoch_dir / activation._ACTIVATION_ATTEMPT_FILENAME).is_file()
    with pytest.raises(activation.EpochActivationError, match="LOCKED_FOR_REVIEW"):
        activation.inspect_falcon_paper_epoch_activation(
            data_root=root, epoch_id=EPOCH_ID, source_commit=SOURCE_COMMIT
        )


def test_active_loader_rejects_tampered_activation_receipt(monkeypatch, tmp_path):
    _set_safe_env(monkeypatch)
    root, _legacy_latch, epoch_dir = _prepared_epoch(tmp_path)
    activation.activate_falcon_paper_epoch(
        data_root=root,
        epoch_id=EPOCH_ID,
        source_commit=SOURCE_COMMIT,
        confirm_epoch_id=EPOCH_ID,
        confirm_source_commit=SOURCE_COMMIT,
    )
    receipt_path = epoch_dir / registry.ACTIVATION_RECEIPT_FILENAME
    receipt = json.loads(receipt_path.read_text())
    receipt["source_commit_confirmation"] = "b" * 40
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")

    with pytest.raises(ValueError, match="ACTIVATION_RECEIPT_INVALID"):
        registry.load_active_falcon_paper_epoch_context(
            EPOCH_ID, expected_source_commit=SOURCE_COMMIT, data_root=root
        )


def test_cli_reports_unknown_write_state_after_activation_exception(
    monkeypatch, tmp_path, capsys
):
    _set_safe_env(monkeypatch)
    marker = tmp_path / "partial-activation-write"

    def _write_then_fail(**_kwargs):
        marker.write_text("durable partial evidence", encoding="utf-8")
        raise activation.EpochActivationError("MANIFEST_ACTIVATION_WRITE_FAILED")

    monkeypatch.setattr(activation, "activate_falcon_paper_epoch", _write_then_fail)
    result_code = activation.main([
        "--data-root", str(tmp_path),
        "--epoch-id", EPOCH_ID,
        "--source-commit", SOURCE_COMMIT,
        "--apply",
        "--confirm-epoch-id", EPOCH_ID,
        "--confirm-source-commit", SOURCE_COMMIT,
    ])

    output = json.loads(capsys.readouterr().out)
    assert marker.read_text(encoding="utf-8") == "durable partial evidence"
    assert result_code == 2
    assert output["ok"] is False
    assert output["status"] == (
        "FALCON_PAPER_EPOCH_ACTIVATION_OUTCOME_UNKNOWN_REVIEW_REQUIRED"
    )
    assert output["activation_performed"] is None
    assert output["writes_performed"] is None
    assert output["review_required"] is True
