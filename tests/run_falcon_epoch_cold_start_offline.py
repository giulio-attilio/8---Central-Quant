"""Independent Python processes over one temporary PAPER store, no external services.

Run from an isolated checkout: python -I -B tests/run_falcon_epoch_cold_start_offline.py
The parent only starts copies of this file. Each child installs the standard
offline guards before importing project code. Redis scan and heartbeat are fake
by default. Add --runtime for WSGI hooks, Flask, real manager cycles and fake Redis GET/SET.
Use --fail-signals or --fail-events to lose a Redis acknowledgement after fill.
Use --seen-conflict to corrupt only the synthetic marker between worker starts.
Use --lost-selectors to restart without routing configuration while a trade is open.
Use --scanner for synthetic OHLCV through the actual Falcon scanner and analyzer.
Use --race for concurrent PAPER admission, management, authenticated HTTP and drain.
"""
from contextlib import ExitStack
from datetime import datetime, timezone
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
LATCH = b'{"version":"FALCON_PAPER_PERSISTENCE_LATCH_V1","reconciliation_required":true,"reason":"FALCON_ACCEPTED_SIGNAL_RECONCILIATION_REQUIRED"}'


def simulate(phase, root):
    assert os.environ.pop("CQ_OFFLINE_RESTART_ROOT", "") == str(root)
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
    if phase == "unbound":
        assert os.environ.get("CQ_OFFLINE_RUNTIME") == "--lost-selectors"
        os.environ.pop("CENTRAL_FALCON_PAPER_EPOCH_ID")
        os.environ.pop("CENTRAL_FALCON_PAPER_EPOCH_SOURCE_COMMIT")
    import falcon_paper_epoch_registry as registry
    import falcon_paper_epoch_staging as staging
    import falcon_paper_epoch_activation as activation
    import paper_executor_integrated as executor
    import paper_lifecycle as lifecycle
    import outcome_evaluator as evaluator
    from falcon_paper_epoch_sizing import build_falcon_paper_epoch_plan
    from falcon_signal_identity import attach_falcon_signal_identity

    assert executor.DATA_DIR == lifecycle.DATA_DIR == evaluator.DATA_DIR == root
    assert executor.REAL_EXECUTION_ENABLED is False
    args = dict(data_root=root, epoch_id=EPOCH, source_commit=COMMIT)
    latch = root / registry.LEGACY_LATCH_FILENAME
    runtime = os.environ.pop("CQ_OFFLINE_RUNTIME", "")
    if phase == "open":
        assert not list(root.iterdir())
        with latch.open("xb") as handle:
            handle.write(LATCH)
        scan = SimpleNamespace(scan=lambda cursor, match, count: (0, []))
        with ExitStack() as setup:
            setup.enter_context(patch.object(activation, "_redis_client_from_env", return_value=scan))
            if runtime == "--scanner":
                # Fixed activation boundary: 09:45 NY on the preceding session.
                for module in (staging, activation):
                    clock = setup.enter_context(patch.object(module, "datetime", wraps=datetime))
                    clock.now.return_value = datetime(2026, 12, 15, 14, 45, tzinfo=timezone.utc)
            staging.prepare_falcon_paper_epoch(**args, signal_candle_cutoff_ms=1)
            assert activation.activate_falcon_paper_epoch(
                **args, confirm_epoch_id=EPOCH, confirm_source_commit=COMMIT,
            )["ok"]
    assert latch.read_bytes() == LATCH
    if phase == "unbound":
        def snapshot():
            # WSGI records its own start and shutdown. Only these two top-level
            # diagnostics may change; every epoch, Redis and legacy byte is pinned.
            diagnostics = {root / "central_runtime_events.jsonl", root / "central_runtime_state.json"}
            return {p: p.read_bytes() for p in root.rglob("*") if p.is_file() and p not in diagnostics}

        previous = snapshot()
        assert root / "synthetic-redis.json" in previous
        fixture = runpy.run_path(str(HERE.with_name("falcon_epoch_runtime_fixture.py")))
        shutdown = fixture["runtime_cycle"](phase, None, None, root, None)
        shutdown()
        current = snapshot()
        assert previous == current, [
            str(p.relative_to(root)) for p in previous.keys() | current.keys()
            if previous.get(p) != current.get(p)
        ]
        print("unbound: admission=blocked positions=unknown storage=unchanged")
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
    if failure and phase != "open":
        assert before["falcon_paper_epoch_open_positions"] is None
        assert before["falcon_reconciliation_required"] is True
        assert before["falcon_reconciliation_status"] == (
            "FALCON_PAPER_EPOCH_SEEN_IDENTITY_CONFLICT" if seen_conflict
            else "FALCON_PAPER_EPOCH_RECONCILIATION_REQUIRED"
        )
    else:
        assert before["falcon_paper_epoch_open_positions"] == int(phase == "close")
    if phase == "open":
        def assert_denied(expected):
            def snapshot():
                return {p.name: p.read_bytes() for p in ctx.epoch_dir.iterdir() if p.is_file()}
            previous = snapshot()
            attempt = executor.execute_paper_from_engine(plan)
            assert attempt["ok"] is False, attempt["payload"]["status"]
            assert attempt["payload"]["status"] == expected, attempt["payload"]["status"]
            assert attempt["payload"]["exchange_executor_called"] is False
            assert snapshot() == previous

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
            phase, ctx, signal, root, failure, scanner=runtime == "--scanner", race=runtime == "--race"
        )
    else:
        sys.modules["main"] = SimpleNamespace(
            CENTRAL_RUNTIME_READY=True, LOADED_BOTS={"FALCON": SimpleNamespace(
                HEALTH=manager, MAX_OPEN_POSITIONS=10, FALCON_MODE="PAPER", FALCON_PAPER_EPOCH_CONFIGURED=True,
                FALCON_PAPER_EPOCH_CONTEXT=ctx, central_trade_registry=ctx.registry,
                **{attr: ctx.redis_key(key) for attr, key in registry.EPOCH_REDIS_BINDINGS.items()},
            )}
        )
        direct_cycle(phase, ctx, plan, manager, positions, assert_denied if phase == "open" else None)

    check_persistence(phase, ctx, positions, latch, root, failure)
    if seen_conflict:
        assert seen_path.read_bytes() == evidence
        assert not executor.get_falcon_paper_epoch_state()["ok"]
        assert executor.get_falcon_paper_epoch_management_state()["falcon_paper_epoch_management_only"]
    if runtime:
        shutdown()
        assert latch.read_bytes() == LATCH


def direct_cycle(phase, ctx, plan, manager, positions, assert_denied):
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
        opened = executor.execute_paper_from_engine(plan)
        assert opened["ok"], opened.get("status")
        position, = json.loads(positions.read_bytes())
        assert position["simulated_fill"]["filled_quantity"] == 0.1
        assert position["simulated_fill"]["exchange_order_sent"] is False
        assert position["simulated_disaster_stop"]["trigger_price"] == 95
        assert position["status"] == "OPEN"
    elif phase == "close":
        pos, = json.loads(positions.read_bytes())
        assert pos["status"] == "OPEN" and pos["entry"] == 100
        closed = lifecycle.update_paper_position_price(
            trade_id=pos["trade_id"], price=94, _falcon_manager_cycle=True, _be_trigger_r=1.5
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


def check_persistence(phase, ctx, positions, latch, root, failure):
    import paper_executor_integrated as executor
    h = executor.paper_integrated_health()
    assert h["falcon_legacy_history_quarantined"] is True
    assert h["state_files_status"] == "PAPER_STATE_FILES_MISSING"
    assert h["real_execution_enabled"] is False
    assert latch.read_bytes() == LATCH
    assert not executor.PAPER_POSITIONS_FILE.exists() and not executor.PAPER_SEEN_FILE.exists()
    assert not (root / "shared_registry.json").exists()
    if failure:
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
    assert h["falcon_paper_epoch_runtime_integration_ready"] is True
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
    if len(sys.argv) == 3 and sys.argv[1] in ("open", "unbound", "close", "replay"):
        simulate(sys.argv[1], Path(sys.argv[2]))
        return
    modes = ("--runtime", "--scanner", "--race", "--fail-signals", "--fail-events",
             "--seen-conflict", "--lost-selectors")
    if sys.argv[1:] and (len(sys.argv) != 2 or sys.argv[1] not in modes):
        raise SystemExit("Expected no flags or one of: " + ", ".join(modes))
    allowed = ("SystemRoot", "WINDIR", "TEMP", "TMP", "TMPDIR", "PATH", "LANG", "LC_ALL")
    env = {key: os.environ[key] for key in allowed if key in os.environ}
    if sys.argv[1:]:
        env["CQ_OFFLINE_RUNTIME"] = sys.argv[1]
    with tempfile.TemporaryDirectory(prefix="cq-synthetic-restart-") as data:
        env["CQ_OFFLINE_RESTART_ROOT"] = str(Path(data).resolve())
        phases = ("open", "close", "replay")
        if sys.argv[1:] == ["--lost-selectors"]:
            phases = ("open", "unbound", "close", "replay")
        for phase in phases:
            subprocess.run(
                [sys.executable, "-I", "-B", str(HERE), phase, str(Path(data).resolve())],
                env=env, check=True, timeout=75,
            )


if __name__ == "__main__":
    main()
