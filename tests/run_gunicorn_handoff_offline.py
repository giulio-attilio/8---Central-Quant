"""Gunicorn worker handoff against synthetic data, Linux only.

Run python -I -B tests/run_gunicorn_handoff_offline.py in the same empty
bwrap sandbox as run_falcon_epoch_cold_start_offline.py --mounted.
Use --stop-waiting or --stop-loading for shutdown before runtime startup.
Use --epoch-handoff for real WSGI and bounded Falcon cycles in three workers.
Use --epoch-stop to also request a second handoff during a simulated stop.
Use --stop-interrupted to cancel the first successor while it imports Falcon.
Use --epoch-cancel to interrupt a prepared worker before its first PAPER cycle.
Use --cancel-import or --cancel-routers to interrupt the actual startup hook.
No external exchange, TCP listener, credentials or persistent data.
"""
from contextlib import nullcontext
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch


ROOT = Path("/data")
HERE = Path(__file__).resolve()
PROJECT = HERE.parents[1]
CANCEL_DURING_BOOT = {"--cancel-import": "load_bot", "--cancel-routers": "start_central_command_routers"}
CANCEL_MODES = ("--epoch-cancel", *CANCEL_DURING_BOOT)
STOP_MODES = ("--epoch-stop", "--stop-interrupted")
EPOCH_MODES = ("--epoch-handoff", *STOP_MODES, *CANCEL_MODES)


def checkpoint(phase, stage):
    # Common monotonic clock across the controller, master and workers.
    # Fixed labels and numeric samples only; never emit a payload or exception.
    print(f"CENTRAL_LAB {time.monotonic_ns()} {phase} {stage}", flush=True)


def guard(event, args):
    if event in ("socket.bind", "socket.connect") and args[0].family == socket.AF_UNIX:
        return
    if event in ("socket.bind", "socket.connect", "socket.getaddrinfo",
                 "socket.gethostbyname", "subprocess.Popen", "os.system"):
        print("OFFLINE_BOUNDARY_FAILURE", flush=True)
        raise RuntimeError("External access denied")


def prepare_epoch():
    import run_falcon_epoch_cold_start_offline as fixture

    with (ROOT / "trade_registry.json").open("xb") as shared:
        shared.write(fixture.synthetic_registry())
    prepared = subprocess.run(
        [sys.executable, "-I", "-B", str(fixture.HERE), "prepare", str(ROOT)],
        check=True, timeout=75, stdout=subprocess.PIPE,  # exclude preparation's own drain
        env=dict(os.environ, CQ_OFFLINE_RESTART_ROOT=str(ROOT), CQ_OFFLINE_RUNTIME="--mounted"),
    )
    assert (ROOT / "falcon_paper_persistence_reconciliation.json").read_bytes() == fixture.LATCH
    return fixture.pin_authority(prepared.stdout)


def mark(name):
    with (ROOT / name).open("x") as f:
        f.write(str(os.getpid()))


def receipts(ctx, phase):
    """Snapshot settled bytes before each lease ends, never as input to recovery."""
    import hashlib
    import run_falcon_epoch_cold_start_offline as fixture
    import run_falcon_epoch_crash_offline as trial

    assert (ROOT / "trade_registry.json").read_bytes() == fixture.synthetic_registry()
    assert (ROOT / "falcon_paper_persistence_reconciliation.json").read_bytes() == fixture.LATCH
    positions = ctx.state_path("paper_positions")
    row, = json.loads(positions.read_bytes())
    assert row["symbol"] == "BTCUSDT" and row["paper_epoch_id"] == ctx.epoch_id
    data = json.loads((ROOT / "fake-redis.json").read_bytes())
    streams = {k: data[ctx.redis_key("falcon:" + k)].encode() for k in ("signals", "events")}
    streams["paper_seen"] = ctx.state_path("paper_seen").read_bytes()
    log = ctx.state_path("paper_log").read_bytes().splitlines(keepends=True)
    streams["entry"] = log[0]
    if phase != "replay":
        assert len(log) == 1
    else:
        denial, = [json.loads(line) for line in log[1:]]
        assert denial["event"] == "PAPER_DUPLICATE_BLOCKED" and denial["paper_epoch_id"] == ctx.epoch_id
        assert denial["payload"]["exchange_executor_called"] is False
        for key in ("trade_id", "idempotency_key"):
            assert denial["payload"][key] == row[key]
    if phase != "open":
        trial.verify(positions.parent, {row["trade_id"]: row["symbol"]}, trailing=False,
                     scanner_stop=row["sl_initial"])
        for key in ("paper_positions", "lifecycle_log", "outcome_log", "outcome_stats"):
            streams[key] = ctx.state_path(key).read_bytes()
    digest = {k: hashlib.sha256(v).hexdigest() for k, v in streams.items()}
    if phase != "open":
        prior = "open" if phase == "recover" else "recover"
        previous = json.loads((ROOT / (prior + ".receipt")).read_bytes())
        assert previous.items() <= digest.items(), "settled bytes changed across handoff"
    with (ROOT / (phase + ".receipt")).open("x") as f:
        json.dump(digest, f)
    print("RECEIPTS", phase, len(digest), flush=True)


def load_epoch(mode, pinned, prepared):
    """Load the real app after post_fork. Replace only unbounded loop registration."""
    import run_falcon_epoch_cold_start_offline as fixture
    import run_falcon_epoch_crash_offline as trial
    import falcon_epoch_runtime_fixture as cycles

    phase = "open"
    if (ROOT / "started").exists():
        assert (ROOT / "persisted").exists(), "successor imported before admission finished"
        phase = "replay" if (ROOT / "replacement").exists() else "recover"
        if phase == "replay" and mode in STOP_MODES:
            assert (ROOT / "settled").exists(), "successor imported before stop processing finished"
    if mode == "--stop-interrupted" and phase == "recover" and not (ROOT / "interrupted-done").exists():
        phase = "interrupted"
        mode = "--cancel-import"
        prepared = fixture.activation_snapshot(ROOT)
        held_redis = (ROOT / "fake-redis.json").read_bytes()
        held, = json.loads(prepared["paper_integrated_positions.json"])
    checkpoint(phase, "loading")
    auth = trial.configure_worker(fixture)
    if phase == "interrupted":
        from falcon_paper_epoch_registry import falcon_paper_epoch_stop_is_consistent
        assert held["status"] == "OPEN" and falcon_paper_epoch_stop_is_consistent(held)
    fixture.check_authority(ROOT, pinned, phase + "-before")
    import exchange_manager
    with patch.object(exchange_manager, "get_exchange", return_value=object()):
        import central_wsgi
        import trade_evidence_identity_offset_maintenance_v1 as maintenance
    main = central_wsgi.central_main
    client = central_wsgi.app.test_client()
    startup = main.start_central_runtime_once

    def boot(app, http):
        pause_at = CANCEL_DURING_BOOT.get(mode)
        original = getattr(app, pause_at) if pause_at else None

        def pause(*args, **kwargs):
            result = original(*args, **kwargs)
            assert not app.CENTRAL_RUNTIME_READY and not app.RUNTIME_DRAIN.is_draining()
            assert http.get("/healthz").status_code == 503
            checkpoint(phase, "paused=" + pause_at)
            mark("before-first-cycle")
            deadline = time.monotonic() + 15
            while not app.RUNTIME_DRAIN.is_draining():
                assert time.monotonic() < deadline
                time.sleep(0.02)
            checkpoint(phase, "term-received")
            return result

        captured = []

        def register(*, target, daemon, **kwargs):
            assert daemon
            return SimpleNamespace(start=lambda: captured.append(target))

        with (
            patch.object(app, pause_at, pause) if pause_at else nullcontext(),
            patch.object(app, "threading", wraps=threading) as threads,
            patch.object(app, "acquire_runtime_file_lock", return_value=False),
            patch.object(app, "MEMORY_PROFILER_LOADED", False),
            patch.object(maintenance, "start_auto_maintenance"),
        ):
            threads.Thread.side_effect = register
            startup()
            expected = [] if pause_at == "load_bot" else [app.central_watchdog_loop, app.memory_monitor_loop]
            assert captured == expected
        status = http.get("/healthz").status_code
        checkpoint(phase, f"ready={int(app.CENTRAL_RUNTIME_READY)} draining={int(app.RUNTIME_DRAIN.is_draining())} http={status}")
        if pause_at:
            assert app.RUNTIME_DRAIN.is_draining() and not app.CENTRAL_RUNTIME_READY
            assert status == 503
        else:
            assert app.CENTRAL_RUNTIME_READY and status == 200

    def start():
        checkpoint(phase, "starting")
        try:
            with patch.object(exchange_manager, "get_exchange", return_value=object()):
                bot, _ = cycles.start_falcon(main, client, boot=boot, cancelled_import=mode == "--cancel-import")
            assert bot.FALCON_PAPER_EPOCH_CONTEXT.epoch_id == fixture.EPOCH
            assert bot.RUNTIME_DRAIN is main.RUNTIME_DRAIN
            if mode in CANCEL_MODES:
                assert phase in ("open", "interrupted")
                if mode == "--epoch-cancel":
                    mark("before-first-cycle")
                deadline = time.monotonic() + 15
                while not main.RUNTIME_DRAIN.is_draining():
                    assert time.monotonic() < deadline
                    time.sleep(0.02)
                response = client.get("/healthz")
                expected = "CENTRAL_RUNTIME_NOT_READY" if mode in CANCEL_DURING_BOOT else "HTTP_DRAINING"
                assert response.status_code == 503 and response.get_json()["status"] == expected
                signal = trial.signal_for(bot.FALCON_PAPER_EPOCH_CONTEXT, "BTCUSDT")
                accepted, decision = bot._falcon_process_paper_entry_serialized(signal, {})
                assert accepted is False and decision["status"] == "ENTRY_BLOCKED_RUNTIME_DRAIN"
                assert decision["sent"] is False and decision["send_attempted"] is False
                assert prepared == fixture.activation_snapshot(ROOT), "epoch changed since preparation"
                if phase == "interrupted":
                    assert held_redis == (ROOT / "fake-redis.json").read_bytes()
                    assert (ROOT / "trade_registry.json").read_bytes() == fixture.synthetic_registry()
                    assert (ROOT / "falcon_paper_persistence_reconciliation.json").read_bytes() == fixture.LATCH
                    fixture.check_authority(ROOT, pinned, phase + "-after")
                    mark("interrupted-done")
                checkpoint(phase, "draining http=503 entry=denied")
                return
        except Exception as error:
            trace = error.__traceback__
            while trace.tb_next is not None:
                trace = trace.tb_next
            source = Path(trace.tb_frame.f_code.co_filename).name
            if source not in {HERE.name, "falcon_epoch_runtime_fixture.py", "main.py", "falcon.py"}:
                source = "other"
            checkpoint(phase, f"failed source={source} line={trace.tb_lineno} draining={int(main.RUNTIME_DRAIN.is_draining())}")
            raise
        starter = threading.current_thread()

        def bounded_cycle():
            starter.join(5)
            assert not starter.is_alive(), "startup must not be keeping the drain open"
            epoch_cycle(bot, client, auth, phase, trial, cycles, mode, pinned)

        threading.Thread(target=bounded_cycle, daemon=True).start()

    main.start_central_runtime_once = start
    return central_wsgi.app


def epoch_cycle(bot, client, auth, phase, trial, cycles, mode, pinned):
    import run_falcon_epoch_cold_start_offline as fixture
    import paper_executor_integrated as executor
    import paper_lifecycle as lifecycle

    ctx = bot.FALCON_PAPER_EPOCH_CONTEXT
    positions = ctx.state_path("paper_positions")
    closing = phase == "recover" and mode in STOP_MODES
    write = lifecycle._write_json if closing else executor._write_json

    def hold_after_write(path, payload, **kwargs):
        ok = write(path, payload, **kwargs)
        if path == positions and not (closing and (ROOT / "replacement").exists()):
            row, = json.loads(positions.read_bytes())
            assert ok and row["status"] == ("CLOSED" if closing else "OPEN")
            if closing:
                assert not row["outcome_evaluated"] and row["close_reason"] == "PAPER_DISASTER_STOP"
            assert not bot.RUNTIME_DRAIN.wait_for_shutdown_work(0)
            checkpoint(phase, "position-written")
            mark("replacement" if closing else "started")
            deadline = time.monotonic() + 18
            while not bot.RUNTIME_DRAIN.is_draining():
                assert time.monotonic() < deadline
                time.sleep(0.02)
            assert not bot.RUNTIME_DRAIN.wait_for_shutdown_work(0)
            mark("closing-drain" if closing else "draining")
            while not (ROOT / ("closing-release" if closing else "release")).exists():
                assert time.monotonic() < deadline
                time.sleep(0.02)
        return ok

    def run():
        return trial.exercise(bot, client, auth, phase, "control", cycles, trial.SYMBOLS[:1],
                              scanner=True, draining_stop=closing)

    if phase == "open":
        admit = bot._falcon_process_paper_epoch_entry

        def observe_admission(*args):
            result = admit(*args)
            assert result[0] is True and result[1]["status"] == "PAPER_OPENED"
            assert bot.RUNTIME_DRAIN.is_draining() and not bot.RUNTIME_DRAIN.wait_for_shutdown_work(0)
            issued = json.loads(os.pread(witness.fileno(), 65536, 0))
            assert trial.scanner_evidence(positions.parent, issued, phase) == (1, 1, 1, 1)
            receipts(ctx, phase)
            fixture.check_authority(ROOT, pinned, phase + "-after")
            mark("persisted")
            return result

        with tempfile.TemporaryFile() as witness, patch.object(
            executor, "_write_json", hold_after_write
        ), patch.object(bot, "_falcon_process_paper_epoch_entry", observe_admission):
            os.environ["CQ_SCAN_WITNESS"] = str(os.dup(witness.fileno()))
            assert run() is not False
        return  # post-admission telemetry isn't part of the drain lease
    if closing:
        manage = bot._falcon_manage_paper_epoch_cycle

        def observe_stop():
            result = manage()
            assert bot.RUNTIME_DRAIN.is_draining() and not bot.RUNTIME_DRAIN.wait_for_shutdown_work(0)
            row, = json.loads(positions.read_bytes())
            assert row["outcome_evaluated"] and row["close_reason"] == "PAPER_DISASTER_STOP"
            receipts(ctx, phase)
            fixture.check_authority(ROOT, pinned, phase + "-after")
            mark("settled")
            return result

        with patch.object(lifecycle, "_write_json", hold_after_write), patch.object(
            bot, "_falcon_manage_paper_epoch_cycle", observe_stop
        ):
            run()
        return
    assert run() is True
    receipts(ctx, phase)
    fixture.check_authority(ROOT, pinned, phase + "-after")
    mark({"recover": "replacement", "replay": "replayed"}[phase])


def serve(mode):
    if mode in EPOCH_MODES:
        checkpoint("master", "preparing")
        pinned = prepare_epoch()
        prepared = None
        if mode in CANCEL_MODES:
            import run_falcon_epoch_cold_start_offline as fixture

            # Pin in the master before the worker imports WSGI, not after startup.
            prepared = fixture.activation_snapshot(ROOT)
        checkpoint("master", "prepared")
    sys.addaudithook(guard)
    socket.has_ipv6 = False
    from gunicorn.app.wsgiapp import WSGIApplication
    from runtime_drain_v1 import RuntimeDrainState

    class OfflineApp(WSGIApplication):
        def load(self):
            if mode in EPOCH_MODES:
                return load_epoch(mode, pinned, prepared)
            pid = os.getpid()
            if mode == "--stop-waiting":
                raise AssertionError("WSGI loaded after shutdown while waiting for ownership")
            if mode == "--stop-loading":
                handler = signal.getsignal(signal.SIGTERM)

                def observe_term(sig, frame):
                    handler(sig, frame)
                    (ROOT / "term-received").touch(exist_ok=False)

                signal.signal(signal.SIGTERM, observe_term)
                (ROOT / "loading").touch(exist_ok=False)
                deadline = time.monotonic() + 12
                while not (ROOT / "finish-load").exists():
                    assert time.monotonic() < deadline
                    time.sleep(0.02)
            first = not (ROOT / "started").exists()
            if not first:
                assert (ROOT / "persisted").exists(), "WSGI loaded during drain"
            state = RuntimeDrainState()

            def cycle():
                deadline = time.monotonic() + 20
                while time.monotonic() < deadline:
                    if state.is_draining():
                        (ROOT / "draining").touch(exist_ok=False)
                        break
                    time.sleep(0.02)
                while time.monotonic() < deadline:
                    if (ROOT / "release").exists():
                        (ROOT / "persisted").touch(exist_ok=False)
                        state.leave_management_cycle()
                        return
                    time.sleep(0.02)
                raise AssertionError("missing handoff")

            def start():
                if mode != "--handoff":
                    (ROOT / "unexpected-start").touch(exist_ok=False)
                    return
                if first:
                    assert state.try_enter_management_cycle()
                    threading.Thread(target=cycle, daemon=True).start()
                marker = ROOT / ("started" if first else "replacement")
                with marker.open("x") as file:
                    file.write(str(pid))

            sys.modules["central_wsgi"] = SimpleNamespace(central_main=SimpleNamespace(
                RUNTIME_DRAIN=state, start_central_runtime_once=start,
            ))
            return lambda environ, respond: []

    os.environ.update(RENDER="true", RENDER_SERVICE_ID="synthetic", CENTRAL_AUTO_START_RUNTIME="false")
    sys.argv = ["gunicorn", "--no-control-socket", "--config", "gunicorn.conf.py",
                "--bind", "unix:/tmp/synthetic.sock", "offline:app"]
    OfflineApp().run()


def rehearse(mode):
    epoch = mode in EPOCH_MODES
    with tempfile.TemporaryFile() as log:
        master = subprocess.Popen(
            [sys.executable, "-I", "-B", str(HERE), "child", mode],
            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
        )

        def wait_for(predicate, label):
            deadline = time.monotonic() + (35 if epoch else 12)
            while time.monotonic() < deadline:
                assert master.poll() is None, label
                if predicate():
                    return
                time.sleep(0.02)
            checkpoint("controller", "timeout=" + label)
            raise AssertionError(label)

        def children():
            return Path(f"/proc/{master.pid}/task/{master.pid}/children").read_text().split()

        def handoff():
            wait_for(lambda: (ROOT / "started").stat().st_size if (ROOT / "started").exists()
                     else False, "first startup")
            old = (ROOT / "started").read_text()
            assert children() == [old]
            master.send_signal(signal.SIGTTIN)
            wait_for(lambda: b"CENTRAL_GUNICORN_SCALE_OUT_REJECTED" in os.pread(
                log.fileno(), 65536, 0), "scale-out rejection")
            assert children() == [old]
            new = replace(old)
            if epoch:
                assert (ROOT / "persisted").read_text() == old
                if mode in STOP_MODES:
                    third = replace(new, closing=True)
                    assert (ROOT / "settled").read_text() == new
                else:
                    master.send_signal(signal.SIGHUP)
                    replay = ROOT / "replayed"
                    wait_for(lambda: replay.exists() and children() == [replay.read_text()], "replay")
                    third = replay.read_text()
                assert third not in (old, new)

        def replace(old, *, closing=False):
            master.send_signal(signal.SIGHUP)
            draining = ROOT / ("closing-drain" if closing else "draining")
            marker = ROOT / ("replayed" if closing else "replacement")
            wait_for(draining.exists, "shutdown admission")
            wait_for(lambda: len(children()) == 2, "replacement fork")
            new, = set(children()) - {old}
            lock = ROOT / ".central-gunicorn-worker.lock"

            def contending():
                for fd in Path(f"/proc/{new}/fd").iterdir():
                    try:
                        if fd.readlink() == lock:
                            return True
                    except FileNotFoundError:
                        continue
                return False

            wait_for(contending, "replacement waiting on owner lock")
            assert not marker.exists()
            if epoch:
                assert not (ROOT / ("settled" if closing else "persisted")).exists()
                drained = 2 if mode == "--stop-interrupted" else 1
                assert os.pread(log.fileno(), 65536, 0).count(b"CENTRAL_RUNTIME_DRAIN_COMPLETE") == (drained if closing else 0)
            (ROOT / ("closing-release" if closing else "release")).touch(exist_ok=False)
            if not closing and mode == "--stop-interrupted":
                paused = ROOT / "before-first-cycle"
                wait_for(lambda: children() == [new] and paused.exists() and paused.read_text() == new, "interrupted import")
                assert not marker.exists()
                master.send_signal(signal.SIGHUP)
                wait_for(lambda: (ROOT / "interrupted-done").exists() and new not in children()
                         and len(children()) == 1, "drain interrupted owner")
                assert (ROOT / "interrupted-done").read_text() == new
                new, = children()
            wait_for(lambda: children() == [new] and marker.exists()
                     and marker.read_text() == new, "replacement startup")
            return new

        def shutdown_before_start():
            if mode == "--stop-waiting":
                wait_for(lambda: len(children()) == 1, "first fork")
                worker, = children()
                lock = ROOT / ".central-gunicorn-worker.lock"
                wait_for(lambda: any(fd.readlink() == lock for fd in
                                    Path(f"/proc/{worker}/fd").iterdir()), "worker waiting")
            else:
                wait_for(lambda: (ROOT / "loading").exists(), "worker in WSGI import")
            master.send_signal(signal.SIGTERM)
            if mode == "--stop-loading":
                # Only release load() once the worker has handled SIGTERM.
                wait_for(lambda: (ROOT / "term-received").exists(), "worker received TERM")
                (ROOT / "finish-load").touch(exist_ok=False)
            master.wait(timeout=5)

        try:
            if mode in CANCEL_MODES:
                import run_falcon_epoch_cold_start_offline as fixture

                wait_for(lambda: (ROOT / "before-first-cycle").exists(), "ready for cancellation")
                initial = fixture.activation_snapshot(ROOT)
                assert json.loads(initial["paper_integrated_positions.json"]) == []
                assert not (ROOT / "fake-redis.json").exists()
            elif mode == "--handoff" or epoch:
                handoff()
            else:
                shutdown_before_start()
        finally:
            if master.poll() is None:
                checkpoint("controller", "sending-term")
                master.send_signal(signal.SIGTERM)
            master.wait(timeout=36)
            log.seek(0)
            lines = log.read()
            for line in lines.splitlines():
                if b"CENTRAL_" in line or b"Error" in line or (epoch and line.startswith(
                        (b"PROOF ", b"SOLO ", b"SCAN_REPLAY ", b"EVIDENCE ", b"CYCLE ", b"RECEIPTS ", b"  File "))):
                    print(line.decode(errors="replace"))
        assert master.returncode == 0 and b"OFFLINE_BOUNDARY_FAILURE" not in lines
        assert b"DRAIN_TIMEOUT" not in lines and b"[ERROR]" not in lines
        if epoch:
            assert b"CENTRAL_RUNTIME_STARTUP_FAILED" not in lines and b"Traceback" not in lines
            if mode in CANCEL_MODES:
                if mode in CANCEL_DURING_BOOT:
                    assert lines.count(b"open paused=" + CANCEL_DURING_BOOT[mode].encode()) == 1
                    assert lines.count(b"open term-received") == 1
                    assert lines.count(b"open ready=0 draining=1 http=503") == 1
                assert lines.count(b"CENTRAL_RUNTIME_DRAIN_COMPLETE") == 1
                assert lines.count(b"open draining http=503 entry=denied") == 1
                assert b"position-written" not in lines and not (ROOT / "started").exists()
                assert not (ROOT / "fake-redis.json").exists()
                assert initial == fixture.activation_snapshot(ROOT)
                assert (ROOT / "trade_registry.json").read_bytes() == fixture.synthetic_registry()
                assert (ROOT / "falcon_paper_persistence_reconciliation.json").read_bytes() == fixture.LATCH
                print("OK: cancelled before first cycle, admission denied, epoch and legacy unchanged")
                return
            phases = ["open", "recover", "replay"]
            if mode == "--stop-interrupted":
                phases.insert(1, "interrupted")
                assert lines.count(b"interrupted draining http=503 entry=denied") == 1
                assert lines.count(b"interrupted ready=0 draining=1 http=503") == 1
            assert lines.count(b"CENTRAL_RUNTIME_DRAIN_COMPLETE") == len(phases)
            checks = [line for line in lines.splitlines() if line.endswith(b": activation evidence unchanged")]
            assert checks == [f"{phase}-{side}: activation evidence unchanged".encode()
                              for phase in phases for side in ("before", "after")]
            print(f"AUTHORITY: same preparation proof at all {len(checks)} worker checkpoints")
            assert b"PAPER_DUPLICATE_BLOCKED" in lines and b"RECEIPTS replay 8" in lines
            print(f"OK: {mode} scanner fill under HUP, stop in successor, duplicate blocked on replay")
            return
        if mode != "--handoff":
            assert not (ROOT / "unexpected-start").exists(), "runtime started after SIGTERM"
            print(f"OK: {mode} cancelled without starting runtime")
            return
        assert lines.count(b"CENTRAL_RUNTIME_DRAIN_COMPLETE") == 2
        print("OK: one worker, scale-out refused, handoff after drain, clean shutdown")


if __name__ == "__main__":
    if not (__debug__ and sys.flags.isolated and sys.dont_write_bytecode
            and sys.platform == "linux" and Path.cwd() == PROJECT):
        raise SystemExit("Use isolated Linux bwrap with python -I -B")
    sys.path[:0] = [str(PROJECT), str(HERE.parent)]
    from run_falcon_epoch_cold_start_offline import require_disposable_mount

    require_disposable_mount(ROOT)
    child = sys.argv[1:2] == ["child"]
    args = sys.argv[2:] if child else sys.argv[1:]
    mode = args[0] if args else "--handoff"
    assert len(args) <= 1 and mode in ("--handoff", "--stop-waiting", "--stop-loading", *EPOCH_MODES)
    lock_file = ROOT / ".central-gunicorn-worker.lock"
    assert list(ROOT.iterdir()) == ([lock_file] if child and mode == "--stop-waiting" else [])
    assert set(os.environ) <= {"PATH", "LANG", "LC_CTYPE", "OPENBLAS_NUM_THREADS",
                               "OMP_NUM_THREADS", "PWD", "OLDPWD"}
    if child:
        serve(mode)
    elif mode == "--stop-waiting":
        import fcntl
        with lock_file.open("xb") as owner:
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            rehearse(mode)
    else:
        rehearse(mode)
