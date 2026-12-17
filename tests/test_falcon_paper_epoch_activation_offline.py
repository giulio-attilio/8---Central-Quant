"""Offline contract tests for fail-closed Falcon PAPER epoch activation."""

from __future__ import annotations

import base64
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


class EmptyRedisScan:
    def __init__(self):
        self.calls = []

    def scan(self, cursor, *, match, count):
        self.calls.append((cursor, match, count))
        return 0, []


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
    monkeypatch.setenv("CENTRAL_FALCON_PAPER_EPOCH_ID", EPOCH_ID)
    monkeypatch.setenv("CENTRAL_FALCON_PAPER_EPOCH_SOURCE_COMMIT", SOURCE_COMMIT)
    monkeypatch.delenv("RENDER", raising=False)
    redis = EmptyRedisScan()
    monkeypatch.setattr(activation, "_redis_client_from_env", lambda: redis)
    return redis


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


@pytest.mark.parametrize("late_key", [False, True])
def test_upstash_epoch_scan_with_mock_transport(monkeypatch, late_key):
    httpx = pytest.importorskip("httpx")
    pytest.importorskip("upstash_redis")
    monkeypatch.setenv("UPSTASH_REDIS_REST_URL", "https://redis.invalid")
    monkeypatch.setenv("UPSTASH_REDIS_REST_TOKEN", "synthetic-test-token")
    client = activation._redis_client_from_env()
    prefix = f"falcon:paper_epochs:{EPOCH_ID}:"
    commands = []

    def _respond(request):
        commands.append(json.loads(request.content))
        assert request.headers.get("Upstash-Encoding") == "base64"
        keys = [base64.b64encode((prefix + "signals").encode()).decode()] if late_key else []
        page = ["MTc=", []] if len(commands) == 1 else ["MA==", keys]
        return httpx.Response(200, json={"result": page})

    client._http._client.close()
    with httpx.Client(transport=httpx.MockTransport(_respond)) as transport:
        client._http._client = transport
        monkeypatch.setattr(activation, "_redis_client_from_env", lambda: client)
        if late_key:
            with pytest.raises(activation.EpochActivationError, match="NAMESPACE_NOT_EMPTY"):
                activation._audit_empty_epoch_redis_namespace(EPOCH_ID)
        else:
            audit = activation._audit_empty_epoch_redis_namespace(EPOCH_ID)
            assert audit["status"] == "EMPTY" and audit["scan_calls"] == 2
    assert commands == [
        ["SCAN", cursor, "MATCH", prefix + "*", "COUNT", 1000]
        for cursor in ("0", "17")
    ]


def test_preflight_is_read_only_and_activation_requires_typed_confirmation(
    monkeypatch, tmp_path
):
    redis = _set_safe_env(monkeypatch)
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
    assert result["redis_namespace_audit"]["version"] == (
        registry.REDIS_NAMESPACE_AUDIT_VERSION
    )
    assert result["redis_namespace_audit"]["status"] == "EMPTY"
    assert redis.calls == [
        (0, f"falcon:paper_epochs:{EPOCH_ID}:*", 1000)
    ]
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


def test_redis_namespace_scan_fails_closed_when_any_epoch_key_exists(
    monkeypatch, tmp_path
):
    _set_safe_env(monkeypatch)
    root, _legacy_latch, _epoch_dir = _prepared_epoch(tmp_path)

    class NonEmptyRedisScan:
        def scan(self, cursor, *, match, count):
            assert cursor == 0
            assert match == f"falcon:paper_epochs:{EPOCH_ID}:*"
            assert count == 1000
            return 0, [f"falcon:paper_epochs:{EPOCH_ID}:signals"]

    monkeypatch.setattr(
        activation, "_redis_client_from_env", lambda: NonEmptyRedisScan()
    )
    with pytest.raises(
        activation.EpochActivationError,
        match="FALCON_PAPER_EPOCH_REDIS_NAMESPACE_NOT_EMPTY",
    ):
        activation.inspect_falcon_paper_epoch_activation(
            data_root=root, epoch_id=EPOCH_ID, source_commit=SOURCE_COMMIT
        )


def test_redis_namespace_scan_fails_closed_when_scan_is_incomplete(
    monkeypatch, tmp_path
):
    _set_safe_env(monkeypatch)
    root, _legacy_latch, _epoch_dir = _prepared_epoch(tmp_path)

    class RepeatingCursorRedisScan:
        def __init__(self):
            self.calls = []

        def scan(self, cursor, *, match, count):
            self.calls.append(cursor)
            return 1, []

    redis = RepeatingCursorRedisScan()
    monkeypatch.setattr(
        activation, "_redis_client_from_env", lambda: redis
    )
    with pytest.raises(
        activation.EpochActivationError,
        match="FALCON_PAPER_EPOCH_REDIS_SCAN_INCOMPLETE",
    ):
        activation.inspect_falcon_paper_epoch_activation(
            data_root=root, epoch_id=EPOCH_ID, source_commit=SOURCE_COMMIT
        )
    assert redis.calls == [0, 1]


def test_redis_namespace_scan_continues_across_empty_nonterminal_pages(
    monkeypatch, tmp_path
):
    _set_safe_env(monkeypatch)
    root, _legacy_latch, _epoch_dir = _prepared_epoch(tmp_path)

    class EmptyPagedRedisScan:
        def __init__(self):
            self.calls = []

        def scan(self, cursor, *, match, count):
            self.calls.append((cursor, match, count))
            return {0: (2, []), 2: (5, []), 5: (0, [])}[cursor]

    redis = EmptyPagedRedisScan()
    monkeypatch.setattr(activation, "_redis_client_from_env", lambda: redis)

    result = activation.inspect_falcon_paper_epoch_activation(
        data_root=root, epoch_id=EPOCH_ID, source_commit=SOURCE_COMMIT
    )

    assert result["ok"] is True
    assert result["redis_namespace_audit"]["status"] == "EMPTY"
    assert result["redis_namespace_audit"]["scan_calls"] == 3
    assert [call[0] for call in redis.calls] == [0, 2, 5]


def test_redis_namespace_scan_stops_at_bounded_call_budget(
    monkeypatch, tmp_path
):
    _set_safe_env(monkeypatch)
    root, _legacy_latch, _epoch_dir = _prepared_epoch(tmp_path)

    class NeverCompletingRedisScan:
        def __init__(self):
            self.calls = []

        def scan(self, cursor, *, match, count):
            self.calls.append(cursor)
            return cursor + 1, []

    redis = NeverCompletingRedisScan()
    monkeypatch.setattr(activation, "_redis_client_from_env", lambda: redis)

    with pytest.raises(
        activation.EpochActivationError,
        match="FALCON_PAPER_EPOCH_REDIS_SCAN_INCOMPLETE",
    ):
        activation.inspect_falcon_paper_epoch_activation(
            data_root=root, epoch_id=EPOCH_ID, source_commit=SOURCE_COMMIT
        )

    assert len(redis.calls) == registry.REDIS_NAMESPACE_SCAN_MAX_CALLS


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


@pytest.mark.parametrize(
    ("epoch_selector", "source_selector"),
    [
        (None, None),
        (EPOCH_ID, None),
        (None, SOURCE_COMMIT),
        ("another-paper-epoch", SOURCE_COMMIT),
        (EPOCH_ID, "b" * 40),
        (" " + EPOCH_ID, SOURCE_COMMIT),
        (EPOCH_ID, SOURCE_COMMIT + " "),
    ],
)
def test_activation_rejects_missing_partial_or_mismatched_epoch_selectors_before_writes(
    monkeypatch, tmp_path, epoch_selector, source_selector
):
    _set_safe_env(monkeypatch)
    root, _legacy_latch, epoch_dir = _prepared_epoch(tmp_path)
    guard_path = root / registry.EPOCHS_DIRECTORY / activation._GLOBAL_ACTIVATION_GUARD_FILENAME
    attempt_path = epoch_dir / activation._ACTIVATION_ATTEMPT_FILENAME
    receipt_path = epoch_dir / registry.ACTIVATION_RECEIPT_FILENAME
    manifest_path = epoch_dir / registry.MANIFEST_FILENAME
    manifest_before = manifest_path.read_bytes()

    if epoch_selector is None:
        monkeypatch.delenv("CENTRAL_FALCON_PAPER_EPOCH_ID", raising=False)
    else:
        monkeypatch.setenv("CENTRAL_FALCON_PAPER_EPOCH_ID", epoch_selector)
    if source_selector is None:
        monkeypatch.delenv("CENTRAL_FALCON_PAPER_EPOCH_SOURCE_COMMIT", raising=False)
    else:
        monkeypatch.setenv("CENTRAL_FALCON_PAPER_EPOCH_SOURCE_COMMIT", source_selector)

    with pytest.raises(activation.EpochActivationError, match="SELECTOR_MISMATCH"):
        activation.activate_falcon_paper_epoch(
            data_root=root,
            epoch_id=EPOCH_ID,
            source_commit=SOURCE_COMMIT,
            confirm_epoch_id=EPOCH_ID,
            confirm_source_commit=SOURCE_COMMIT,
        )

    assert not guard_path.exists()
    assert not attempt_path.exists()
    assert not receipt_path.exists()
    assert manifest_path.read_bytes() == manifest_before


@pytest.mark.parametrize(
    ("name", "value", "error"),
    [
        (registry.EPOCH_ID_ENV, EPOCH_ID + " ", "SELECTOR_MISMATCH"),
        (registry.EPOCH_SOURCE_COMMIT_ENV, " " + SOURCE_COMMIT, "SELECTOR_MISMATCH"),
        ("CENTRAL_PAPER_EXECUTION_ENABLED", "1", "REQUIRES_PAPER_EXECUTION"),
        ("CENTRAL_PAPER_EXECUTION_ENABLED", "true ", "REQUIRES_PAPER_EXECUTION"),
        ("CENTRAL_DATA_DIR", "/data/other", "RUNTIME_DATA_ROOT_MISMATCH"),
        ("RENDER_GIT_COMMIT", SOURCE_COMMIT + " ", "RUNTIME_SOURCE_COMMIT_MISMATCH"),
    ],
)
def test_preflight_apply_and_restart_reject_same_invalid_binding(
    tmp_path, monkeypatch, name, value, error
):
    redis = _set_safe_env(monkeypatch)
    root, _, _ = _prepared_epoch(tmp_path)
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    if name in {"CENTRAL_DATA_DIR", "RENDER_GIT_COMMIT"}:
        monkeypatch.setenv("RENDER", "true")
        monkeypatch.setenv("RENDER_GIT_COMMIT", SOURCE_COMMIT)
        monkeypatch.setenv("CENTRAL_DATA_DIR", "/data")
        # Never point an apply test at a host's real mount, even on regression.
        monkeypatch.setattr(activation, "_resolve_root", lambda _: pytest.fail("unexpected I/O"))
    monkeypatch.setenv(name, value)
    args = dict(data_root=root, epoch_id=EPOCH_ID, source_commit=SOURCE_COMMIT)
    with pytest.raises(activation.EpochActivationError, match=error):
        activation.inspect_falcon_paper_epoch_activation(**args)
    with pytest.raises(activation.EpochActivationError, match=error):
        activation.activate_falcon_paper_epoch(
            **args, confirm_epoch_id=EPOCH_ID, confirm_source_commit=SOURCE_COMMIT
        )
    with pytest.raises(ValueError, match=error):
        registry.load_configured_active_falcon_paper_epoch_context(data_root=root)
    assert not redis.calls
    assert before == {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}


@pytest.mark.parametrize("when", (1, 2, 3))
def test_selector_drift_during_redis_scan_never_releases_authority(
    tmp_path, monkeypatch, when
):
    redis = _set_safe_env(monkeypatch)
    root, legacy, epoch_dir = _prepared_epoch(tmp_path)
    original = legacy.read_bytes()
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    scan = redis.scan

    def drift(*args, **kwargs):
        result = scan(*args, **kwargs)
        if len(redis.calls) == when:
            monkeypatch.setenv(registry.EPOCH_ID_ENV, EPOCH_ID + " ")
        return result

    monkeypatch.setattr(redis, "scan", drift)
    args = dict(data_root=root, epoch_id=EPOCH_ID, source_commit=SOURCE_COMMIT,
                confirm_epoch_id=EPOCH_ID, confirm_source_commit=SOURCE_COMMIT)
    guard = epoch_dir.parent / registry.GLOBAL_ACTIVATION_GUARD_FILENAME
    if when < 3:
        with pytest.raises(activation.EpochActivationError, match="SELECTOR_MISMATCH"):
            activation.activate_falcon_paper_epoch(**args)
        assert not (epoch_dir / registry.ACTIVATION_RECEIPT_FILENAME).exists()
    else:
        result = activation.activate_falcon_paper_epoch(**args)
        assert result["ok"] is False and result["review_required"] is True
        assert result["status"] == "FALCON_PAPER_EPOCH_ACTIVE_POSTCHECK_FAILED"
    assert len(redis.calls) == when
    assert legacy.read_bytes() == original
    if when == 1:
        assert before == {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
        assert not guard.exists()
    else:
        assert guard.is_file() and (epoch_dir / registry.ACTIVATION_ATTEMPT_FILENAME).is_file()
        monkeypatch.setenv(registry.EPOCH_ID_ENV, EPOCH_ID)
        with pytest.raises(ValueError):
            registry.load_configured_active_falcon_paper_epoch_context(data_root=root)


def test_activation_rejects_manifest_changed_after_preflight_before_attempt_write(
    monkeypatch, tmp_path
):
    _set_safe_env(monkeypatch)
    root, _legacy_latch, epoch_dir = _prepared_epoch(tmp_path)
    real_create_exclusive_json = activation._create_exclusive_json
    manifest_path = epoch_dir / registry.MANIFEST_FILENAME
    guard_path = root / registry.EPOCHS_DIRECTORY / activation._GLOBAL_ACTIVATION_GUARD_FILENAME

    def _create_guard_then_mutate_manifest(path, data_root, payload):
        real_create_exclusive_json(path, data_root, payload)
        if path == guard_path:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["concurrent_review_change"] = True
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    monkeypatch.setattr(
        activation, "_create_exclusive_json", _create_guard_then_mutate_manifest
    )

    with pytest.raises(
        activation.EpochActivationError,
        match="MANIFEST_CHANGED_SINCE_PREFLIGHT",
    ):
        activation.activate_falcon_paper_epoch(
            data_root=root,
            epoch_id=EPOCH_ID,
            source_commit=SOURCE_COMMIT,
            confirm_epoch_id=EPOCH_ID,
            confirm_source_commit=SOURCE_COMMIT,
        )

    assert guard_path.is_file()
    assert not (epoch_dir / activation._ACTIVATION_ATTEMPT_FILENAME).exists()
    assert not (epoch_dir / registry.ACTIVATION_RECEIPT_FILENAME).exists()
    assert json.loads(manifest_path.read_text(encoding="utf-8"))["status"] == "PREPARED"


def test_activation_rejects_manifest_changed_after_attempt_before_receipt_write(
    monkeypatch, tmp_path
):
    _set_safe_env(monkeypatch)
    root, _legacy_latch, epoch_dir = _prepared_epoch(tmp_path)
    real_create_exclusive_json = activation._create_exclusive_json
    manifest_path = epoch_dir / registry.MANIFEST_FILENAME
    attempt_path = epoch_dir / activation._ACTIVATION_ATTEMPT_FILENAME
    guard_path = root / registry.EPOCHS_DIRECTORY / activation._GLOBAL_ACTIVATION_GUARD_FILENAME

    def _create_attempt_then_mutate_manifest(path, data_root, payload):
        real_create_exclusive_json(path, data_root, payload)
        if path == attempt_path:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["concurrent_review_change"] = True
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    monkeypatch.setattr(
        activation,
        "_create_exclusive_json",
        _create_attempt_then_mutate_manifest,
    )

    with pytest.raises(
        activation.EpochActivationError,
        match="MANIFEST_CHANGED_SINCE_PREFLIGHT",
    ):
        activation.activate_falcon_paper_epoch(
            data_root=root,
            epoch_id=EPOCH_ID,
            source_commit=SOURCE_COMMIT,
            confirm_epoch_id=EPOCH_ID,
            confirm_source_commit=SOURCE_COMMIT,
        )

    assert guard_path.is_file()
    assert attempt_path.is_file()
    assert not (epoch_dir / registry.ACTIVATION_RECEIPT_FILENAME).exists()
    assert json.loads(manifest_path.read_text(encoding="utf-8"))["status"] == "PREPARED"


def test_activation_rechecks_legacy_latch_after_guard_before_attempt_write(
    monkeypatch, tmp_path
):
    _set_safe_env(monkeypatch)
    root, legacy_latch, epoch_dir = _prepared_epoch(tmp_path)
    real_create_exclusive_json = activation._create_exclusive_json
    guard_path = root / registry.EPOCHS_DIRECTORY / activation._GLOBAL_ACTIVATION_GUARD_FILENAME

    def _create_guard_then_mutate_latch(path, data_root, payload):
        real_create_exclusive_json(path, data_root, payload)
        if path == guard_path:
            legacy_latch.write_text('{"changed":true}', encoding="utf-8")

    monkeypatch.setattr(
        activation, "_create_exclusive_json", _create_guard_then_mutate_latch
    )

    with pytest.raises(
        activation.EpochActivationError, match="LEGACY_LATCH_MISMATCH"
    ):
        activation.activate_falcon_paper_epoch(
            data_root=root,
            epoch_id=EPOCH_ID,
            source_commit=SOURCE_COMMIT,
            confirm_epoch_id=EPOCH_ID,
            confirm_source_commit=SOURCE_COMMIT,
        )

    assert guard_path.is_file()
    assert not (epoch_dir / activation._ACTIVATION_ATTEMPT_FILENAME).exists()
    assert not (epoch_dir / registry.ACTIVATION_RECEIPT_FILENAME).exists()
    assert json.loads((epoch_dir / registry.MANIFEST_FILENAME).read_text())[
        "status"
    ] == "PREPARED"


def test_activation_rechecks_legacy_latch_after_receipt_before_manifest_promotion(
    monkeypatch, tmp_path
):
    _set_safe_env(monkeypatch)
    root, legacy_latch, epoch_dir = _prepared_epoch(tmp_path)
    real_create_exclusive_json = activation._create_exclusive_json
    receipt_path = epoch_dir / registry.ACTIVATION_RECEIPT_FILENAME
    guard_path = root / registry.EPOCHS_DIRECTORY / activation._GLOBAL_ACTIVATION_GUARD_FILENAME

    def _write_receipt_then_mutate_latch(path, data_root, payload):
        real_create_exclusive_json(path, data_root, payload)
        if path == receipt_path:
            legacy_latch.write_text('{"changed":true}', encoding="utf-8")

    monkeypatch.setattr(
        activation,
        "_create_exclusive_json",
        _write_receipt_then_mutate_latch,
    )

    with pytest.raises(
        activation.EpochActivationError, match="LEGACY_LATCH_MISMATCH"
    ):
        activation.activate_falcon_paper_epoch(
            data_root=root,
            epoch_id=EPOCH_ID,
            source_commit=SOURCE_COMMIT,
            confirm_epoch_id=EPOCH_ID,
            confirm_source_commit=SOURCE_COMMIT,
        )

    assert guard_path.is_file()
    assert (epoch_dir / activation._ACTIVATION_ATTEMPT_FILENAME).is_file()
    assert receipt_path.is_file()
    assert json.loads((epoch_dir / registry.MANIFEST_FILENAME).read_text())[
        "status"
    ] == "PREPARED"


def _activate(root):
    return activation.activate_falcon_paper_epoch(
        data_root=root,
        epoch_id=EPOCH_ID,
        source_commit=SOURCE_COMMIT,
        confirm_epoch_id=EPOCH_ID,
        confirm_source_commit=SOURCE_COMMIT,
    )


@pytest.mark.parametrize("changed", ["manifest", "attempt", "guard", "receipt", "positions", "registry"])
def test_activation_preserves_changes_made_during_receipt_write(monkeypatch, tmp_path, changed):
    _set_safe_env(monkeypatch)
    root, legacy, epoch = _prepared_epoch(tmp_path)
    legacy_before = legacy.read_bytes()
    receipt = epoch / registry.ACTIVATION_RECEIPT_FILENAME
    guard = epoch.parent / registry.GLOBAL_ACTIVATION_GUARD_FILENAME
    manifest = epoch / registry.MANIFEST_FILENAME
    target = {
        "manifest": manifest,
        "receipt": receipt,
        "guard": guard,
        "attempt": epoch / registry.ACTIVATION_ATTEMPT_FILENAME,
        "positions": epoch / registry.EPOCH_STATE_FILES["paper_positions"],
        "registry": epoch / registry.REGISTRY_FILENAME,
    }[changed]
    create = activation._create_exclusive_json
    altered = None

    def _change_after_receipt(path, data_root, payload):
        nonlocal altered
        create(path, data_root, payload)
        if path == receipt:
            value = json.loads(target.read_bytes())
            if changed == "positions":
                value.append({"unexpected": True})
            elif changed == "registry":
                del value["open_trades"]
            else:
                value["unexpected"] = True
            altered = json.dumps(value).encode()
            target.write_bytes(altered)

    monkeypatch.setattr(activation, "_create_exclusive_json", _change_after_receipt)
    with pytest.raises((activation.EpochActivationError, ValueError), match="FALCON_PAPER_EPOCH_"):
        _activate(root)
    assert target.read_bytes() == altered
    assert guard.is_file() and receipt.is_file()
    assert json.loads(manifest.read_bytes())["status"] == "PREPARED"
    assert legacy.read_bytes() == legacy_before


@pytest.mark.parametrize("changed", ["redis", "paper_log", "paper_positions", "registry"])
def test_activation_blocks_late_writes_before_releasing_guard(monkeypatch, tmp_path, changed):
    redis = _set_safe_env(monkeypatch)
    root, legacy, epoch = _prepared_epoch(tmp_path)
    legacy_before = legacy.read_bytes()
    write = activation.write_json_atomically

    def _interleave(path, payload):
        result = write(path, payload)
        if path == epoch / registry.ACTIVATION_ATTEMPT_FILENAME:
            if changed == "redis":
                monkeypatch.setattr(redis, "scan", lambda *a, **kw: (0, [f"falcon:paper_epochs:{EPOCH_ID}:signals"]))
            elif changed == "registry":
                (epoch / registry.REGISTRY_FILENAME).write_bytes(b"{}")
            else:
                (epoch / registry.EPOCH_STATE_FILES[changed]).write_bytes(b'[{"unexpected":true}]')
        return result

    monkeypatch.setattr(activation, "write_json_atomically", _interleave)
    result = _activate(root)
    assert result["ok"] is False and result["review_required"] is True
    assert result["status"] == "FALCON_PAPER_EPOCH_ACTIVE_POSTCHECK_FAILED"
    assert (epoch.parent / registry.GLOBAL_ACTIVATION_GUARD_FILENAME).is_file()
    assert legacy.read_bytes() == legacy_before
    with pytest.raises(ValueError, match="ACTIVATION_REVIEW_REQUIRED"):
        registry.load_active_falcon_paper_epoch_context(
            EPOCH_ID, expected_source_commit=SOURCE_COMMIT, data_root=root
        )


def test_explicit_activation_writes_receipt_and_only_promotes_manifest(
    monkeypatch, tmp_path
):
    redis = _set_safe_env(monkeypatch)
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
    assert result["redis_namespace_audit"] == manifest["activation"][
        "redis_namespace_audit"
    ]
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
    assert receipt["redis_namespace_audit"]["status"] == "EMPTY"
    assert manifest["activation"]["redis_namespace_audit"] == receipt[
        "redis_namespace_audit"
    ]
    assert len(redis.calls) == 3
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


def test_namespace_recheck_under_guard_blocks_activation_if_key_appears(
    monkeypatch, tmp_path
):
    _set_safe_env(monkeypatch)
    root, legacy_latch, epoch_dir = _prepared_epoch(tmp_path)

    class RedisKeyAppearsAfterPreflight:
        def __init__(self):
            self.calls = 0

        def scan(self, cursor, *, match, count):
            self.calls += 1
            if self.calls == 1:
                return 0, []
            return 0, [f"falcon:paper_epochs:{EPOCH_ID}:signals"]

    redis = RedisKeyAppearsAfterPreflight()
    monkeypatch.setattr(activation, "_redis_client_from_env", lambda: redis)
    manifest_path = epoch_dir / registry.MANIFEST_FILENAME
    manifest_before = manifest_path.read_bytes()
    legacy_before = legacy_latch.read_bytes()
    with pytest.raises(
        activation.EpochActivationError,
        match="FALCON_PAPER_EPOCH_REDIS_NAMESPACE_NOT_EMPTY",
    ):
        activation.activate_falcon_paper_epoch(
            data_root=root,
            epoch_id=EPOCH_ID,
            source_commit=SOURCE_COMMIT,
            confirm_epoch_id=EPOCH_ID,
            confirm_source_commit=SOURCE_COMMIT,
        )

    assert redis.calls == 2
    assert manifest_path.read_bytes() == manifest_before
    assert legacy_latch.read_bytes() == legacy_before
    assert not (epoch_dir / registry.ACTIVATION_RECEIPT_FILENAME).exists()
    assert (epoch_dir / activation._ACTIVATION_ATTEMPT_FILENAME).is_file()
    assert (
        root / registry.EPOCHS_DIRECTORY / activation._GLOBAL_ACTIVATION_GUARD_FILENAME
    ).is_file()


def test_failed_guarded_postcheck_keeps_epoch_unavailable_for_runtime(
    monkeypatch, tmp_path
):
    _set_safe_env(monkeypatch)
    root, legacy_latch, epoch_dir = _prepared_epoch(tmp_path)
    legacy_before = legacy_latch.read_bytes()

    def _reject_guarded_postcheck(*_args, **_kwargs):
        raise RuntimeError("synthetic post-check failure")

    monkeypatch.setattr(
        activation,
        "load_active_falcon_paper_epoch_context",
        _reject_guarded_postcheck,
    )
    result = activation.activate_falcon_paper_epoch(
        data_root=root,
        epoch_id=EPOCH_ID,
        source_commit=SOURCE_COMMIT,
        confirm_epoch_id=EPOCH_ID,
        confirm_source_commit=SOURCE_COMMIT,
    )

    assert result["ok"] is False
    assert result["status"] == "FALCON_PAPER_EPOCH_ACTIVE_POSTCHECK_FAILED"
    assert (root / registry.EPOCHS_DIRECTORY / activation._GLOBAL_ACTIVATION_GUARD_FILENAME).is_file()
    assert legacy_latch.read_bytes() == legacy_before
    assert json.loads((epoch_dir / registry.MANIFEST_FILENAME).read_text())["status"] == "ACTIVE"
    attempt = json.loads(
        (epoch_dir / activation._ACTIVATION_ATTEMPT_FILENAME).read_text()
    )
    assert attempt["status"] == "ACTIVE"
    with pytest.raises(ValueError, match="ACTIVATION_REVIEW_REQUIRED"):
        registry.load_active_falcon_paper_epoch_context(
            EPOCH_ID,
            expected_source_commit=SOURCE_COMMIT,
            data_root=root,
        )


@pytest.mark.parametrize(
    ("failure", "expected_status"),
    [
        (
            "attempt_record",
            "FALCON_PAPER_EPOCH_ACTIVE_ATTEMPT_REVIEW_REQUIRED",
        ),
        (
            "global_guard",
            "FALCON_PAPER_EPOCH_ACTIVE_GLOBAL_GUARD_REVIEW_REQUIRED",
        ),
    ],
)
def test_review_required_activation_outcomes_exit_cli_nonzero_and_keep_guard(
    monkeypatch, tmp_path, capsys, failure, expected_status
):
    _set_safe_env(monkeypatch)
    root, legacy_latch, epoch_dir = _prepared_epoch(tmp_path)
    legacy_before = legacy_latch.read_bytes()

    if failure == "attempt_record":
        real_write_json_atomically = activation.write_json_atomically
        writes = 0

        def _fail_attempt_finalization(path, payload):
            nonlocal writes
            writes += 1
            if writes == 2:
                return False
            return real_write_json_atomically(path, payload)

        monkeypatch.setattr(
            activation, "write_json_atomically", _fail_attempt_finalization
        )
    else:
        def _fail_guard_removal(*_args, **_kwargs):
            raise OSError("synthetic guard removal failure")

        monkeypatch.setattr(
            activation, "_unlink_regular_under_root", _fail_guard_removal
        )

    exit_code = activation.main(
        [
            "--data-root",
            str(root),
            "--epoch-id",
            EPOCH_ID,
            "--source-commit",
            SOURCE_COMMIT,
            "--apply",
            "--confirm-epoch-id",
            EPOCH_ID,
            "--confirm-source-commit",
            SOURCE_COMMIT,
        ]
    )

    output = json.loads(capsys.readouterr().out)
    guard_path = (
        root
        / registry.EPOCHS_DIRECTORY
        / activation._GLOBAL_ACTIVATION_GUARD_FILENAME
    )
    attempt = json.loads(
        (epoch_dir / activation._ACTIVATION_ATTEMPT_FILENAME).read_text(
            encoding="utf-8"
        )
    )
    assert exit_code == 1
    assert output["ok"] is False
    assert output["status"] == expected_status
    assert output["review_required"] is True
    assert guard_path.is_file()
    assert legacy_latch.read_bytes() == legacy_before
    if failure == "attempt_record":
        assert attempt["status"] != "ACTIVE"
    else:
        assert attempt["status"] == "ACTIVE"
    with pytest.raises(ValueError, match="ACTIVATION_REVIEW_REQUIRED"):
        registry.load_active_falcon_paper_epoch_context(
            EPOCH_ID,
            expected_source_commit=SOURCE_COMMIT,
            data_root=root,
        )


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


def _activation_args(root):
    return dict(data_root=root, epoch_id=EPOCH_ID, source_commit=SOURCE_COMMIT,
                confirm_epoch_id=EPOCH_ID, confirm_source_commit=SOURCE_COMMIT)


def _second_stage(root):
    return dict(data_root=root, epoch_id="falcon-second-test", source_commit=SOURCE_COMMIT,
                signal_candle_cutoff_ms=1_800_000_000_001)


@pytest.mark.parametrize("obstacle,code", [
    ("active", "OTHER_ACTIVE_EPOCH"), ("partial", "DIRECTORY_REVIEW_REQUIRED"),
    ("attempt", "LOCKED_FOR_REVIEW"), ("guard", "LOCKED_FOR_REVIEW"),
])
def test_staging_never_disrupts_existing_authority(monkeypatch, tmp_path, obstacle, code):
    _set_safe_env(monkeypatch)
    root, _, first = _prepared_epoch(tmp_path)
    if obstacle == "active":
        assert activation.activate_falcon_paper_epoch(**_activation_args(root))["ok"]
    elif obstacle == "partial":
        (first.parent / "interrupted-stage").mkdir()
    elif obstacle == "attempt":
        (first / registry.ACTIVATION_ATTEMPT_FILENAME).write_bytes(b"review")
    else:
        (first.parent / registry.GLOBAL_ACTIVATION_GUARD_FILENAME).write_bytes(b"review")
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    for operation in (staging.inspect_falcon_paper_epoch_staging, staging.prepare_falcon_paper_epoch):
        with pytest.raises(staging.EpochPreparationError, match=code):
            operation(**_second_stage(root))
    assert not (first.parent / "falcon-second-test").exists()
    assert before == {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    if obstacle == "active":
        assert registry.load_configured_active_falcon_paper_epoch_context(data_root=root).epoch_id == EPOCH_ID


def test_busy_admin_lock_rejects_both_writers_and_releases(monkeypatch, tmp_path):
    _set_safe_env(monkeypatch)
    root, _, first = _prepared_epoch(tmp_path)
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    with staging.falcon_epoch_admin_lock(root, staging.EpochPreparationError):
        with pytest.raises(staging.EpochPreparationError, match="ADMIN_LOCK_UNAVAILABLE"):
            staging.prepare_falcon_paper_epoch(**_second_stage(root))
        with pytest.raises(activation.EpochActivationError, match="ADMIN_LOCK_UNAVAILABLE"):
            activation.activate_falcon_paper_epoch(**_activation_args(root))
    assert not (first.parent / "falcon-second-test").exists()
    assert before == {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    assert activation.activate_falcon_paper_epoch(**_activation_args(root))["ok"]


@pytest.mark.parametrize("operation", ["stage", "activate", "activate-other"])
def test_stale_preflight_cannot_strand_an_active_epoch(monkeypatch, tmp_path, operation):
    _set_safe_env(monkeypatch)
    root, _, first = _prepared_epoch(tmp_path)
    if operation == "activate-other":
        staging.prepare_falcon_paper_epoch(**_second_stage(root))
    writer = staging if operation == "stage" else activation
    original_lock = writer.falcon_epoch_admin_lock

    def race_before_lock(path, error_type):
        monkeypatch.setattr(writer, "falcon_epoch_admin_lock", original_lock)
        with monkeypatch.context() as config:
            config.setenv("CENTRAL_FALCON_PAPER_EPOCH_ID", EPOCH_ID)
            assert activation.activate_falcon_paper_epoch(**_activation_args(root))["ok"]
        return original_lock(path, error_type)

    monkeypatch.setattr(writer, "falcon_epoch_admin_lock", race_before_lock)
    if operation == "stage":
        with pytest.raises(staging.EpochPreparationError, match="OTHER_ACTIVE_EPOCH"):
            staging.prepare_falcon_paper_epoch(**_second_stage(root))
        assert not (first.parent / "falcon-second-test").exists()
    else:
        args = _activation_args(root)
        if operation == "activate-other":
            args["epoch_id"] = args["confirm_epoch_id"] = "falcon-second-test"
            monkeypatch.setenv("CENTRAL_FALCON_PAPER_EPOCH_ID", args["epoch_id"])
        expected = "OTHER_ACTIVE_EPOCH" if operation == "activate-other" else "MANIFEST_INVALID"
        with pytest.raises(activation.EpochActivationError, match=expected):
            activation.activate_falcon_paper_epoch(**args)
    assert not (first.parent / registry.GLOBAL_ACTIVATION_GUARD_FILENAME).exists()
    monkeypatch.setenv("CENTRAL_FALCON_PAPER_EPOCH_ID", EPOCH_ID)
    assert registry.load_configured_active_falcon_paper_epoch_context(data_root=root).epoch_id == EPOCH_ID


def test_second_active_epoch_is_rejected_without_changing_its_prepared_artifacts(
    monkeypatch, tmp_path
):
    _set_safe_env(monkeypatch)
    root, legacy_latch, first_dir = _prepared_epoch(tmp_path)
    second_id = "falcon-second-test"
    staging.prepare_falcon_paper_epoch(**_second_stage(root))
    activation.activate_falcon_paper_epoch(
        data_root=root,
        epoch_id=EPOCH_ID,
        source_commit=SOURCE_COMMIT,
        confirm_epoch_id=EPOCH_ID,
        confirm_source_commit=SOURCE_COMMIT,
    )
    monkeypatch.setenv("CENTRAL_FALCON_PAPER_EPOCH_ID", second_id)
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


@pytest.mark.parametrize(
    "marker_name",
    [registry.ACTIVATION_RECEIPT_FILENAME, activation._ACTIVATION_ATTEMPT_FILENAME],
)
def test_orphaned_other_epoch_activation_marker_blocks_new_epoch(
    monkeypatch, tmp_path, marker_name
):
    _set_safe_env(monkeypatch)
    root, legacy_latch, first_dir = _prepared_epoch(tmp_path)
    second_id = "falcon-second-test"
    staging.prepare_falcon_paper_epoch(
        data_root=root,
        epoch_id=second_id,
        source_commit=SOURCE_COMMIT,
        signal_candle_cutoff_ms=1_800_000_000_001,
    )
    monkeypatch.setenv("CENTRAL_FALCON_PAPER_EPOCH_ID", second_id)
    second_dir = root / registry.EPOCHS_DIRECTORY / second_id
    marker_path = first_dir / marker_name
    marker_path.write_text("operator review required", encoding="utf-8")
    first_before = {path.name: path.read_bytes() for path in first_dir.iterdir()}
    second_before = {path.name: path.read_bytes() for path in second_dir.iterdir()}
    legacy_before = legacy_latch.read_bytes()

    with pytest.raises(
        activation.EpochActivationError,
        match="FALCON_PAPER_EPOCH_ACTIVATION_LOCKED_FOR_REVIEW",
    ):
        activation.inspect_falcon_paper_epoch_activation(
            data_root=root, epoch_id=second_id, source_commit=SOURCE_COMMIT
        )

    assert {path.name: path.read_bytes() for path in first_dir.iterdir()} == first_before
    assert {path.name: path.read_bytes() for path in second_dir.iterdir()} == second_before
    assert legacy_latch.read_bytes() == legacy_before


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
