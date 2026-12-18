"""Offline contract tests for the non-activating Falcon PAPER epoch loader."""

import hashlib
import json
import socket
import ast
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

import falcon_paper_epoch_registry as epoch_registry


EXPECTED_COMMIT = "1ecfa8a02c4bb0b9b9bbbdf1fba78f4fb599eab6"
LATCH_TEXT = json.dumps(
    {
        "version": "FALCON_PAPER_PERSISTENCE_LATCH_V1",
        "reconciliation_required": True,
        "reason": "FALCON_ACCEPTED_SIGNAL_RECONCILIATION_REQUIRED",
    },
    separators=(",", ":"),
)
LATCH_DIGEST = hashlib.sha256(LATCH_TEXT.encode("utf-8")).hexdigest()
_FIXTURE_ACTIVATED_AT = "2026-12-09T00:00:00+00:00"
_FIXTURE_ACTIVATED_AT_DT = datetime.fromisoformat(_FIXTURE_ACTIVATED_AT)
_FIXTURE_ACTIVATION_CUTOFF_MS = (
    int(_FIXTURE_ACTIVATED_AT_DT.timestamp()) * 1000
    + _FIXTURE_ACTIVATED_AT_DT.microsecond // 1000
)


def _activate_fixture_manifest(epoch_dir: Path) -> None:
    manifest_path = epoch_dir / epoch_registry.MANIFEST_FILENAME
    manifest_text = manifest_path.read_text(encoding="utf-8")
    manifest = json.loads(manifest_text)
    prior_digest = hashlib.sha256(manifest_text.encode("utf-8")).hexdigest()
    cutoff_ms = _FIXTURE_ACTIVATION_CUTOFF_MS
    redis_namespace_audit = {
        "version": epoch_registry.REDIS_NAMESPACE_AUDIT_VERSION,
        "projection_read": epoch_registry.REDIS_PROJECTION_READ_PROOF,
        "epoch_id": manifest["epoch_id"],
        "key_prefix": f"falcon:paper_epochs:{manifest['epoch_id']}:",
        "status": "EMPTY",
        "key_count": 0,
        "scan_calls": 1,
        "completed_at_utc": _FIXTURE_ACTIVATED_AT,
    }
    manifest["status"] = "ACTIVE"
    manifest["signal_candle_cutoff_ms"] = cutoff_ms
    manifest["activation"] = {
        "version": epoch_registry.ACTIVATION_RECEIPT_VERSION,
        "activated_at_utc": _FIXTURE_ACTIVATED_AT,
        "pre_activation_manifest_sha256": prior_digest,
        "signal_candle_cutoff_ms": cutoff_ms,
        "redis_namespace_audit": redis_namespace_audit,
        "epoch_id_confirmation": manifest["epoch_id"],
        "source_commit_confirmation": manifest["source_commit"],
    }
    (epoch_dir / epoch_registry.ACTIVATION_RECEIPT_FILENAME).write_text(
        json.dumps({
            "version": epoch_registry.ACTIVATION_RECEIPT_VERSION,
            "epoch_id": manifest["epoch_id"],
            "source_commit": manifest["source_commit"],
            "legacy_latch_sha256": manifest["legacy_latch_sha256"],
            "pre_activation_manifest_sha256": prior_digest,
            "activated_at_utc": _FIXTURE_ACTIVATED_AT,
            "signal_candle_cutoff_ms": cutoff_ms,
            "redis_namespace_audit": redis_namespace_audit,
            "epoch_id_confirmation": manifest["epoch_id"],
            "source_commit_confirmation": manifest["source_commit"],
        }),
        encoding="utf-8",
    )
    (epoch_dir / epoch_registry.ACTIVATION_ATTEMPT_FILENAME).write_text(
        json.dumps({
            "version": epoch_registry.ACTIVATION_RECEIPT_VERSION,
            "epoch_id": manifest["epoch_id"],
            "source_commit": manifest["source_commit"],
            "pre_activation_manifest_sha256": prior_digest,
            "status": "ACTIVE",
        }),
        encoding="utf-8",
    )
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")


def _deny_network(*_args, **_kwargs):
    raise AssertionError("network access is forbidden in this test")


socket.socket.connect = _deny_network
socket.socket.connect_ex = _deny_network
socket.create_connection = _deny_network


def _write_prepared_epoch(
    root: Path,
    epoch_id: str,
    *,
    source_commit=EXPECTED_COMMIT,
    status="PREPARED",
):
    (root / epoch_registry.LEGACY_LATCH_FILENAME).write_text(
        LATCH_TEXT, encoding="utf-8"
    )
    epoch_dir = root / "paper_epochs" / epoch_id
    epoch_dir.mkdir(parents=True)
    manifest = {
        "version": epoch_registry.MANIFEST_VERSION,
        "epoch_id": epoch_id,
        "status": status,
        "legacy_history_status": "QUARANTINED_UNRECONCILED",
        "legacy_latch_sha256": LATCH_DIGEST,
        "source_commit": source_commit,
        "signal_candle_cutoff_ms": 1786281300000,
        "prepared_at_utc": _FIXTURE_ACTIVATED_AT,
    }
    (epoch_dir / epoch_registry.MANIFEST_FILENAME).write_text(
        json.dumps(manifest), encoding="utf-8"
    )
    (epoch_dir / epoch_registry.REGISTRY_FILENAME).write_text(
        json.dumps({
            "ok": True, "updated_at": _FIXTURE_ACTIVATED_AT,
            "version": "2026-07-11-TRADE-REGISTRY-V1.2-CLOSED-TRADE-RECONCILIATION",
            "open_trades": {}, "closed_trades": [],
        }), encoding="utf-8"
    )
    if status == "ACTIVE":
        _activate_fixture_manifest(epoch_dir)
    return epoch_dir


def test_missing_epoch_is_not_created(tmp_path):
    with pytest.raises(FileNotFoundError, match="EPOCH_DIRECTORY_MISSING"):
        epoch_registry.load_prepared_falcon_paper_epoch_registry(
            "epoch-001", expected_source_commit=EXPECTED_COMMIT, data_root=tmp_path
        )
    assert not (tmp_path / "paper_epochs").exists()


@pytest.mark.parametrize("epoch_id", ["../legacy", "..", "UPPER-001", "a", "x" * 65])
def test_invalid_epoch_id_fails_before_path_access(tmp_path, epoch_id):
    with pytest.raises(ValueError, match="EPOCH_ID_INVALID"):
        epoch_registry.load_prepared_falcon_paper_epoch_registry(
            epoch_id, expected_source_commit=EXPECTED_COMMIT, data_root=tmp_path
        )
    assert list(tmp_path.iterdir()) == []


def test_manifest_missing_does_not_create_registry(tmp_path):
    epoch_dir = tmp_path / "paper_epochs" / "epoch-002"
    epoch_dir.mkdir(parents=True)
    with pytest.raises(FileNotFoundError, match="MANIFEST_MISSING"):
        epoch_registry.load_prepared_falcon_paper_epoch_registry(
            "epoch-002", expected_source_commit=EXPECTED_COMMIT, data_root=tmp_path
        )
    assert not (epoch_dir / epoch_registry.REGISTRY_FILENAME).exists()


def test_registry_missing_fails_closed_without_legacy_fallback(tmp_path):
    epoch_dir = tmp_path / "paper_epochs" / "epoch-003"
    epoch_dir.mkdir(parents=True)
    manifest = {
        "version": epoch_registry.MANIFEST_VERSION,
        "epoch_id": "epoch-003",
        "status": "PREPARED",
        "legacy_history_status": "QUARANTINED_UNRECONCILED",
        "legacy_latch_sha256": LATCH_DIGEST,
        "source_commit": EXPECTED_COMMIT,
    }
    (epoch_dir / epoch_registry.MANIFEST_FILENAME).write_text(
        json.dumps(manifest), encoding="utf-8"
    )
    with pytest.raises(FileNotFoundError, match="REGISTRY_MISSING"):
        epoch_registry.load_prepared_falcon_paper_epoch_registry(
            "epoch-003", expected_source_commit=EXPECTED_COMMIT, data_root=tmp_path
        )
    assert not (epoch_dir / epoch_registry.REGISTRY_FILENAME).exists()


@pytest.mark.parametrize(
    "registry_payload",
    [
        {"open_trades": {"legacy-id": {"bot": "FALCON"}}, "closed_trades": []},
        {"open_trades": {}, "closed_trades": [{"bot": "FALCON"}]},
        {},
        {"open_trades": {}},
        {"closed_trades": []},
        {"open_trades": {}, "closed_trades": {}},
    ],
)
def test_initial_staging_validation_rejects_any_existing_trade_history(
    tmp_path, registry_payload
):
    epoch_dir = _write_prepared_epoch(tmp_path, "epoch-not-empty")
    registry_path = epoch_dir / epoch_registry.REGISTRY_FILENAME
    registry_path.write_text(json.dumps(registry_payload), encoding="utf-8")
    before = registry_path.read_bytes()

    with pytest.raises(ValueError, match="EPOCH_REGISTRY_NOT_EMPTY"):
        epoch_registry.load_prepared_falcon_paper_epoch_registry(
            "epoch-not-empty",
            expected_source_commit=EXPECTED_COMMIT,
            data_root=tmp_path,
            require_empty_registry=True,
        )

    assert registry_path.read_bytes() == before


def test_runtime_reload_accepts_trades_written_by_the_same_epoch(tmp_path):
    _write_prepared_epoch(tmp_path, "epoch-reload")
    module = epoch_registry.load_prepared_falcon_paper_epoch_registry(
        "epoch-reload", expected_source_commit=EXPECTED_COMMIT, data_root=tmp_path
    )
    result = module.register_open_trade(
        bot="FALCON",
        symbol="BTCUSDT",
        side="LONG",
        entry=100,
        setup="PAPER_RELOAD",
        qty=1,
        execution_mode="PAPER",
        metadata={"paper_epoch_id": "epoch-reload"},
    )
    assert result["ok"] is True

    epoch_registry._MODULE_CACHE.clear()
    reloaded = epoch_registry.load_prepared_falcon_paper_epoch_registry(
        "epoch-reload", expected_source_commit=EXPECTED_COMMIT, data_root=tmp_path
    )
    assert reloaded.load_registry_read_only()["open_trades"]
    with pytest.raises(ValueError, match="EPOCH_REGISTRY_NOT_EMPTY"):
        epoch_registry.load_prepared_falcon_paper_epoch_registry(
            "epoch-reload",
            expected_source_commit=EXPECTED_COMMIT,
            data_root=tmp_path,
            require_empty_registry=True,
        )


def test_missing_legacy_latch_fails_closed(tmp_path):
    epoch_dir = _write_prepared_epoch(tmp_path, "epoch-latch-missing")
    (tmp_path / epoch_registry.LEGACY_LATCH_FILENAME).unlink()
    with pytest.raises(FileNotFoundError, match="LEGACY_LATCH_MISSING"):
        epoch_registry.load_prepared_falcon_paper_epoch_registry(
            "epoch-latch-missing",
            expected_source_commit=EXPECTED_COMMIT,
            data_root=tmp_path,
        )
    assert (epoch_dir / epoch_registry.REGISTRY_FILENAME).is_file()


@pytest.mark.parametrize(
    "latch_payload",
    [
        {"version": "WRONG", "reconciliation_required": True},
        {
            "version": "FALCON_PAPER_PERSISTENCE_LATCH_V1",
            "reconciliation_required": False,
        },
    ],
)
def test_legacy_latch_must_be_valid_and_still_required(tmp_path, latch_payload):
    epoch_dir = _write_prepared_epoch(tmp_path, "epoch-latch-invalid")
    latch_text = json.dumps(latch_payload, separators=(",", ":"))
    (tmp_path / epoch_registry.LEGACY_LATCH_FILENAME).write_text(
        latch_text, encoding="utf-8"
    )
    manifest_path = epoch_dir / epoch_registry.MANIFEST_FILENAME
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["legacy_latch_sha256"] = hashlib.sha256(
        latch_text.encode("utf-8")
    ).hexdigest()
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(ValueError, match="LEGACY_LATCH_INVALID"):
        epoch_registry.load_prepared_falcon_paper_epoch_registry(
            "epoch-latch-invalid",
            expected_source_commit=EXPECTED_COMMIT,
            data_root=tmp_path,
        )


@pytest.mark.parametrize(
    "field,value,error",
    [
        ("status", "ACTIVE", "MANIFEST_INVALID"),
        ("legacy_history_status", "RECONCILED", "MANIFEST_INVALID"),
        ("legacy_latch_sha256", "not-a-digest", "MANIFEST_INVALID"),
        ("legacy_latch_sha256", "b" * 64, "LEGACY_LATCH_MISMATCH"),
        ("source_commit", "b" * 40, "SOURCE_COMMIT_MISMATCH"),
        ("signal_candle_cutoff_ms", True, "SIGNAL_CUTOFF_INVALID"),
        ("signal_candle_cutoff_ms", "1786281300000", "SIGNAL_CUTOFF_INVALID"),
        ("signal_candle_cutoff_ms", 0, "SIGNAL_CUTOFF_INVALID"),
    ],
)
def test_manifest_mismatch_fails_closed(tmp_path, field, value, error):
    epoch_dir = _write_prepared_epoch(tmp_path, "epoch-004")
    manifest_path = epoch_dir / epoch_registry.MANIFEST_FILENAME
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest[field] = value
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises((ValueError, OSError), match=error):
        epoch_registry.load_prepared_falcon_paper_epoch_registry(
            "epoch-004", expected_source_commit=EXPECTED_COMMIT, data_root=tmp_path
        )


def test_two_epoch_registries_remain_isolated(tmp_path):
    _write_prepared_epoch(tmp_path, "epoch-alpha")
    _write_prepared_epoch(tmp_path, "epoch-bravo")
    alpha = epoch_registry.load_prepared_falcon_paper_epoch_registry(
        "epoch-alpha", expected_source_commit=EXPECTED_COMMIT, data_root=tmp_path
    )
    bravo = epoch_registry.load_prepared_falcon_paper_epoch_registry(
        "epoch-bravo", expected_source_commit=EXPECTED_COMMIT, data_root=tmp_path
    )

    alpha_result = alpha.register_open_trade(
        bot="FALCON",
        symbol="BTCUSDT",
        side="LONG",
        entry=100,
        setup="PAPER_ALPHA",
        qty=1,
        execution_mode="PAPER",
        metadata={"paper_epoch_id": "epoch-alpha"},
    )
    bravo_result = bravo.register_open_trade(
        bot="FALCON",
        symbol="BTCUSDT",
        side="LONG",
        entry=100,
        setup="PAPER_BRAVO",
        qty=1,
        execution_mode="PAPER",
        metadata={"paper_epoch_id": "epoch-bravo"},
    )
    assert alpha_result["ok"] is True
    assert bravo_result["ok"] is True
    assert alpha.TRADE_REGISTRY_FILE != bravo.TRADE_REGISTRY_FILE
    assert alpha.TRADE_REGISTRY_LEGACY_FILE == alpha.TRADE_REGISTRY_FILE
    assert bravo.TRADE_REGISTRY_LEGACY_FILE == bravo.TRADE_REGISTRY_FILE
    assert len(alpha.load_registry_read_only()["open_trades"]) == 1
    assert len(bravo.load_registry_read_only()["open_trades"]) == 1
    assert list((tmp_path / "paper_epochs" / "epoch-alpha").glob("*"))
    assert list((tmp_path / "paper_epochs" / "epoch-bravo").glob("*"))


def test_load_validates_current_latch_and_does_not_write_registry(tmp_path):
    epoch_dir = _write_prepared_epoch(tmp_path, "epoch-read-only")
    registry_path = epoch_dir / epoch_registry.REGISTRY_FILENAME
    manifest_path = epoch_dir / epoch_registry.MANIFEST_FILENAME
    registry_before = registry_path.read_bytes()
    manifest_before = manifest_path.read_bytes()

    loaded = epoch_registry.load_prepared_falcon_paper_epoch_registry(
        "epoch-read-only",
        expected_source_commit=EXPECTED_COMMIT,
        data_root=tmp_path,
    )
    loaded_again = epoch_registry.load_prepared_falcon_paper_epoch_registry(
        "epoch-read-only",
        expected_source_commit=EXPECTED_COMMIT,
        data_root=tmp_path,
    )

    assert loaded is loaded_again
    assert loaded.TRADE_REGISTRY_FILE == str(registry_path.resolve())
    assert registry_path.read_bytes() == registry_before
    assert manifest_path.read_bytes() == manifest_before


def test_active_context_requires_explicit_active_manifest_and_resolves_isolated_paths(
    tmp_path,
):
    epoch_id = "epoch-active"
    epoch_dir = _write_prepared_epoch(tmp_path, epoch_id)
    with pytest.raises(ValueError, match="MANIFEST_INVALID"):
        epoch_registry.load_active_falcon_paper_epoch_context(
            epoch_id,
            expected_source_commit=EXPECTED_COMMIT,
            data_root=tmp_path,
        )

    manifest_path = epoch_dir / epoch_registry.MANIFEST_FILENAME
    _activate_fixture_manifest(epoch_dir)
    registry_before = (epoch_dir / epoch_registry.REGISTRY_FILENAME).read_bytes()
    latch_before = (tmp_path / epoch_registry.LEGACY_LATCH_FILENAME).read_bytes()

    context = epoch_registry.load_active_falcon_paper_epoch_context(
        epoch_id,
        expected_source_commit=EXPECTED_COMMIT,
        data_root=tmp_path,
        require_empty_registry=True,
    )

    assert context.epoch_id == epoch_id
    assert context.signal_candle_cutoff_ms == _FIXTURE_ACTIVATION_CUTOFF_MS
    assert context.epoch_dir == epoch_dir.resolve()
    assert context.registry.TRADE_REGISTRY_FILE == str(
        (epoch_dir / epoch_registry.REGISTRY_FILENAME).resolve()
    )
    assert context.state_path("paper_positions") == (
        epoch_dir / "paper_integrated_positions.json"
    )
    assert context.redis_key("falcon:positions") == (
        f"falcon:paper_epochs:{epoch_id}:positions"
    )
    with pytest.raises(ValueError, match="STATE_NAME_INVALID"):
        context.state_path("../../trade_registry")
    with pytest.raises(ValueError, match="REDIS_KEY_NOT_ISOLATABLE"):
        context.redis_key("falcon:terminal_stop_emergency_recovery:v1")
    assert not context.state_path("paper_positions").exists()
    assert (epoch_dir / epoch_registry.REGISTRY_FILENAME).read_bytes() == registry_before
    assert (tmp_path / epoch_registry.LEGACY_LATCH_FILENAME).read_bytes() == latch_before


@pytest.mark.parametrize("artifact", ["manifest", "receipt"])
def test_active_context_rejects_v1_activation_artifacts_without_mutation(
    tmp_path, artifact
):
    epoch_id = f"epoch-v1-{artifact}"
    epoch_dir = _write_prepared_epoch(tmp_path, epoch_id)
    _activate_fixture_manifest(epoch_dir)
    manifest_path = epoch_dir / epoch_registry.MANIFEST_FILENAME
    receipt_path = epoch_dir / epoch_registry.ACTIVATION_RECEIPT_FILENAME
    target_path = manifest_path if artifact == "manifest" else receipt_path
    target = json.loads(target_path.read_text(encoding="utf-8"))
    if artifact == "manifest":
        target["activation"]["version"] = "FALCON_PAPER_EPOCH_ACTIVATION_V1"
    else:
        target["version"] = "FALCON_PAPER_EPOCH_ACTIVATION_V1"
    target_path.write_text(json.dumps(target), encoding="utf-8")

    artifacts_before = {
        path.name: path.read_bytes()
        for path in (
            manifest_path,
            receipt_path,
            epoch_dir / epoch_registry.ACTIVATION_ATTEMPT_FILENAME,
            epoch_dir / epoch_registry.REGISTRY_FILENAME,
            tmp_path / epoch_registry.LEGACY_LATCH_FILENAME,
        )
    }

    with pytest.raises(ValueError, match="ACTIVATION_RECEIPT_INVALID"):
        epoch_registry.load_active_falcon_paper_epoch_context(
            epoch_id,
            expected_source_commit=EXPECTED_COMMIT,
            data_root=tmp_path,
        )

    assert {
        path.name: path.read_bytes()
        for path in (
            manifest_path,
            receipt_path,
            epoch_dir / epoch_registry.ACTIVATION_ATTEMPT_FILENAME,
            epoch_dir / epoch_registry.REGISTRY_FILENAME,
            tmp_path / epoch_registry.LEGACY_LATCH_FILENAME,
        )
    } == artifacts_before


@pytest.mark.parametrize("case", ["legacy", "missing", "wrong"])
def test_active_epoch_refuses_incomplete_redis_proof_even_if_receipts_agree(tmp_path, case):
    name = "epoch-audit-proof"
    directory = _write_prepared_epoch(tmp_path, name)
    _activate_fixture_manifest(directory)
    for filename in (epoch_registry.MANIFEST_FILENAME, epoch_registry.ACTIVATION_RECEIPT_FILENAME):
        path = directory / filename
        body = json.loads(path.read_bytes())
        audit = body.get("activation", body)["redis_namespace_audit"]
        if case == "legacy":
            audit["version"] = "FALCON_PAPER_EPOCH_REDIS_NAMESPACE_AUDIT_V1"
        if case != "wrong":
            del audit["projection_read"]
        else:
            audit["projection_read"] = "SCAN_ONLY"
        path.write_bytes(json.dumps(body).encode())
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    with pytest.raises(ValueError, match="REDIS_NAMESPACE_AUDIT_INVALID"):
        epoch_registry.load_active_falcon_paper_epoch_context(
            name, expected_source_commit=EXPECTED_COMMIT, data_root=tmp_path
        )
    assert before == {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}


@pytest.mark.parametrize("key_count", [False, True, 0.0, "0", None, 1])
def test_redis_namespace_audit_rejects_non_exact_zero_key_count(key_count):
    audit = {
        "version": epoch_registry.REDIS_NAMESPACE_AUDIT_VERSION,
        "projection_read": epoch_registry.REDIS_PROJECTION_READ_PROOF,
        "epoch_id": "epoch-audit-type",
        "key_prefix": "falcon:paper_epochs:epoch-audit-type:",
        "status": "EMPTY",
        "key_count": key_count,
        "scan_calls": 1,
        "completed_at_utc": _FIXTURE_ACTIVATED_AT,
    }

    with pytest.raises(ValueError, match="REDIS_NAMESPACE_AUDIT_INVALID"):
        epoch_registry._validate_redis_namespace_audit(audit, "epoch-audit-type")


@pytest.mark.parametrize("scan_calls", [0, 65, 1000])
def test_redis_namespace_audit_rejects_scan_count_outside_budget(scan_calls):
    audit = {
        "version": epoch_registry.REDIS_NAMESPACE_AUDIT_VERSION,
        "projection_read": epoch_registry.REDIS_PROJECTION_READ_PROOF,
        "epoch_id": "epoch-audit-budget",
        "key_prefix": "falcon:paper_epochs:epoch-audit-budget:",
        "status": "EMPTY",
        "key_count": 0,
        "scan_calls": scan_calls,
        "completed_at_utc": _FIXTURE_ACTIVATED_AT,
    }

    with pytest.raises(ValueError, match="REDIS_NAMESPACE_AUDIT_INVALID"):
        epoch_registry._validate_redis_namespace_audit(audit, "epoch-audit-budget")


@pytest.mark.parametrize(
    "case,code",
    [
        ("second-active", "OTHER_ACTIVE_EPOCH_EXISTS"),
        ("receipt", "ACTIVATION_LOCKED_FOR_REVIEW"),
        ("attempt", "ACTIVATION_LOCKED_FOR_REVIEW"),
        ("bad-id", "DIRECTORY_REVIEW_REQUIRED"),
        ("bad-status", "DIRECTORY_REVIEW_REQUIRED"),
        ("partial-activation", "DIRECTORY_REVIEW_REQUIRED"),
        ("missing-manifest", "DIRECTORY_REVIEW_REQUIRED"),
        ("broken-json", "DIRECTORY_REVIEW_REQUIRED"),
        ("stray-file", "DIRECTORY_REVIEW_REQUIRED"),
    ],
)
def test_active_reload_checks_siblings_before_reusing_registry(tmp_path, case, code):
    load = epoch_registry.load_active_falcon_paper_epoch_context
    args = dict(expected_source_commit=EXPECTED_COMMIT, data_root=tmp_path)
    first = _write_prepared_epoch(tmp_path, "epoch-first", status="ACTIVE")
    initial = load(first.name, **args)
    sibling = _write_prepared_epoch(tmp_path, "epoch-other", source_commit="b" * 40)
    assert load(first.name, **args).registry is initial.registry
    path = sibling / epoch_registry.MANIFEST_FILENAME
    if case == "second-active":
        _activate_fixture_manifest(sibling)
    elif case == "receipt":
        (sibling / epoch_registry.ACTIVATION_RECEIPT_FILENAME).write_bytes(b"{}")
    elif case == "attempt":
        (sibling / epoch_registry.ACTIVATION_ATTEMPT_FILENAME).write_bytes(b"{}")
    elif case == "missing-manifest":
        (first.parent / "epoch-partial").mkdir()
    elif case == "broken-json":
        path.write_bytes(b"{")
    elif case == "stray-file":
        (first.parent / "unexpected").write_bytes(b"")
    else:
        data = json.loads(path.read_text(encoding="utf-8"))
        data.update({
            "bad-id": {"epoch_id": first.name},
            "bad-status": {"status": []},
            "partial-activation": {"activation": {}},
        }[case])
        path.write_text(json.dumps(data), encoding="utf-8")

    def snapshot():
        return {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}

    before = snapshot()
    with pytest.raises(ValueError, match=code):
        load(first.name, **args)
    if case == "second-active":
        with pytest.raises(ValueError, match=code):
            load(sibling.name, expected_source_commit="b" * 40, data_root=tmp_path)
    assert snapshot() == before


def test_active_context_rejects_interrupted_activation_attempt(tmp_path):
    epoch_id = "epoch-interrupted-attempt"
    epoch_dir = _write_prepared_epoch(tmp_path, epoch_id)
    _activate_fixture_manifest(epoch_dir)
    attempt_path = epoch_dir / epoch_registry.ACTIVATION_ATTEMPT_FILENAME
    attempt = json.loads(attempt_path.read_text(encoding="utf-8"))
    attempt["status"] = "ACTIVATION_IN_PROGRESS_REVIEW_IF_PRESENT"
    attempt_path.write_text(json.dumps(attempt), encoding="utf-8")

    with pytest.raises(ValueError, match="ACTIVATION_REVIEW_REQUIRED"):
        epoch_registry.load_active_falcon_paper_epoch_context(
            epoch_id,
            expected_source_commit=EXPECTED_COMMIT,
            data_root=tmp_path,
        )


def test_active_context_rejects_uncleared_global_activation_guard(tmp_path):
    epoch_id = "epoch-global-activation-guard"
    epoch_dir = _write_prepared_epoch(tmp_path, epoch_id)
    _activate_fixture_manifest(epoch_dir)
    with pytest.raises(ValueError, match="ACTIVATION_GUARD_MISSING"):
        epoch_registry.load_active_falcon_paper_epoch_context(
            epoch_id, expected_source_commit=EXPECTED_COMMIT,
            data_root=tmp_path, _allow_activation_guarded_state=True,
        )
    guard = tmp_path / epoch_registry.EPOCHS_DIRECTORY / (
        epoch_registry.GLOBAL_ACTIVATION_GUARD_FILENAME
    )
    guard.write_text("review required", encoding="utf-8")

    with pytest.raises(ValueError, match="ACTIVATION_REVIEW_REQUIRED"):
        epoch_registry.load_active_falcon_paper_epoch_context(
            epoch_id,
            expected_source_commit=EXPECTED_COMMIT,
            data_root=tmp_path,
        )


@pytest.mark.parametrize(
    ("legacy_key", "epoch_suffix"),
    [
        ("falcon:management_alert_guard:v1", "management_alert_guard_v1"),
        (
            "falcon:central_only_reconcile:tombstones:v1",
            "central_only_reconcile_tombstones_v1",
        ),
    ],
)
def test_paper_auxiliary_keys_are_epoch_namespaced(
    tmp_path, legacy_key, epoch_suffix
):
    epoch_dir = _write_prepared_epoch(tmp_path, "epoch-global-guards")
    _activate_fixture_manifest(epoch_dir)
    context = epoch_registry.load_active_falcon_paper_epoch_context(
        "epoch-global-guards",
        expected_source_commit=EXPECTED_COMMIT,
        data_root=tmp_path,
    )

    assert context.redis_key(legacy_key) == (
        f"falcon:paper_epochs:epoch-global-guards:{epoch_suffix}"
    )


@pytest.mark.parametrize(
    "legacy_key",
    [
        "falcon:daily_summary_sent",
        "falcon:monthly_summary_sent",
    ],
)
def test_telegram_summary_dedup_markers_remain_global_across_epochs(
    tmp_path, legacy_key
):
    epoch_dir = _write_prepared_epoch(tmp_path, "epoch-global-dedup")
    _activate_fixture_manifest(epoch_dir)
    context = epoch_registry.load_active_falcon_paper_epoch_context(
        "epoch-global-dedup",
        expected_source_commit=EXPECTED_COMMIT,
        data_root=tmp_path,
    )

    with pytest.raises(ValueError, match="REDIS_KEY_NOT_ISOLATABLE"):
        context.redis_key(legacy_key)


@pytest.mark.parametrize(
    "legacy_key",
    [
        "falcon:terminal_stop_emergency_lifecycle_lock:v2:incident-1",
        "falcon:client_order_id_ledger:v1",
        "falcon:initial_stop_failure_containment:v1:live_entries_lock",
        "falcon:engine_unknown_terminal_recovery:v1:ack_required",
    ],
)
def test_account_and_live_interlocks_are_not_epoch_namespaced(tmp_path, legacy_key):
    epoch_dir = _write_prepared_epoch(tmp_path, "epoch-live-guards")
    _activate_fixture_manifest(epoch_dir)
    context = epoch_registry.load_active_falcon_paper_epoch_context(
        "epoch-live-guards",
        expected_source_commit=EXPECTED_COMMIT,
        data_root=tmp_path,
    )

    with pytest.raises(ValueError, match="REDIS_KEY_NOT_ISOLATABLE"):
        context.redis_key(legacy_key)


def test_falcon_runtime_epoch_key_map_routes_only_declared_paper_keys():
    source_path = Path(__file__).resolve().parents[1] / "bots" / "falcon.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "_falcon_paper_epoch_redis_key_map"
    )
    module = ast.Module(body=[function], type_ignores=[])
    namespace = {
        "EPOCH_REDIS_KEYS": epoch_registry.EPOCH_REDIS_KEYS,
        "POSITIONS_KEY": "falcon:positions",
        "SIGNALS_KEY": "falcon:signals",
        "TRADES_KEY": "falcon:trades",
        "EVENTS_KEY": "falcon:events",
        "FUNNEL_KEY": "falcon:funnel",
        "LAST_CANDLES_KEY": "falcon:last_scanned_candles_by_symbol",
        "COOLDOWN_KEY": "falcon:cooldowns",
        "DAILY_SUMMARY_KEY": "falcon:daily_summary_sent",
        "MONTHLY_SUMMARY_KEY": "falcon:monthly_summary_sent",
        "FALCON_MANAGEMENT_ALERT_GUARD_KEY": "falcon:management_alert_guard:v1",
        "FALCON_CENTRAL_ONLY_TOMBSTONES_KEY": (
            "falcon:central_only_reconcile:tombstones:v1"
        ),
        "ValueError": ValueError,
    }
    exec(compile(module, str(source_path), "exec"), namespace)

    make_map = namespace["_falcon_paper_epoch_redis_key_map"]
    prefix = "falcon:paper_epochs:epoch-test:"
    mapped = make_map(SimpleNamespace(
        epoch_id="epoch-test",
        redis_key=lambda key: prefix + epoch_registry.EPOCH_REDIS_KEYS[key],
    ))
    for wrong_key in ("falcon:paper_epochs:foreign:events", prefix + "signals"):
        with pytest.raises(ValueError, match="REDIS_NAMESPACE_INVALID"):
            make_map(SimpleNamespace(
                epoch_id="epoch-test",
                redis_key=lambda key: wrong_key if key == "falcon:events" else mapped[key],
            ))

    assert set(mapped) == {
        "falcon:positions",
        "falcon:signals",
        "falcon:trades",
        "falcon:events",
        "falcon:funnel",
        "falcon:last_scanned_candles_by_symbol",
        "falcon:cooldowns",
        "falcon:management_alert_guard:v1",
        "falcon:central_only_reconcile:tombstones:v1",
    }
    assert all(value.startswith("falcon:paper_epochs:") for value in mapped.values())


def test_falcon_redis_key_inventory_requires_explicit_epoch_classification():
    source_path = Path(__file__).resolve().parents[1] / "bots" / "falcon.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    literal_keys = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target = node.targets[0]
        value = node.value
        if (
            isinstance(target, ast.Name)
            and target.id.endswith(("_KEY", "_PREFIX"))
            and isinstance(value, ast.Constant)
            and isinstance(value.value, str)
            and value.value.startswith("falcon:")
        ):
            literal_keys[target.id] = value.value

    expected_literal_keys = {
        "POSITIONS_KEY": "falcon:positions",
        "SIGNALS_KEY": "falcon:signals",
        "TRADES_KEY": "falcon:trades",
        "EVENTS_KEY": "falcon:events",
        "COOLDOWN_KEY": "falcon:cooldowns",
        "DAILY_SUMMARY_KEY": "falcon:daily_summary_sent",
        "MONTHLY_SUMMARY_KEY": "falcon:monthly_summary_sent",
        "LAST_CANDLES_KEY": "falcon:last_scanned_candles_by_symbol",
        "FUNNEL_KEY": "falcon:funnel",
        "FALCON_MANAGEMENT_ALERT_GUARD_KEY": "falcon:management_alert_guard:v1",
        "FALCON_CENTRAL_ONLY_TOMBSTONES_KEY": (
            "falcon:central_only_reconcile:tombstones:v1"
        ),
        "FALCON_TERMINAL_STOP_RECOVERY_KEY": (
            "falcon:terminal_stop_emergency_recovery:v1"
        ),
        "FALCON_TERMINAL_STOP_LIFECYCLE_LOCK_PREFIX": (
            "falcon:terminal_stop_emergency_lifecycle_lock:v2"
        ),
        "FALCON_INITIAL_STOP_FAILURE_LIVE_ENTRIES_LOCK_KEY": (
            "falcon:initial_stop_failure_containment:v1:live_entries_lock"
        ),
        "FALCON_TERMINAL_ACK_REQUIRED_KEY": (
            "falcon:engine_unknown_terminal_recovery:v1:ack_required"
        ),
    }
    assert literal_keys == expected_literal_keys

    epoch_paper_key_names = {
        "POSITIONS_KEY",
        "SIGNALS_KEY",
        "TRADES_KEY",
        "EVENTS_KEY",
        "COOLDOWN_KEY",
        "LAST_CANDLES_KEY",
        "FUNNEL_KEY",
        "FALCON_MANAGEMENT_ALERT_GUARD_KEY",
        "FALCON_CENTRAL_ONLY_TOMBSTONES_KEY",
    }
    assert set(epoch_registry.EPOCH_REDIS_KEYS) == {
        expected_literal_keys[name] for name in epoch_paper_key_names
    }
    assert not set(epoch_registry.EPOCH_REDIS_KEYS).intersection(
        expected_literal_keys[name]
        for name in expected_literal_keys.keys() - epoch_paper_key_names
    )


@pytest.mark.parametrize(
    "relative_path",
    [
        "bots/falcon.py",
        "paper_executor_integrated.py",
        "paper_lifecycle.py",
        "outcome_evaluator.py",
    ],
)
def test_falcon_paper_runtime_does_not_bypass_redis_wrappers(relative_path):
    source_path = Path(__file__).resolve().parents[1] / relative_path
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    redis_methods = {
        "get",
        "set",
        "lpush",
        "rpush",
        "lrange",
        "delete",
        "expire",
        "hset",
        "hget",
        "pipeline",
        "incr",
        "sadd",
        "smembers",
        "exists",
    }
    direct_calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in redis_methods
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id in {"redis", "redis_client"}
    ]
    assert direct_calls == []


@pytest.mark.parametrize("status", ("PREPARED", "ACTIVE"))
def test_lost_selectors_do_not_infer_epoch_or_restore_legacy(monkeypatch, tmp_path, status):
    monkeypatch.delenv(epoch_registry.EPOCH_ID_ENV, raising=False)
    monkeypatch.delenv(epoch_registry.EPOCH_SOURCE_COMMIT_ENV, raising=False)
    _write_prepared_epoch(tmp_path, "orphan", status=status)
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    assert epoch_registry.falcon_paper_epoch_isolation_required(data_root=tmp_path)
    with pytest.raises(ValueError, match="FALCON_PAPER_EPOCH_SELECTORS_REQUIRED"):
        epoch_registry.load_configured_active_falcon_paper_epoch_context(data_root=tmp_path)
    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before


@pytest.mark.parametrize("marker", ["RENDER_SERVICE_ID", "RENDER_INSTANCE_ID", "RENDER_GIT_COMMIT"])
def test_lost_host_flag_and_selectors_never_route_to_legacy(tmp_path, monkeypatch, marker):
    for key in (epoch_registry.EPOCH_ID_ENV, epoch_registry.EPOCH_SOURCE_COMMIT_ENV, "RENDER"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv(marker, "synthetic")
    assert epoch_registry.falcon_paper_epoch_isolation_required(data_root=tmp_path)
    with pytest.raises(ValueError, match="FALCON_PAPER_EPOCH_SELECTORS_REQUIRED"):
        epoch_registry.load_configured_active_falcon_paper_epoch_context(data_root=tmp_path)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("root,central,fallback,blocked", [
    ("/data/other", "/data/other", None, True),
    (None, None, "/data/other", True),
    ("/data", "/data/other", None, True),
    ("/data/other", "/data", None, True),
    ("/data", "/data", "/data/ignored", False),
])
def test_hosted_without_selectors_requires_canonical_root(monkeypatch, root, central, fallback, blocked):
    for key in (epoch_registry.EPOCH_ID_ENV, epoch_registry.EPOCH_SOURCE_COMMIT_ENV,
                "CENTRAL_DATA_DIR", "DATA_DIR"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.setenv("RENDER_GIT_COMMIT", EXPECTED_COMMIT)
    if central:
        monkeypatch.setenv("CENTRAL_DATA_DIR", central)
    if fallback:
        monkeypatch.setenv("DATA_DIR", fallback)
    monkeypatch.setattr(epoch_registry, "paper_data_mount_verified", lambda path: True)
    original = Path.lstat

    def empty_disk(path, *args, **kwargs):
        if path.name == "paper_epochs":
            raise FileNotFoundError
        return original(path, *args, **kwargs)

    with monkeypatch.context() as fs:
        fs.setattr(Path, "lstat", empty_disk)
        fs.setattr(Path, "is_symlink", lambda path: False)
        assert epoch_registry.falcon_paper_epoch_isolation_required(data_root=root) is blocked
        if blocked:
            with pytest.raises(ValueError, match="FALCON_PAPER_EPOCH_SELECTORS_REQUIRED"):
                epoch_registry.load_configured_active_falcon_paper_epoch_context(data_root=root)
        else:
            assert epoch_registry.load_configured_active_falcon_paper_epoch_context(data_root=root) is None


def test_unreadable_epoch_directory_is_not_absence(monkeypatch, tmp_path):
    original = Path.lstat

    def deny_epoch_probe(path, *args, **kwargs):
        if path == tmp_path / "paper_epochs":
            raise PermissionError("fixture")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", deny_epoch_probe)
    assert epoch_registry.falcon_paper_epoch_isolation_required(data_root=tmp_path, environ={})


def test_configured_epoch_is_opt_in_and_unconfigured_runtime_is_unchanged(
    monkeypatch, tmp_path
):
    monkeypatch.delenv(epoch_registry.EPOCH_ID_ENV, raising=False)
    monkeypatch.delenv(epoch_registry.EPOCH_SOURCE_COMMIT_ENV, raising=False)

    assert (
        epoch_registry.load_configured_active_falcon_paper_epoch_context(
            data_root=tmp_path
        )
        is None
    )
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "configured_variable",
    [epoch_registry.EPOCH_ID_ENV, epoch_registry.EPOCH_SOURCE_COMMIT_ENV],
)
def test_partial_epoch_configuration_fails_before_filesystem_access(
    monkeypatch, tmp_path, configured_variable
):
    monkeypatch.delenv(epoch_registry.EPOCH_ID_ENV, raising=False)
    monkeypatch.delenv(epoch_registry.EPOCH_SOURCE_COMMIT_ENV, raising=False)
    value = (
        "epoch-config"
        if configured_variable == epoch_registry.EPOCH_ID_ENV
        else EXPECTED_COMMIT
    )
    monkeypatch.setenv(configured_variable, value)

    with pytest.raises(ValueError, match="CONFIGURATION_INCOMPLETE"):
        epoch_registry.load_configured_active_falcon_paper_epoch_context(
            data_root=tmp_path
        )
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "variable,value,error",
    [
        ("FALCON_MODE", "LIVE", "REQUIRES_PAPER_MODE"),
        ("FALCON_MODE", None, "REQUIRES_PAPER_MODE"),
        ("CENTRAL_PAPER_EXECUTION_ENABLED", "false", "REQUIRES_PAPER_EXECUTION"),
        ("CENTRAL_PAPER_EXECUTION_ENABLED", None, "REQUIRES_PAPER_EXECUTION"),
        ("BROKER_DRY_RUN", "false", "REQUIRES_BROKER_DRY_RUN"),
        ("BROKER_DRY_RUN", None, "REQUIRES_BROKER_DRY_RUN"),
        ("ENABLE_REAL_TRADING", "true", "REJECTS_LIVE_CAPABILITY"),
        ("ENABLE_REAL_TRADING", "sim", "REJECTS_LIVE_CAPABILITY"),
        ("CENTRAL_REAL_EXECUTION_ENABLED", "true", "REJECTS_LIVE_CAPABILITY"),
        ("CENTRAL_REAL_PILOT_ENABLED", "true", "REJECTS_LIVE_CAPABILITY"),
    ],
)
def test_configured_epoch_rejects_live_capable_modes_before_file_access(
    monkeypatch, tmp_path, variable, value, error
):
    monkeypatch.setenv(epoch_registry.EPOCH_ID_ENV, "epoch-config")
    monkeypatch.setenv(epoch_registry.EPOCH_SOURCE_COMMIT_ENV, EXPECTED_COMMIT)
    monkeypatch.setenv("FALCON_MODE", "paper")
    monkeypatch.setenv("CENTRAL_PAPER_EXECUTION_ENABLED", "true")
    monkeypatch.setenv("BROKER_DRY_RUN", "true")
    monkeypatch.setenv("ENABLE_REAL_TRADING", "false")
    monkeypatch.setenv("CENTRAL_REAL_EXECUTION_ENABLED", "false")
    monkeypatch.setenv("CENTRAL_REAL_PILOT_ENABLED", "false")
    if value is None:
        monkeypatch.delenv(variable, raising=False)
    else:
        monkeypatch.setenv(variable, value)

    with pytest.raises(ValueError, match=error):
        epoch_registry.load_configured_active_falcon_paper_epoch_context(
            data_root=tmp_path
        )
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "variable",
    [
        "ENABLE_REAL_TRADING",
        "CENTRAL_REAL_EXECUTION_ENABLED",
        "CENTRAL_REAL_PILOT_ENABLED",
    ],
)
@pytest.mark.parametrize("value", [None, "", "unknown"])
def test_configured_epoch_requires_explicit_false_live_controls(
    monkeypatch, tmp_path, variable, value
):
    monkeypatch.setenv(epoch_registry.EPOCH_ID_ENV, "epoch-config")
    monkeypatch.setenv(epoch_registry.EPOCH_SOURCE_COMMIT_ENV, EXPECTED_COMMIT)
    monkeypatch.setenv("FALCON_MODE", "paper")
    monkeypatch.setenv("CENTRAL_PAPER_EXECUTION_ENABLED", "true")
    monkeypatch.setenv("BROKER_DRY_RUN", "true")
    monkeypatch.setenv("ENABLE_REAL_TRADING", "false")
    monkeypatch.setenv("CENTRAL_REAL_EXECUTION_ENABLED", "false")
    monkeypatch.setenv("CENTRAL_REAL_PILOT_ENABLED", "false")
    if value is None:
        monkeypatch.delenv(variable, raising=False)
    else:
        monkeypatch.setenv(variable, value)

    with pytest.raises(
        ValueError, match="FALCON_PAPER_EPOCH_REAL_CAPABILITY_SETTING_INVALID"
    ):
        epoch_registry.load_configured_active_falcon_paper_epoch_context(
            data_root=tmp_path
        )
    assert list(tmp_path.iterdir()) == []


def test_configured_active_epoch_requires_valid_active_manifest_and_preserves_latch(
    monkeypatch, tmp_path
):
    epoch_id = "epoch-configured"
    epoch_dir = _write_prepared_epoch(tmp_path, epoch_id, status="ACTIVE")
    monkeypatch.setenv(epoch_registry.EPOCH_ID_ENV, epoch_id)
    monkeypatch.setenv(epoch_registry.EPOCH_SOURCE_COMMIT_ENV, EXPECTED_COMMIT)
    monkeypatch.setenv("FALCON_MODE", "paper")
    monkeypatch.setenv("CENTRAL_PAPER_EXECUTION_ENABLED", "true")
    monkeypatch.setenv("BROKER_DRY_RUN", "true")
    monkeypatch.setenv("ENABLE_REAL_TRADING", "false")
    monkeypatch.setenv("CENTRAL_REAL_EXECUTION_ENABLED", "false")
    monkeypatch.setenv("CENTRAL_REAL_PILOT_ENABLED", "false")
    latch_before = (tmp_path / epoch_registry.LEGACY_LATCH_FILENAME).read_bytes()
    registry_before = (epoch_dir / epoch_registry.REGISTRY_FILENAME).read_bytes()

    context = epoch_registry.load_configured_active_falcon_paper_epoch_context(
        data_root=tmp_path
    )

    assert context is not None
    assert context.epoch_id == epoch_id
    assert context.epoch_dir == epoch_dir.resolve()
    assert (tmp_path / epoch_registry.LEGACY_LATCH_FILENAME).read_bytes() == latch_before
    assert (epoch_dir / epoch_registry.REGISTRY_FILENAME).read_bytes() == registry_before
    assert not context.state_path("paper_positions").exists()


def test_configured_render_epoch_rejects_runtime_source_mismatch_before_storage(
    monkeypatch, tmp_path
):
    monkeypatch.setenv(epoch_registry.EPOCH_ID_ENV, "epoch-runtime-sha")
    monkeypatch.setenv(epoch_registry.EPOCH_SOURCE_COMMIT_ENV, EXPECTED_COMMIT)
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.setenv("RENDER_GIT_COMMIT", "b" * 40)
    monkeypatch.setenv("FALCON_MODE", "paper")
    monkeypatch.setenv("CENTRAL_PAPER_EXECUTION_ENABLED", "true")
    monkeypatch.setenv("BROKER_DRY_RUN", "true")
    monkeypatch.setenv("ENABLE_REAL_TRADING", "false")
    monkeypatch.setenv("CENTRAL_REAL_EXECUTION_ENABLED", "false")
    monkeypatch.setenv("CENTRAL_REAL_PILOT_ENABLED", "false")

    with pytest.raises(ValueError, match="RUNTIME_SOURCE_COMMIT_MISMATCH"):
        epoch_registry.load_configured_active_falcon_paper_epoch_context(
            data_root=tmp_path
        )

    assert list(tmp_path.iterdir()) == []


def test_active_render_epoch_accepts_exact_runtime_source_commit(
    monkeypatch, tmp_path
):
    epoch_id = "epoch-runtime-match"
    epoch_dir = tmp_path / epoch_registry.EPOCHS_DIRECTORY / epoch_id
    epoch_dir.mkdir(parents=True)
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.setenv("RENDER_GIT_COMMIT", EXPECTED_COMMIT)
    fake_registry = type(
        "RegistryFixture",
        (),
        {
            "FALCON_PAPER_EPOCH_SIGNAL_CANDLE_CUTOFF_MS": 1786281300000,
            "FALCON_PAPER_EPOCH_SOURCE_COMMIT": EXPECTED_COMMIT,
            "FALCON_PAPER_EPOCH_LEGACY_LATCH_SHA256": "b" * 64,
            "FALCON_PAPER_EPOCH_LEGACY_HISTORY_STATUS": "QUARANTINED_UNRECONCILED",
        },
    )()
    monkeypatch.setattr(
        epoch_registry,
        "_load_falcon_paper_epoch_registry",
        lambda *_args, **_kwargs: fake_registry,
    )

    context = epoch_registry.load_active_falcon_paper_epoch_context(
        epoch_id,
        expected_source_commit=EXPECTED_COMMIT,
        data_root=tmp_path,
    )

    assert context is not None
    assert context.epoch_id == epoch_id
    assert context.epoch_dir == epoch_dir.resolve()
