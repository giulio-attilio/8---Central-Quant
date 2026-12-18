"""Independent Python processes over one temporary PAPER store, no external services.

Run from an isolated checkout: python -I -B tests/run_falcon_epoch_cold_start_offline.py
The parent only starts copies of this file. Each child installs the standard
offline guards before importing project code. Redis scan and heartbeat are fake
by default. Add --runtime for WSGI hooks, Flask, real manager cycles and fake Redis GET/SET.
Use --fail-signals or --fail-events to reject the entire pair after fill.
The --retry/--timeout-{signals,events} aliases now lose the only pair reply:
no resubmission, exact readback on a fresh worker.
Use --seen-conflict to corrupt only the synthetic marker between worker starts.
Use --lost-selectors to restart without routing configuration while a trade is open.
Use --scanner for synthetic OHLCV through the actual Falcon scanner and analyzer.
Use --race for concurrent PAPER admission, management, authenticated HTTP and drain.
Use --mounted only under Linux bwrap --unshare-all with --tmpfs /data and a
read-only isolated export at /tmp/cq-rehearsal-mount/release. No host disk.
It also checks the PREPARED worker across activation and rejects a changed
release with either the old or a retargeted selector. In this mode compare
the original PREPARED bytes to ACTIVE and pin the authority across restarts.
"""
from contextlib import ExitStack, nullcontext, redirect_stdout
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
import json
import os
import runpy
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch

HERE = Path(__file__).resolve()
PROJECT = HERE.parents[1]
EPOCH = "synthetic-restart-v1"
COMMIT = "a" * 40  # fixture, not an assertion of production release identity
OTHER_COMMIT = "b" * 40
BLOCKED_RESTARTS = {
    "unbound": "FALCON_PAPER_EPOCH_SELECTORS_REQUIRED",
    "redirected-unbound": "FALCON_PAPER_EPOCH_SELECTORS_REQUIRED",
    "changed-release": "FALCON_PAPER_EPOCH_RUNTIME_SOURCE_COMMIT_MISMATCH",
    "partial-host": "FALCON_PAPER_EPOCH_RUNTIME_SOURCE_COMMIT_MISMATCH",
    "retargeted-release": "FALCON_PAPER_EPOCH_SOURCE_COMMIT_MISMATCH",
}
LATCH = b'{"version":"FALCON_PAPER_PERSISTENCE_LATCH_V1","reconciliation_required":true,"reason":"FALCON_ACCEPTED_SIGNAL_RECONCILIATION_REQUIRED"}'


def require_disposable_mount(root):
    # Both the parent and each worker must pass before touching any files.
    if not (__debug__ and sys.flags.isolated and sys.dont_write_bytecode
            and sys.platform == "linux" and root == Path("/data")
            and PROJECT == Path("/tmp/cq-rehearsal-mount/release")):
        raise SystemExit("--mounted requires a disposable bwrap sandbox")
    assert not any(key.startswith("RENDER") for key in os.environ)
    assert Path("/proc/1/comm").read_text().strip() == "bwrap"
    assert not Path("/mnt/c").exists() and not (PROJECT / ".env").exists()
    assert os.statvfs(PROJECT).f_flag & os.ST_RDONLY
    interfaces = Path("/proc/net/dev").read_text().splitlines()[2:]
    assert [row.partition(":")[0].strip() for row in interfaces] == ["lo"]
    mounts = Path("/proc/self/mountinfo").read_text().splitlines()
    for target in ("/", "/data"):
        rows = [line for line in mounts if line.split()[4] == target]
        assert len(rows) == 1 and " - tmpfs tmpfs " in rows[0]
    assert not any(row.split()[4].startswith("/data/") for row in mounts)
    assert root.is_mount() and not root.is_symlink()
    assert root.stat().st_dev != root.parent.stat().st_dev


def synthetic_registry():
    # Exercise a nonempty shared registry without using production identifiers.
    return json.dumps({
        "ok": True, "version": "offline-legacy",
        "open_trades": {
            f"legacy-{i}": dict(bot="TURTLE" if i else "FALCON", trade_id=f"legacy-{i}",
                                mode="PAPER", status="OPEN" if i < 9 else "MISSING_FROM_BOTS")
            for i in range(101)
        },
        "closed_trades": [
            dict(bot="TURTLE", trade_id=f"closed-{i}", mode="PAPER", status="CLOSED", filler="a" * 3115)
            for i in range(5913)
        ],
    }, separators=(",", ":")).encode()


def admin_cli(module, options, expected_exit=0):
    """Exercise the same argument parsing, JSON and exit codes as the operator."""
    output = StringIO()
    with redirect_stdout(output):
        code = module.main(options)
    assert code == expected_exit, (module.__name__, code)
    result = json.loads(output.getvalue())
    assert result["ok"] is (expected_exit == 0)
    if result["ok"]:
        assert result["epoch_id"] == EPOCH and result["source_commit"] == COMMIT
        assert result["legacy_history_status"] == "QUARANTINED_UNRECONCILED"
    return result


def activation_snapshot(root):
    epochs = root / "paper_epochs"
    folder = epochs / EPOCH
    assert not epochs.is_symlink() and not folder.is_symlink()
    assert list(epochs.iterdir()) == [folder]
    result = {}
    for path in folder.iterdir():
        assert not path.is_symlink() and path.is_file() and path.stat().st_nlink == 1
        assert path.stat().st_size <= 16384
        result[path.name] = path.read_bytes()
    return result


def check_proof(audit, before, after):
    """Reject malformed copies. Never replace the synthetic documents on disk."""
    from hashlib import sha256

    expected = dict(epoch_id=EPOCH, source_commit=COMMIT, legacy_latch_sha256=sha256(LATCH).hexdigest())
    check = audit["audit_activation"]
    report = check(before, after, **expected)
    assert report["version"] == "FALCON_PAPER_ACTIVATION_EVIDENCE_V1"
    m, a, r = audit["AUTHORITY"]
    assert report["pre_activation_manifest_sha256"] == sha256(before[m]).hexdigest()
    rejected = 0

    def deny(reason, first=before, last=after, **bindings):
        nonlocal rejected
        try:
            check(first, last, **dict(expected, **bindings))
        except audit["EvidenceError"] as exc:
            assert str(exc) == reason, (reason, str(exc))
            rejected += 1
        else:
            raise AssertionError("accepted contradictory proof: " + reason)

    for records in (before, after):
        for name in records:
            less = records.copy()
            del less[name]
            if records is before:
                deny("UNEXPECTED_INVENTORY", first=less)
            else:
                deny("UNEXPECTED_INVENTORY", last=less)
    deny("UNEXPECTED_INVENTORY", last=dict(after, unexpected=b""))
    deny("INVALID_PREPARED", source_commit=OTHER_COMMIT)
    deny("INVALID_PREPARED", epoch_id="different-epoch")
    deny("INVALID_PREPARED", legacy_latch_sha256="0" * 64)
    deny("INVALID_RECEIPT", first={**before, m: before[m] + b" "})
    for field in audit["LOGS"] + audit["STATES"]:
        deny("LEDGER_CHANGED", last={**after, field: after[field] + b" "})
    # A repeated key escaped with a Unicode sequence must also be rejected.
    for field in (m, a, r):
        for data in (b'{"source_commit":"other",' + after[field].strip()[1:],
                     after[field].strip()[:-1] + br',"source_\u0063ommit":"other"}'):
            deny("DUPLICATE_FIELD", last={**after, field: data})
        deny("INVALID_JSON", last={**after, field: after[field][:-3]})
    proof = json.loads(after[r])
    cut = proof["signal_candle_cutoff_ms"]
    assert report["signal_candle_cutoff_ms"] == cut
    for value in (float(cut), float("nan"), float("inf")):
        altered = json.dumps(dict(proof, signal_candle_cutoff_ms=value)).encode()
        deny("INVALID_NUMBER", last={**after, r: altered})
    redis = proof["redis_namespace_audit"]
    for key, value in (("key_count", False), ("scan_calls", True), ("key_prefix", "falcon:"),
                       ("projection_read", "SCAN_ONLY"), ("version", "FALCON_PAPER_EPOCH_REDIS_NAMESPACE_AUDIT_V1"),
                       ("scan_calls", 65), ("completed_at_utc", "2026-12-16T00:00:00+00:00")):
        altered = dict(proof, redis_namespace_audit=dict(redis, **{key: value}))
        deny("INVALID_REDIS_AUDIT", last={**after, r: json.dumps(altered).encode()})
    hidden = json.dumps(proof).replace('"key_count": 0', '"key_count": 1, "key_count": 0')
    deny("DUPLICATE_FIELD", last={**after, r: hidden.encode()})
    for code, field, additions in (
        ("INVALID_ATTEMPT", a, {"status": "IN_PROGRESS"}),
        ("INVALID_ACTIVE", m, {"status": "PREPARED"}),
        ("INVALID_RECEIPT", r, {"signal_candle_cutoff_ms": cut - 1}),
    ):
        changed = json.dumps(dict(json.loads(after[field]), **additions)).encode()
        deny(code, last={**after, field: changed})
    for name, code, additions in (
        ("outcome_stats.json", "STATS_NOT_EMPTY", {"global": {"trades": 1}}),
        ("trade_registry.json", "INVALID_REGISTRY", {"open_trades": {"previous": {}}}),
        ("falcon_paper_epoch_reconciliation.json", "INVALID_NEW_LATCH", {"reconciliation_required": 0}),
    ):
        change = {name: json.dumps(dict(json.loads(before[name]), **additions)).encode()}
        deny(code, first={**before, **change}, last={**after, **change})
    assert check(before, after, **expected) == report
    print("OFFLINE_PROOF", report["version"], "rejected", rejected,
          "before", report["prepared_sha256"], "after", report["activated_sha256"],
          "immutable", report["authority_sha256"], flush=True)
    return report


def pin_authority(output):
    proof, = (line for line in output.splitlines() if line.startswith(b"OFFLINE_PROOF "))
    keys = proof.split()
    assert keys[1] == b"FALCON_PAPER_ACTIVATION_EVIDENCE_V1" and keys[-2] == b"immutable"
    return keys[-1].decode("ascii")


def check_authority(root, pinned, phase):
    audit = runpy.run_path(str(PROJECT / "tools/falcon_epoch_activation_evidence.py"))
    epochs = root / "paper_epochs"
    directory = epochs / EPOCH
    assert not epochs.is_symlink() and not directory.is_symlink() and list(epochs.iterdir()) == [directory]
    authority = {}
    for name in audit["AUTHORITY"]:
        path = directory / name
        assert not path.is_symlink() and path.is_file() and path.stat().st_nlink == 1
        assert path.stat().st_size <= 16384
        authority[name] = path.read_bytes()
    assert audit["authority_digest"](authority) == pinned, phase
    print(f"{phase}: activation evidence unchanged", flush=True)


def simulate(phase, root, *, redis_call=None, redis_reader=None):
    assert os.environ.pop("CQ_OFFLINE_RESTART_ROOT", "") == str(root)
    runtime = os.environ.pop("CQ_OFFLINE_RUNTIME", "")
    scanner_disabled = runtime == "--disabled-scanner" and phase == "close"
    if runtime == "--disabled-scanner":
        runtime = "--mounted"
    if runtime == "--mounted":
        require_disposable_mount(root)
    else:
        assert root.parent == Path(tempfile.gettempdir()).resolve()
        assert root.is_dir() and root.name.startswith("cq-synthetic-restart-")
    assert not root.is_symlink() and not (root / ".env").exists()
    guards = runpy.run_path(str(PROJECT / "tests/run_falcon_pilot_minimal_offline.py"))
    assert guards["socket"].create_connection is guards["forbidden"]
    assert not guards["_LOOPBACK_SERVER_ONLY"]
    os.environ.update(
        CENTRAL_DATA_DIR=str(root), DATA_DIR=str(root),
        TRADE_REGISTRY_FILE=str(root / "shared_registry.json"),
        TRADE_LIFECYCLE_SHADOW_DATA_DIR=str(root),
        CENTRAL_FALCON_PAPER_EPOCH_ID=EPOCH,
        CENTRAL_FALCON_PAPER_EPOCH_SOURCE_COMMIT=COMMIT,
        CENTRAL_PAPER_EXECUTION_ENABLED="true",
        FALCON_MODE="PAPER", BROKER_DRY_RUN="true",
        CENTRAL_REAL_EXECUTION_ENABLED="false", ENABLE_REAL_TRADING="false",
        CENTRAL_REAL_PILOT_ENABLED="false", FALCON_PAPER_NOTIONAL_USDT="10",
    )
    if runtime == "--mounted":
        os.environ.update(RENDER="true", RENDER_SERVICE_ID="synthetic", RENDER_GIT_COMMIT=COMMIT,
                          TRADE_REGISTRY_FILE=str(root / "trade_registry.json"))
    if phase in ("unbound", "redirected-unbound"):
        assert runtime in ("--lost-selectors", "--mounted")
        os.environ.pop("CENTRAL_FALCON_PAPER_EPOCH_ID")
        os.environ.pop("CENTRAL_FALCON_PAPER_EPOCH_SOURCE_COMMIT")
        if phase == "redirected-unbound":
            assert runtime == "--mounted"
            os.environ["CENTRAL_DATA_DIR"] = str(root / "wrong-root")
    elif phase in BLOCKED_RESTARTS:
        assert runtime == "--mounted"
        os.environ["RENDER_GIT_COMMIT"] = OTHER_COMMIT
        if phase == "partial-host":
            # Gunicorn still recognizes the service. Do not switch to local mode.
            os.environ.pop("RENDER")
        if phase == "retargeted-release":
            os.environ["CENTRAL_FALCON_PAPER_EPOCH_SOURCE_COMMIT"] = OTHER_COMMIT
    import falcon_paper_epoch_registry as registry
    import falcon_paper_epoch_staging as staging
    import falcon_paper_epoch_activation as activation
    import paper_executor_integrated as executor
    import paper_lifecycle as lifecycle
    import outcome_evaluator as evaluator
    from falcon_paper_epoch_sizing import build_falcon_paper_epoch_plan
    from falcon_signal_identity import attach_falcon_signal_identity

    runtime_root = root / "wrong-root" if phase == "redirected-unbound" else root
    assert executor.DATA_DIR == lifecycle.DATA_DIR == evaluator.DATA_DIR == runtime_root
    assert executor.REAL_EXECUTION_ENABLED is False
    args = dict(data_root=root, epoch_id=EPOCH, source_commit=COMMIT)
    ack_loss = runtime.removeprefix("--ack-loss-") if runtime in (
        "--ack-loss-signals", "--ack-loss-events"
    ) else None
    scanner = runtime in ("--scanner", "--mounted") or bool(ack_loss)
    latch = root / registry.LEGACY_LATCH_FILENAME
    if phase == "prepare":
        assert runtime == "--mounted"
    if phase == ("prepare" if runtime == "--mounted" else "open"):
        if runtime == "--mounted":
            assert list(root.iterdir()) == [root / "trade_registry.json"]
        else:
            assert not list(root.iterdir())
        with latch.open("xb") as handle:
            handle.write(LATCH)
        scan = SimpleNamespace(scan=lambda cursor, match, count: (0, []),
                               eval_ro=lambda script, keys: ["", -2, "", -2])
        with ExitStack() as setup:
            reader = runpy.run_path(str(HERE.with_name("falcon_epoch_runtime_fixture.py")))["synthetic_reader"]
            setup.enter_context(patch.object(
                activation, "_redis_client_from_env",
                side_effect=lambda: redis_reader(redis_call) if redis_call is not None else reader(scan),
            ))
            if scanner:
                # Fixed activation boundary: 09:45 NY on the preceding session.
                for module in (staging, activation):
                    clock = setup.enter_context(patch.object(module, "datetime", wraps=datetime))
                    clock.now.return_value = datetime(2026, 12, 15, 14, 45, tzinfo=timezone.utc)
            if phase == "prepare":
                common = ["--data-root", str(root), "--epoch-id", EPOCH, "--source-commit", COMMIT]
                options = [*common, "--signal-candle-cutoff-ms", "1"]
                check = admin_cli(staging, options)
                assert check["status"] == "FALCON_PAPER_EPOCH_STAGING_PREFLIGHT_OK"
                assert check["target_is_new"] and not check["activation_performed"]
                assert set(root.iterdir()) == {latch, root / "trade_registry.json"}
                assert latch.read_bytes() == LATCH
                staged = admin_cli(staging, [*options, "--apply"])
                assert not staged["activation_performed"] and not staged["legacy_latch_modified"]
            else:
                staged = staging.prepare_falcon_paper_epoch(**args, signal_candle_cutoff_ms=1)
            assert staged["status"] == "FALCON_PAPER_EPOCH_PREPARED_NOT_ACTIVE"
            if phase == "prepare":
                prepared_files = activation_snapshot(root)
                fixture = runpy.run_path(str(HERE.with_name("falcon_epoch_runtime_fixture.py")))
                shutdown = fixture["runtime_cycle"]("prepare", None, None, root, None)
                check = admin_cli(activation, common)
                assert check["status"] == "FALCON_PAPER_EPOCH_ACTIVATION_PREFLIGHT_OK"
                assert check["prepared_sha256"] == staged["prepared_sha256"]
                assert not check["activation_performed"] and not check["writes_performed"]
                assert check["redis_namespace_audit"]["status"] == "EMPTY"
                assert activation_snapshot(root) == prepared_files and latch.read_bytes() == LATCH
                apply = [*common, "--apply", "--confirm-epoch-id", EPOCH, "--confirm-source-commit", COMMIT,
                         "--confirm-prepared-sha256", staged["prepared_sha256"]]
                result = admin_cli(activation, apply)
                assert result["activation_performed"] and result["writes_performed"]
                active_files = activation_snapshot(root)
                repeat = admin_cli(activation, apply, expected_exit=2)
                assert repeat["review_required"] and repeat["writes_performed"] is None
                assert activation_snapshot(root) == active_files and latch.read_bytes() == LATCH
                print("ADMIN_CLI preflights=2 prepared=1 activated=1 repeat=blocked evidence=unchanged")
            else:
                result = activation.activate_falcon_paper_epoch(
                    **args, confirm_epoch_id=EPOCH, confirm_source_commit=COMMIT,
                    confirm_prepared_sha256=staged["prepared_sha256"],
                )
            assert result["ok"] and result["status"] == "FALCON_PAPER_EPOCH_ACTIVE"
            if phase == "prepare":
                assert not result["runtime_configuration_changed"]
                assert result["signal_candle_cutoff_ms"] == int(clock.now.return_value.timestamp() * 1000)
                audit = runpy.run_path(str(PROJECT / "tools/falcon_epoch_activation_evidence.py"))
                report = check_proof(audit, prepared_files, activation_snapshot(root))
                assert report["prepared_sha256"] == staged["prepared_sha256"] == result["prepared_sha256"]
                assert report["signal_candle_cutoff_ms"] == result["signal_candle_cutoff_ms"]
    assert latch.read_bytes() == LATCH
    if phase in BLOCKED_RESTARTS:
        if phase == "redirected-unbound":
            assert registry.paper_data_mount_verified(runtime_root)
            assert not (runtime_root / registry.EPOCHS_DIRECTORY).exists()

        def snapshot():
            # WSGI records its own start and shutdown. Only these two runtime
            # diagnostics may change; every epoch, Redis and legacy byte is pinned.
            diagnostics = {runtime_root / "central_runtime_events.jsonl", runtime_root / "central_runtime_state.json"}
            return {p: p.read_bytes() for p in root.rglob("*") if p.is_file() and p not in diagnostics}

        previous = snapshot()
        assert root / "synthetic-redis.json" in previous
        try:
            registry.load_configured_active_falcon_paper_epoch_context(data_root=runtime_root)
        except ValueError as exc:
            assert str(exc) == BLOCKED_RESTARTS[phase], (phase, str(exc))
        else:
            raise AssertionError(f"{phase}: loader did not reject an invalid configuration")
        fixture = runpy.run_path(str(HERE.with_name("falcon_epoch_runtime_fixture.py")))
        if phase == "redirected-unbound":
            assert lifecycle._load_falcon_paper_epoch_context() == (None, "ValueError")
            assert evaluator._falcon_paper_epoch_selection_present()
            try:
                executor._paper_state_paths_for_bot("FALCON")
            except ValueError as exc:
                assert str(exc) == BLOCKED_RESTARTS[phase]
            else:
                raise AssertionError("executor returned a ledger under a redirected root")
            health = executor.paper_integrated_health()
            assert not health["admission_ready"] and not health["falcon_paper_epoch_admission_ready"]
            assert health["falcon_paper_epoch_open_positions"] is None
            assert fixture["runtime_cycle"](phase, None, None, runtime_root, None) is None
        else:
            shutdown = fixture["runtime_cycle"]("unbound", None, None, runtime_root, None)
            shutdown()
        current = snapshot()
        if phase == "redirected-unbound":
            # history_manager.ensure_history_files runs on WSGI import before
            # startup admission. Only its six empty placeholders may appear.
            empty = {
                runtime_root / name: b"" for name in (
                    "history_events.jsonl", "decision_log.jsonl", "timeline.jsonl", "closed_trades.jsonl"
                )
            }
            empty.update({runtime_root / name: b"{}" for name in ("history_export.json", "history_seen.json")})
            assert not previous.keys() & empty.keys()
            previous = previous | empty
            print(f"{phase}: registry=missing startup=blocked history_placeholders=6")
        assert previous == current, [
            str(p.relative_to(root)) for p in previous.keys() | current.keys()
            if previous.get(p) != current.get(p)
        ]
        print(f"{phase}: admission=blocked positions=unknown epoch_and_legacy=unchanged reason={BLOCKED_RESTARTS[phase]}")
        return
    ctx = registry.load_configured_active_falcon_paper_epoch_context(data_root=root)
    assert ctx.epoch_id == EPOCH
    cutoff = ctx.signal_candle_cutoff_ms
    ts = (cutoff // 900_000 + 1) * 900_000  # next synthetic 15m candle
    signal = attach_falcon_signal_identity(
        dict(bot="FALCON", symbol="BTCUSDT", side="LONG", setup="FALCON15",
             timeframe="15m", ny_date="2026-12-16", signal_ts=ts, entry=100.0,
             stop=95.0, tp50=110.0, risk_pct=1.0, execution_mode="PAPER"),
        birth_facts=dict(closed_candle_ts=ts, closed_candle_high=101.0,
                         closed_candle_low=99.0, closed_candle_close=100.0,
                         orb_range_high=99.0, orb_range_low=95.0, orb_range_minutes=15,
                         orb_range_start_ny="09:30", orb_range_end_ny="09:45"),
    )
    plan = build_falcon_paper_epoch_plan(signal, paper_epoch_id=EPOCH, signal_candle_cutoff_ms=cutoff)
    assert plan["capital_allocated"] == 10 and plan["requested_qty"] == 0.1

    failure = runtime.removeprefix("--fail-") if runtime.startswith("--fail-") else None
    reply_loss = "signals" if redis_call is not None and os.environ.pop("CQ_OFFLINE_LOST_ACK", "") == "1" else None
    if runtime.startswith(("--retry-", "--timeout-")):
        reply_loss = runtime.rsplit("-", 1)[1]
    lost_projection = bool(ack_loss or (runtime == "--lost-projection" and phase != "open"))
    seen_conflict = runtime == "--seen-conflict" and phase != "open"
    if seen_conflict:
        failure = "seen"
        seen_path = ctx.state_path("paper_seen")
        if phase == "close":
            cache = json.loads(seen_path.read_bytes())
            marker, = cache.values()
            marker["trade_id"] = "synthetic-wrong-trade"
            seen_path.write_text(json.dumps(cache), encoding="utf-8")
        evidence = seen_path.read_bytes()
        marker, = json.loads(evidence).values()
        assert marker["trade_id"] == "synthetic-wrong-trade"
    before = executor.paper_integrated_health()
    assert before["falcon_paper_epoch_runtime_integration_ready"] is False
    if seen_conflict:
        assert before["falcon_paper_epoch_open_positions"] is None
        assert before["falcon_reconciliation_required"] is True
        assert before["falcon_reconciliation_status"] == (
            "FALCON_PAPER_EPOCH_SEEN_IDENTITY_CONFLICT" if seen_conflict
            else "FALCON_PAPER_EPOCH_RECONCILIATION_REQUIRED"
        )
    else:
        assert before["falcon_paper_epoch_open_positions"] == int(phase == "close")
    if phase in ("prepare", "open"):
        def assert_denied(expected):
            def snapshot():
                return {p.name: p.read_bytes() for p in ctx.epoch_dir.iterdir() if p.is_file()}
            previous = snapshot()
            attempt = executor.execute_paper_from_engine(plan)
            assert attempt["ok"] is False, attempt["payload"]["status"]
            assert attempt["payload"]["status"] == expected, attempt["payload"]["status"]
            assert attempt["payload"]["exchange_executor_called"] is False
            assert snapshot() == previous

        if phase == "prepare":
            reason = "FALCON_PAPER_EPOCH_MANAGER_BINDING_MISMATCH"
            assert not before["falcon_paper_epoch_manager_ready"]
            assert before["falcon_paper_epoch_manager_status"] == reason
            assert_denied(reason)
            bot = sys.modules["main"].LOADED_BOTS["FALCON"]
            assert bot.falcon_paper_persistence_reconciliation_required()
            assert_denied("FALCON_PAPER_RECONCILIATION_REQUIRED_IN_MEMORY")
            shutdown()
            assert latch.read_bytes() == LATCH
            assert not (root / "synthetic-redis.json").exists()
            print("prepare: manifest=ACTIVE stale_worker=blocked restart=required")
            return
        assert_denied("FALCON_PAPER_EPOCH_MANAGER_NOT_LOADED")
    manager = dict(
        falcon_paper_persistence_reconciliation_required=False,
        falcon_paper_epoch_manager_ready=True,
        falcon_paper_epoch_runtime_integration_ready=True,
        falcon_paper_epoch_manager_cycle_completed_monotonic=time.monotonic(),
        falcon_paper_epoch_manager_cycle_max_age_seconds=60.0,
    )
    positions = ctx.state_path("paper_positions")
    if runtime:
        fixture = runpy.run_path(str(HERE.with_name("falcon_epoch_runtime_fixture.py")))
        shutdown = fixture["runtime_cycle"](
            phase, ctx, signal, root, failure,
            scanner=scanner, scanner_disabled=scanner_disabled,
            race=runtime == "--race", lost_projection=lost_projection, ack_loss=ack_loss,
            reply_loss=reply_loss, redis_call=redis_call,
        )
    else:
        sys.modules["main"] = SimpleNamespace(
            CENTRAL_RUNTIME_READY=True, LOADED_BOTS={"FALCON": SimpleNamespace(
                HEALTH=manager, ENABLE_FALCON=True, MAX_OPEN_POSITIONS=10, TIMEFRAME="15m",
                _falcon_epoch_watchlist=lambda: ("BTCUSDT",),
                FALCON_MODE="PAPER", FALCON_PAPER_EPOCH_CONFIGURED=True,
                FALCON_PAPER_EPOCH_CONTEXT=ctx, central_trade_registry=ctx.registry,
                _falcon_epoch_entry_evidence=runpy.run_path(
                    str(HERE.with_name("falcon_epoch_runtime_fixture.py"))
                )["synthetic_entry_evidence"],
                **{attr: ctx.redis_key(key) for attr, key in registry.EPOCH_REDIS_BINDINGS.items()},
            )}
        )
        direct_cycle(phase, ctx, plan, signal, manager, positions, assert_denied if phase == "open" else None)

    check_persistence(phase, ctx, positions, latch, root, failure, lost_projection=lost_projection,
                      uncertain=bool(reply_loss and phase == "open"),
                      scanner_disabled=scanner_disabled)
    if seen_conflict:
        assert seen_path.read_bytes() == evidence
        assert not executor.get_falcon_paper_epoch_state()["ok"]
        assert executor.get_falcon_paper_epoch_management_state()["falcon_paper_epoch_management_only"]
    if runtime:
        shutdown()
        assert latch.read_bytes() == LATCH


def direct_cycle(phase, ctx, plan, signal, manager, positions, assert_denied):
    import paper_executor_integrated as executor
    import paper_lifecycle as lifecycle
    cutoff = ctx.signal_candle_cutoff_ms
    if phase == "open":
        with patch.dict(manager, falcon_paper_epoch_manager_cycle_completed_monotonic=time.monotonic() - 61):
            assert_denied("FALCON_PAPER_EPOCH_MANAGER_STALE")
        isolated = ctx.state_path("reconciliation_latch")
        original = isolated.read_bytes()
        isolated.write_text(json.dumps(dict(json.loads(original), reconciliation_required=True)), encoding="utf-8")
        assert_denied("FALCON_PAPER_EPOCH_RECONCILIATION_REQUIRED")
        isolated.write_bytes(original)
        with patch.dict(plan, capital_allocated=100.0, requested_qty=1.0), patch.dict(
            plan["payload"], paper_notional_usdt=100.0
        ):
            assert_denied("FALCON_PAPER_EPOCH_PLAN_SIZE_INVALID")
        with patch.dict(plan["payload"], signal_identity_receipt=None):
            assert_denied("FALCON_PAPER_EPOCH_PLAN_RECEIPT_INVALID")
        with patch.dict(plan["payload"], signal_ts=cutoff):
            assert_denied("FALCON_PAPER_EPOCH_PLAN_CUTOFF_INVALID")
        with patch.dict(plan["payload"]["signal_identity_receipt"], sha256="F" * 64):
            assert_denied("FALCON_PAPER_EPOCH_PLAN_RECEIPT_INVALID")
        with patch.dict(plan, requested_qty=0.2):
            assert_denied("FALCON_PAPER_EPOCH_PLAN_SIZE_INVALID")
        with patch.dict(os.environ, FALCON_PAPER_NOTIONAL_USDT="5"):
            assert_denied("FALCON_PAPER_EPOCH_PLAN_SIZE_INVALID")
        with patch.dict(plan["payload"], mode="LIVE"):
            assert_denied("FALCON_PAPER_EPOCH_PLAN_IDENTITY_MISMATCH")
        import falcon_paper_epoch_sizing as sizing
        ts = plan["payload"]["signal_ts"]
        with patch.object(sizing, "time", wraps=time) as clock:
            clock.time_ns.return_value = (ts + 1_800_000) * 1_000_000
            assert_denied("FALCON_PAPER_ENTRY_CANDLE_NOT_CURRENT")
            clock.time_ns.return_value = (ts + 900_000) * 1_000_000 - 1
            assert_denied("FALCON_PAPER_ENTRY_CANDLE_NOT_CURRENT")
            clock.time_ns.return_value += 1
            assert_denied("FALCON_PAPER_EPOCH_PROJECTION_REQUIRED")
            fixture = runpy.run_path(str(HERE.with_name("falcon_epoch_runtime_fixture.py")))
            pair = fixture["synthetic_proposal"](ctx, plan, signal)
            opened = executor.execute_paper_from_engine(plan, _epoch_projection=pair)
        assert opened["ok"], opened["payload"]["status"]
        fixture["confirm_synthetic_projection"](ctx, pair)
        print("direct: expired, forming and unpaired denied unchanged, closed with evidence accepted")
        position, = json.loads(positions.read_bytes())
        assert position["simulated_fill"]["filled_quantity"] == 0.1
        assert position["simulated_fill"]["exchange_order_sent"] is False
        assert position["simulated_disaster_stop"]["trigger_price"] == 95
        assert position["status"] == "OPEN"
    elif phase == "close":
        pos, = json.loads(positions.read_bytes())
        assert pos["status"] == "OPEN" and pos["entry"] == 100
        closed = lifecycle.update_paper_position_price(
            trade_id=pos["trade_id"], price=94, _falcon_manager_cycle=True, _be_trigger_r=1.5,
            _ticker_ms=time.time_ns() // 1_000_000,
        )
        assert closed["ok"], closed.get("status")
        assert closed["outcome_evaluation"]["evaluated_count"] == 1
    else:
        def durable():
            return {p.name: p.read_bytes() for p in ctx.epoch_dir.iterdir()
                    if p.is_file() and p != ctx.state_path("paper_log")}

        initial = durable()
        duplicate = executor.execute_paper_from_engine(plan)
        assert not duplicate["ok"] and duplicate["payload"]["status"] == "PAPER_DUPLICATE_BLOCKED"
        assert duplicate["payload"]["exchange_executor_called"] is False
        assert initial == durable()


def check_persistence(phase, ctx, positions, latch, root, failure, *, lost_projection=False,
                      uncertain=False, scanner_disabled=False):
    import paper_executor_integrated as executor
    h = executor.paper_integrated_health()
    assert h["falcon_legacy_history_quarantined"] is True
    assert h["state_files_status"] == "PAPER_STATE_FILES_MISSING"
    assert h["real_execution_enabled"] is False
    assert latch.read_bytes() == LATCH
    assert not executor.PAPER_POSITIONS_FILE.exists() and not executor.PAPER_SEEN_FILE.exists()
    assert not (root / "shared_registry.json").exists()
    if failure == "seen":
        assert h["falcon_reconciliation_required"] is True
        assert not h["falcon_paper_epoch_admission_ready"]
        assert not h["falcon_paper_epoch_runtime_integration_ready"]
        pos, = json.loads(positions.read_bytes())
        assert pos["status"] == ("OPEN" if phase == "open" else "CLOSED")
        if phase != "open":
            assert pos["close_reason"] == "PAPER_DISASTER_STOP" and pos["exit_price"] == 94
            assert pos["outcome_evaluated"] is False
            assert len(ctx.state_path("lifecycle_log").read_bytes().splitlines()) == 1
            assert not ctx.state_path("outcome_log").read_bytes()
        print(f"{phase}: fault={failure} pid={os.getpid()} status={pos['status']} admission=blocked")
        return
    if phase != "open":
        pos, = json.loads(positions.read_bytes())
        assert pos["status"] == "CLOSED" and pos["outcome_evaluated"] is True
        assert pos["close_reason"] == "PAPER_DISASTER_STOP" and pos["exit_price"] == 94
        for name in ("lifecycle_log", "outcome_log"):
            assert len(ctx.state_path(name).read_bytes().splitlines()) == 1
    if lost_projection:
        assert h["falcon_reconciliation_required"] is True
        assert h["falcon_paper_epoch_admission_ready"] is False
        assert h["falcon_paper_epoch_admission_status"] == "FALCON_PAPER_EPOCH_REDIS_PROJECTION_CONFLICT"
    if uncertain or failure:
        assert not h["falcon_paper_epoch_admission_ready"]
        receipt = json.loads((ctx.epoch_dir / "paper_opening_receipt.json").read_bytes())
        assert receipt["status"] == "ATTEMPTED"
    if scanner_disabled:
        assert h["falcon_paper_epoch_runtime_integration_status"] == "FALCON_PAPER_EPOCH_SCANNER_DISABLED"
    assert h["falcon_paper_epoch_runtime_integration_ready"] is (not (lost_projection or uncertain or failure or scanner_disabled))
    assert h["falcon_paper_epoch_open_positions"] == int(phase == "open")
    assert h["falcon_paper_epoch_simulated_disaster_closes"] == int(phase != "open")
    assert h["falcon_paper_epoch_pending_outcome"] == h["falcon_paper_epoch_lifecycle_outbox_pending"] == 0
    print(f"{phase}: pid={os.getpid()} open={h['falcon_paper_epoch_open_positions']} "
          f"disaster={h['falcon_paper_epoch_simulated_disaster_closes']} pending=0 legacy=quarantined")


def main():
    if not sys.flags.isolated or not sys.dont_write_bytecode or not __debug__:
        raise SystemExit("Use python -I -B without optimization")
    if os.environ.get("RENDER", "").strip().lower() == "true":
        raise SystemExit("Never run this test on Render")
    if len(sys.argv) == 3 and sys.argv[1] in ("prepare", "open", *BLOCKED_RESTARTS, "close", "replay"):
        if os.environ.pop("CQ_OFFLINE_REDIS_LUA", "") == "1":
            assert os.environ.get("CQ_OFFLINE_RUNTIME") == "--mounted"
            kit = runpy.run_path(str(HERE.with_name("run_falcon_epoch_redis_offline.py")))
            with kit["worker_connection"]() as call:
                simulate(sys.argv[1], Path(sys.argv[2]), redis_call=call, redis_reader=kit["reader"])
        else:
            simulate(sys.argv[1], Path(sys.argv[2]))
        return
    modes = ("--runtime", "--scanner", "--race", "--fail-signals", "--fail-events",
             "--retry-signals", "--retry-events", "--timeout-signals", "--timeout-events",
             "--seen-conflict", "--lost-selectors", "--mounted", "--disabled-scanner", "--lost-projection",
             "--ack-loss-signals", "--ack-loss-events", "--redis-mounted", "--redis-lost")
    if sys.argv[1:] and (len(sys.argv) != 2 or sys.argv[1] not in modes):
        raise SystemExit("Expected no flags or one of: " + ", ".join(modes))
    allowed = ("SystemRoot", "WINDIR", "TEMP", "TMP", "TMPDIR", "PATH", "LANG", "LC_ALL")
    env = {key: os.environ[key] for key in allowed if key in os.environ}
    if sys.argv[1:]:
        env["CQ_OFFLINE_RUNTIME"] = sys.argv[1]
    if sys.argv[1:] in (["--redis-mounted"], ["--redis-lost"]):
        env.update(CQ_OFFLINE_RUNTIME="--mounted", CQ_OFFLINE_REDIS_LUA="1")
        if sys.argv[1:] == ["--redis-lost"]:
            env["CQ_OFFLINE_LOST_ACK"] = "1"
    mounted = env.get("CQ_OFFLINE_RUNTIME") in ("--mounted", "--disabled-scanner")
    if mounted:
        require_disposable_mount(Path("/data"))
        assert not list(Path("/data").iterdir())
        shared = Path("/data/trade_registry.json")
        original = synthetic_registry()
        with shared.open("xb") as handle:
            handle.write(original)
        initial = shared.stat()
    store = nullcontext("/data") if mounted else tempfile.TemporaryDirectory(prefix="cq-synthetic-restart-")
    with store as data:
        env["CQ_OFFLINE_RESTART_ROOT"] = str(Path(data).resolve())
        phases = ("open", "close", "replay")
        if mounted:
            phases = ("prepare", "open", *BLOCKED_RESTARTS, "close", "replay")
        elif sys.argv[1:] == ["--lost-selectors"]:
            phases = ("open", "unbound", "close", "replay")
        for phase in phases:
            child = subprocess.run(
                [sys.executable, "-I", "-B", str(HERE), phase, str(Path(data).resolve())],
                env=env, check=True, timeout=75,
                stdout=subprocess.PIPE if phase == "prepare" else None,
            )
            if mounted:
                if phase == "prepare":
                    sys.stdout.buffer.write(child.stdout)
                    sys.stdout.flush()
                    pinned = pin_authority(child.stdout)
                check_authority(Path(data), pinned, phase)
                current = shared.stat()
                assert current.st_ino == initial.st_ino and current.st_mtime_ns == initial.st_mtime_ns
                assert shared.read_bytes() == original
                print(f"{phase}: synthetic shared registry unchanged ({len(original)} bytes)")


if __name__ == "__main__":
    main()
