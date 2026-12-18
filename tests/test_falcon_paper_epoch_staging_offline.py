"""Offline tests for explicit PREPARED-only Falcon PAPER epoch staging."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest

import falcon_paper_epoch_registry as epoch_registry
import falcon_paper_epoch_staging as staging


SOURCE_COMMIT = "a" * 40
EPOCH_ID = "falcon-personal-test"


def _root_with_legacy_latch(tmp_path: Path) -> tuple[Path, Path, bytes]:
    root = tmp_path / "data"
    root.mkdir()
    latch_path = root / epoch_registry.LEGACY_LATCH_FILENAME
    latch_bytes = json.dumps(
        {
            "version": "FALCON_PAPER_PERSISTENCE_LATCH_V1",
            "reconciliation_required": True,
            "reason": "FALCON_ACCEPTED_SIGNAL_RECONCILIATION_REQUIRED",
        },
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    latch_path.write_bytes(latch_bytes)
    return root, latch_path, latch_bytes


def test_preflight_is_read_only_and_reports_prepared_not_active(tmp_path):
    root, latch_path, original = _root_with_legacy_latch(tmp_path)
    result = staging.inspect_falcon_paper_epoch_staging(
        data_root=root,
        epoch_id=EPOCH_ID,
        source_commit=SOURCE_COMMIT,
        signal_candle_cutoff_ms=1_800_000_000_000,
    )
    assert result["ok"] is True
    assert result["status"] == "FALCON_PAPER_EPOCH_STAGING_PREFLIGHT_OK"
    assert result["manifest_status_after_stage"] == "PREPARED"
    assert result["activation_performed"] is False
    assert result["target_is_new"] is True
    assert not (root / epoch_registry.EPOCHS_DIRECTORY).exists()
    assert latch_path.read_bytes() == original


def test_cli_does_not_certify_staging_after_manifest_sync_error(tmp_path, monkeypatch, capsys):
    root, latch, original = _root_with_legacy_latch(tmp_path)
    write = staging.write_paper_bytes_atomically

    def lose_confirmation(path, payload, **kwargs):
        write(path, payload, **kwargs)
        if path.name == epoch_registry.MANIFEST_FILENAME:
            raise OSError("synthetic lost write confirmation")

    monkeypatch.setattr(staging, "write_paper_bytes_atomically", lose_confirmation)
    args = ["--data-root", str(root), "--epoch-id", EPOCH_ID, "--source-commit", SOURCE_COMMIT,
            "--signal-candle-cutoff-ms", "1", "--apply"]
    assert staging.main(args) == 1
    result = json.loads(capsys.readouterr().out)
    path = root / epoch_registry.EPOCHS_DIRECTORY / EPOCH_ID / epoch_registry.MANIFEST_FILENAME
    assert json.loads(path.read_bytes())["status"] == "PREPARED"
    assert latch.read_bytes() == original
    assert not result["ok"] and result["activation_performed"] is False
    assert result["writes_performed"] is None and result["review_required"] is True
    assert result["status"] == "FALCON_PAPER_EPOCH_STAGING_OUTCOME_UNKNOWN_REVIEW_REQUIRED"


def test_cutoff_must_be_explicit_before_any_staging_io(tmp_path):
    root, latch_path, original = _root_with_legacy_latch(tmp_path)

    with pytest.raises(
        staging.EpochPreparationError,
        match="FALCON_PAPER_EPOCH_SIGNAL_CUTOFF_INVALID",
    ):
        staging.inspect_falcon_paper_epoch_staging(
            data_root=root,
            epoch_id=EPOCH_ID,
            source_commit=SOURCE_COMMIT,
        )

    with pytest.raises(
        staging.EpochPreparationError,
        match="FALCON_PAPER_EPOCH_SIGNAL_CUTOFF_INVALID",
    ):
        staging.prepare_falcon_paper_epoch(
            data_root=root,
            epoch_id=EPOCH_ID,
            source_commit=SOURCE_COMMIT,
        )

    assert not (root / epoch_registry.EPOCHS_DIRECTORY).exists()
    assert latch_path.read_bytes() == original

    with pytest.raises(SystemExit) as error:
        staging.main(
            [
                "--data-root",
                str(root),
                "--epoch-id",
                EPOCH_ID,
                "--source-commit",
                SOURCE_COMMIT,
            ]
        )
    assert error.value.code == 2
    assert not (root / epoch_registry.EPOCHS_DIRECTORY).exists()
    assert latch_path.read_bytes() == original


def test_prepared_stage_creates_valid_empty_state_and_preserves_legacy_latch(tmp_path):
    root, latch_path, original = _root_with_legacy_latch(tmp_path)
    cutoff = 1_800_000_000_000
    result = staging.prepare_falcon_paper_epoch(
        data_root=root,
        epoch_id=EPOCH_ID,
        source_commit=SOURCE_COMMIT,
        signal_candle_cutoff_ms=cutoff,
    )

    epoch_dir = root / epoch_registry.EPOCHS_DIRECTORY / EPOCH_ID
    manifest_path = epoch_dir / epoch_registry.MANIFEST_FILENAME
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert result["ok"] is True
    assert result["status"] == "FALCON_PAPER_EPOCH_PREPARED_NOT_ACTIVE"
    assert result["activation_performed"] is False
    assert result["runtime_configuration_changed"] is False
    assert result["legacy_latch_modified"] is False
    assert manifest["status"] == "PREPARED"
    assert manifest["legacy_history_status"] == "QUARANTINED_UNRECONCILED"
    assert manifest["legacy_latch_sha256"] == hashlib.sha256(original).hexdigest()
    assert manifest["source_commit"] == SOURCE_COMMIT
    assert manifest["signal_candle_cutoff_ms"] == cutoff
    assert json.loads(
        (epoch_dir / epoch_registry.EPOCH_STATE_FILES["paper_positions"]).read_text()
    ) == []
    assert json.loads(
        (epoch_dir / epoch_registry.EPOCH_STATE_FILES["paper_seen"]).read_text()
    ) == {}
    assert all(
        (epoch_dir / name).is_file()
        for name in epoch_registry.EPOCH_STATE_FILES.values()
    )
    assert all(
        (epoch_dir / name).stat().st_size == 0
        for name in (
            epoch_registry.EPOCH_STATE_FILES["paper_log"],
            epoch_registry.EPOCH_STATE_FILES["lifecycle_log"],
            epoch_registry.EPOCH_STATE_FILES["outcome_log"],
        )
    )
    stats = json.loads(
        (epoch_dir / epoch_registry.EPOCH_STATE_FILES["outcome_stats"]).read_text()
    )
    assert stats["falcon_paper_epoch_id"] == EPOCH_ID
    assert stats["evaluated_trade_ids"] == []
    epoch_latch = json.loads(
        (epoch_dir / epoch_registry.EPOCH_STATE_FILES["reconciliation_latch"]).read_text()
    )
    assert epoch_latch["reconciliation_required"] is False
    assert epoch_latch["legacy_history_status"] == "QUARANTINED_UNRECONCILED"
    assert latch_path.read_bytes() == original

    with pytest.raises(ValueError, match="FALCON_PAPER_EPOCH_MANIFEST_INVALID"):
        epoch_registry.load_active_falcon_paper_epoch_context(
            EPOCH_ID,
            expected_source_commit=SOURCE_COMMIT,
            data_root=root,
        )
    prepared = epoch_registry.load_prepared_falcon_paper_epoch_registry(
        EPOCH_ID,
        expected_source_commit=SOURCE_COMMIT,
        data_root=root,
        require_empty_registry=True,
    )
    registry = prepared.load_registry_read_only()
    assert registry["open_trades"] == {}
    assert registry["closed_trades"] == []


def test_existing_epoch_is_never_overwritten_or_cleaned_up(tmp_path):
    root, latch_path, original = _root_with_legacy_latch(tmp_path)
    epoch_dir = root / epoch_registry.EPOCHS_DIRECTORY / EPOCH_ID
    epoch_dir.mkdir(parents=True)
    marker = epoch_dir / "operator-marker.txt"
    marker.write_text("preserve", encoding="utf-8")
    with pytest.raises(
        staging.EpochPreparationError, match="FALCON_PAPER_EPOCH_ALREADY_EXISTS"
    ):
        staging.prepare_falcon_paper_epoch(
            data_root=root,
            epoch_id=EPOCH_ID,
            source_commit=SOURCE_COMMIT,
            signal_candle_cutoff_ms=1_800_000_000_000,
        )
    assert marker.read_text(encoding="utf-8") == "preserve"
    assert not (epoch_dir / epoch_registry.MANIFEST_FILENAME).exists()
    assert latch_path.read_bytes() == original


def test_missing_legacy_latch_creates_nothing(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    with pytest.raises(
        staging.EpochPreparationError,
        match="FALCON_PAPER_EPOCH_LEGACY_LATCH_MISSING",
    ):
        staging.prepare_falcon_paper_epoch(
            data_root=root,
            epoch_id=EPOCH_ID,
            source_commit=SOURCE_COMMIT,
            signal_candle_cutoff_ms=1_800_000_000_000,
        )
    assert not (root / epoch_registry.EPOCHS_DIRECTORY).exists()


def test_render_staging_rejects_source_commit_not_running_deploy_before_writes(
    tmp_path, monkeypatch
):
    root, latch_path, original = _root_with_legacy_latch(tmp_path)
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.setenv("RENDER_GIT_COMMIT", "b" * 40)

    with pytest.raises(
        staging.EpochPreparationError,
        match="FALCON_PAPER_EPOCH_RUNTIME_SOURCE_COMMIT_MISMATCH",
    ):
        staging.prepare_falcon_paper_epoch(
            data_root=root,
            epoch_id=EPOCH_ID,
            source_commit=SOURCE_COMMIT,
            signal_candle_cutoff_ms=1_800_000_000_000,
        )

    assert latch_path.read_bytes() == original
    assert not (root / epoch_registry.EPOCHS_DIRECTORY).exists()


def test_partial_render_identity_stops_before_preparing_storage(tmp_path, monkeypatch):
    root, latch, original = _root_with_legacy_latch(tmp_path)
    monkeypatch.delenv("RENDER", raising=False)
    monkeypatch.setenv("RENDER_SERVICE_ID", "synthetic")
    monkeypatch.setenv("RENDER_GIT_COMMIT", "b" * 40)
    for operation in (staging.inspect_falcon_paper_epoch_staging, staging.prepare_falcon_paper_epoch):
        with pytest.raises(staging.EpochPreparationError, match="RUNTIME_SOURCE_COMMIT_MISMATCH"):
            operation(data_root=root, epoch_id=EPOCH_ID, source_commit=SOURCE_COMMIT,
                      signal_candle_cutoff_ms=1)
    assert latch.read_bytes() == original
    assert not (root / epoch_registry.EPOCHS_DIRECTORY).exists()


def test_render_source_commit_match_requires_exact_deployed_sha(monkeypatch):
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.setenv("RENDER_GIT_COMMIT", SOURCE_COMMIT)

    assert epoch_registry.render_source_commit_matches(SOURCE_COMMIT) is True
    assert epoch_registry.render_source_commit_matches("b" * 40) is False

    monkeypatch.delenv("RENDER_GIT_COMMIT")
    assert epoch_registry.render_source_commit_matches(SOURCE_COMMIT) is False


@pytest.mark.parametrize("change", ["clock", "latch", "registry", "manifest", "host"])
def test_preparation_rechecks_proof_before_certifying(tmp_path, monkeypatch, change):
    root, latch, original = _root_with_legacy_latch(tmp_path)
    directory = root / epoch_registry.EPOCHS_DIRECTORY / EPOCH_ID
    manifest = directory / epoch_registry.MANIFEST_FILENAME
    ledger = directory / epoch_registry.REGISTRY_FILENAME
    instant = datetime.now(timezone.utc)
    clock = Mock()
    clock.now.side_effect = [instant, instant - timedelta(seconds=int(change == "clock"))]
    monkeypatch.setattr(staging, "datetime", clock)
    write = staging.write_paper_bytes_atomically

    def inject(path, payload, **kwargs):
        write(path, payload, **kwargs)
        if path == ledger:
            if change == "host":
                monkeypatch.setenv("RENDER_SERVICE_ID", "synthetic")
            if change == "latch":
                latch.write_bytes(original + b" ")
            if change == "registry":
                ledger.write_bytes(b'{"ok":true}')
            if change == "manifest":
                manifest.write_bytes(b'{"other":"writer"}')

    monkeypatch.setattr(staging, "write_paper_bytes_atomically", inject)
    with pytest.raises(staging.EpochPreparationError, match="FALCON_PAPER_EPOCH"):
        staging.prepare_falcon_paper_epoch(
            data_root=root, epoch_id=EPOCH_ID, source_commit=SOURCE_COMMIT, signal_candle_cutoff_ms=1
        )
    assert ledger.is_file()
    if change == "registry":
        assert ledger.read_bytes() == b'{"ok":true}'
    if change == "manifest":
        assert manifest.read_bytes() == b'{"other":"writer"}'
    else:
        assert not manifest.exists()
    assert latch.read_bytes() == (original + b" " if change == "latch" else original)


@pytest.mark.parametrize("target", [
    *epoch_registry.EPOCH_STATE_FILES.values(),
    epoch_registry.REGISTRY_FILENAME, epoch_registry.MANIFEST_FILENAME,
])
def test_staging_never_replaces_racing_writer(tmp_path, monkeypatch, target):
    root, latch, original = _root_with_legacy_latch(tmp_path)
    directory = root / epoch_registry.EPOCHS_DIRECTORY / EPOCH_ID
    other = directory / target
    write = staging.write_paper_bytes_atomically

    def race(path, payload, **kwargs):
        if path == other:
            check = kwargs.get("after_temp_fsync")

            def publish_other():
                if check is not None:
                    check()
                with other.open("xb") as handle:
                    handle.write(b"concurrent")

            kwargs["after_temp_fsync"] = publish_other
        write(path, payload, **kwargs)

    monkeypatch.setattr(staging, "write_paper_bytes_atomically", race)
    with pytest.raises(staging.EpochPreparationError, match="TARGET_FILE_EXISTS"):
        staging.prepare_falcon_paper_epoch(
            data_root=root, epoch_id=EPOCH_ID, source_commit=SOURCE_COMMIT, signal_candle_cutoff_ms=1
        )
    assert other.read_bytes() == b"concurrent"
    assert latch.read_bytes() == original
    assert not list(directory.glob("*.tmp"))
    if target != epoch_registry.MANIFEST_FILENAME:
        assert not (directory / epoch_registry.MANIFEST_FILENAME).exists()


def test_interrupted_stage_leaves_no_manifest_and_does_not_delete_partial_evidence(
    tmp_path, monkeypatch
):
    root, latch_path, original = _root_with_legacy_latch(tmp_path)
    real_write = staging.write_paper_bytes_atomically
    calls = 0

    def fail_during_writes(path, payload, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 3:
            raise OSError("synthetic write failure")
        return real_write(path, payload, **kwargs)

    monkeypatch.setattr(staging, "write_paper_bytes_atomically", fail_during_writes)
    with pytest.raises(
        staging.EpochPreparationError, match="FALCON_PAPER_EPOCH_STATE_WRITE_FAILED"
    ):
        staging.prepare_falcon_paper_epoch(
            data_root=root,
            epoch_id=EPOCH_ID,
            source_commit=SOURCE_COMMIT,
            signal_candle_cutoff_ms=1_800_000_000_000,
        )
    epoch_dir = root / epoch_registry.EPOCHS_DIRECTORY / EPOCH_ID
    assert epoch_dir.is_dir()
    assert not (epoch_dir / epoch_registry.MANIFEST_FILENAME).exists()
    assert latch_path.read_bytes() == original
    assert list(epoch_dir.iterdir())


@pytest.mark.parametrize(
    ("epoch_id", "source_commit", "cutoff"),
    [
        ("../bad", SOURCE_COMMIT, 1),
        (EPOCH_ID, "not-a-commit", 1),
        (EPOCH_ID, SOURCE_COMMIT, True),
        (EPOCH_ID, SOURCE_COMMIT, 0),
    ],
)
def test_invalid_parameters_fail_before_creating_epoch(
    tmp_path, epoch_id, source_commit, cutoff
):
    root, latch_path, original = _root_with_legacy_latch(tmp_path)
    with pytest.raises(staging.EpochPreparationError):
        staging.prepare_falcon_paper_epoch(
            data_root=root,
            epoch_id=epoch_id,
            source_commit=source_commit,
            signal_candle_cutoff_ms=cutoff,
        )
    assert not (root / epoch_registry.EPOCHS_DIRECTORY).exists()
    assert latch_path.read_bytes() == original
