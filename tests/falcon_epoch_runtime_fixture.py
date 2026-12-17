"""Real Flask routes, Falcon manager and serialized scanner entry on synthetic data.

Called only in guarded children by run_falcon_epoch_cold_start_offline.py --runtime.
Gunicorn startup and drain use bounded threads. Bot workers are captured, not started.
No external Redis, notifications, venue or actual order endpoints.
"""
import importlib.util
import json
import os
import platform
import tempfile
import threading
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


def start_worker(main, client):
    """Use the deployed hooks without binding a port or installing process signals."""
    import trade_evidence_identity_offset_maintenance_v1 as maintenance
    spec = importlib.util.spec_from_file_location(
        "offline_gunicorn", Path(__file__).resolve().parents[1] / "gunicorn.conf.py"
    )
    config = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(config)
    installed = {}
    delegated = []
    config.signal = SimpleNamespace(
        SIGTERM=15, SIGINT=2, getsignal=lambda n: lambda sig, frame: delegated.append(sig),
        signal=installed.__setitem__,
    )
    config.on_starting(SimpleNamespace(cfg=config))
    pending, resume = threading.Event(), threading.Event()
    routers = main.start_central_command_routers
    workers = []

    def before_ready():
        pending.set()
        assert resume.wait(15)
        routers()

    def register(*, target, daemon, **kwargs):
        assert daemon
        return SimpleNamespace(start=lambda: workers.append(target))

    with (
        patch.object(main, "threading", wraps=threading) as threads,
        patch.object(main, "acquire_runtime_file_lock", return_value=False),
        patch.object(main, "MEMORY_PROFILER_LOADED", False),
        patch.object(maintenance, "start_auto_maintenance"),
        patch.object(main, "start_central_command_routers", before_ready),
    ):
        threads.Thread.side_effect = register
        config.post_worker_init(None)
        try:
            assert pending.wait(15)
            assert main.CENTRAL_RUNTIME_STARTED and not main.CENTRAL_RUNTIME_READY
            assert client.get("/healthz").status_code == 503
        finally:
            resume.set()
            config._RUNTIME_START_THREAD.join(15)
        assert not config._RUNTIME_START_THREAD.is_alive()
        assert main.CENTRAL_RUNTIME_READY and client.get("/healthz").status_code == 200
        main.start_central_runtime_once()
        assert workers == [main.central_watchdog_loop, main.memory_monitor_loop]

    def shutdown():
        installed[15](15, None)
        config.worker_exit(None, None)
        config._DRAIN_MONITOR_THREAD.join(5)
        assert config._DRAIN_COMPLETE.is_set() and delegated == [15]
        assert not config._DRAIN_MONITOR_THREAD.is_alive()
        assert main.RUNTIME_DRAIN.is_draining() and main.RUNTIME_DRAIN.wait_for_shutdown_work(0)
        assert client.get("/healthz").status_code == 503

    return shutdown


def start_falcon(main, client):
    """Run the WSGI startup hook, capturing worker registrations instead of running loops."""
    load = main.load_bot
    workers = {}

    def load_offline(key, cfg):
        assert key == "FALCON"
        bot = load(key, cfg)
        start = bot.start_central_bot_threads

        def thread(*, target, args, daemon):
            name, loop = args
            assert daemon and target is bot.run_thread_guarded
            assert name not in workers
            return SimpleNamespace(start=lambda: workers.update({name: loop}))

        def register():
            with patch.object(bot, "threading", SimpleNamespace(Thread=thread)), patch.object(
                bot, "safe_send_telegram", return_value=True
            ):
                start()

        bot.start_central_bot_threads = register
        return bot

    assert not main.LOADED_BOTS and not main.BOT_THREADS_STARTED
    with patch.object(main, "load_bot", load_offline):
        shutdown = start_worker(main, client)
    assert set(main.LOADED_BOTS) == main.BOT_THREADS_STARTED == {"FALCON"}
    bot = main.LOADED_BOTS["FALCON"]
    assert bot.record_event._history_single_writer is True
    assert workers == {"scanner": bot.scanner_loop, "management": bot.management_loop,
                       "watchdog": bot.watchdog_loop, "summary": bot.summary_loop}
    return bot, shutdown


def run_once(bot, name, loop, interval, *, concurrent=False):
    """Run the real guarded loop up to its first scheduled sleep."""
    class EndCycle(BaseException):
        pass

    def stop(seconds):
        assert seconds == interval
        raise EndCycle

    with patch.object(bot, "time", wraps=bot.time) as clock:
        clock.sleep.side_effect = stop
        try:
            bot.run_thread_guarded(name, loop)
        except EndCycle:
            pass
        else:
            assert concurrent and bot.RUNTIME_DRAIN.is_draining(), f"{name} returned early"
    assert bot.HEALTH["last_error"] is None, bot.HEALTH["last_error"]
    if not concurrent:
        assert bot.RUNTIME_DRAIN.wait_for_shutdown_work(0)


def scan_once(bot, root, candle_ts):
    """One 09:45 NY breakout, followed by a deliberately extreme unclosed candle."""
    interval = 900_000
    prices = []
    for back in range(100, 0, -1):
        close = 98.5 - (back - 1) * 0.05
        prices.append([candle_ts - back * interval, close - 0.05,
                       close + 0.5, close - 0.5, close, 100.0])
    prices.extend([
        [candle_ts, 98.5, 100.5, 98.0, 100.0, 500.0],
        [candle_ts + interval, 100.0, 190.0, 50.0, 185.0, 900.0],
    ])
    watchlist = root / "offline-watchlist.json"
    watchlist.write_text('["BTCUSDT"]', encoding="utf-8")
    calls = []

    def candles(symbol, *, timeframe, limit):
        calls.append((symbol, timeframe, limit))
        return prices

    with patch.object(bot, "WATCHLIST_FILE", str(watchlist)), patch.object(
        bot, "exchange", SimpleNamespace(fetch_ohlcv=candles)
    ):
        run_once(bot, "scanner", bot.scanner_loop, bot.SCAN_SLEEP_SECONDS)
    assert calls == [("BTC/USDT:USDT", "15m", bot.OHLCV_LIMIT)], calls
    assert bot.HEALTH["watchlist_source"] == str(watchlist)
    return bot.HEALTH["last_signals_sent"]


def check_report(bot, ctx, phase, stored, records):
    import outcome_evaluator
    # Anchor daily assertions to the simulated trade, even across UTC midnight.
    closed = phase != "open"
    now = datetime.fromtimestamp(stored["closed_epoch" if closed else "opened_epoch"], bot.TIMEZONE_BR)
    opened = datetime.fromtimestamp(stored["opened_epoch"], bot.TIMEZONE_BR)
    with patch.object(bot, "agora_sp", return_value=now), patch.dict(records, {
        bot.SIGNALS_KEY: "[]",
        bot.TRADES_KEY: "[]",
        bot.EVENTS_KEY: "[]",
    }):
        report = bot.health_payload()
        assert report["ok"]
        assert report["signals_today"] == int(opened.date() == now.date())
        assert report["trades_closed_today"] == int(closed)
        assert report["stops_today"] == int(closed)
        trades = bot.trades_today()
        if closed:
            trade, = trades
            assert trade["result_pct"] == -6 and trade["result_r"] == stored["r_result"]
            assert trade["giveback_pct"] == 6
            assert bot.trades_month() == trades
            summary = bot.build_summary("DIA", trades)
            assert "Trades encerrados: 1" in summary and "Stops hoje: 1" in summary
            assert "-6,00%" in summary and "Loss: 1" in summary
            with patch.object(outcome_evaluator, "_read_falcon_paper_epoch_outcome_log", return_value=[]):
                import paper_executor_integrated as executor
                status = "FALCON_PAPER_EPOCH_OUTCOME_RECONCILIATION_INVALID"
                health = executor.paper_integrated_health()
                assert not health["falcon_paper_epoch_admission_ready"], "missing outcome admitted"
                assert health["falcon_paper_epoch_runtime_integration_status"] == status
                attempt = executor.execute_paper_from_engine(stored["raw_plan"])
                assert attempt["payload"]["status"] == status, attempt["payload"]["status"]
                try:
                    bot.health_payload()
                except RuntimeError as exc:
                    assert str(exc) == "FALCON_PAPER_EPOCH_REPORT_UNAVAILABLE"
                else:
                    raise AssertionError("reported a closed trade without its outcome")
        else:
            assert not trades


def race_cycle(bot, phase, ctx, signal, read):
    """Park a real writer after its position commit, before seen/outbox commit."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, local
    from runtime_drain_v1 import RuntimeDrainState
    import paper_executor_integrated as executor
    import paper_lifecycle as lifecycle

    opening = phase == "open"
    assert opening or phase == "close"
    assert bot.RUNTIME_DRAIN is executor.RUNTIME_DRAIN
    assert executor._PAPER_EXECUTION_LOCK is lifecycle._PAPER_LIFECYCLE_LOCK
    drain = bot.RUNTIME_DRAIN if opening else RuntimeDrainState()
    writer = executor if opening else lifecycle
    write = writer._write_json
    written, resume = Event(), Event()
    blocked = {name: Event() for name in ("duplicate", "reader")}
    if opening:
        blocked["manager"] = Event()
    role = local()

    class Probe:
        """Signal only after a nonblocking acquire on the underlying lock failed."""
        def __init__(self, lock, roles):
            self.lock, self.roles = lock, roles

        def acquire(self):
            name = getattr(role, "name", None)
            if name in self.roles and name in blocked:
                if self.lock.acquire(False):
                    return True
                blocked[name].set()
            if not self.lock.acquire(timeout=15):
                raise AssertionError("lock timeout: " + role.name)
            return True

        def release(self):
            self.lock.release()

        def __enter__(self):
            return self.acquire()

        def __exit__(self, *_):
            self.release()

    def pause(path, payload):
        ok = write(path, payload)
        if ok and path == ctx.state_path("paper_positions") and not written.is_set():
            row, = payload
            assert row["status"] == ("OPEN" if opening else "CLOSED")
            written.set()
            assert resume.wait(15), "test did not release position writer"
        return ok

    def worker(name):
        role.name = name
        if name == "manager":
            return run_once(bot, "management", bot.management_loop,
                            bot.MANAGEMENT_SLEEP_SECONDS, concurrent=True)
        if name == "reader":
            return read("health")
        return bot._falcon_process_paper_entry_serialized(dict(signal), {})

    positions = Probe(bot.position_mutation_lock, {"manager", "duplicate"})
    storage = Probe(executor._PAPER_EXECUTION_LOCK, {"reader"})
    with patch.object(bot, "RUNTIME_DRAIN", drain), patch.object(
        executor, "RUNTIME_DRAIN", drain
    ), patch.object(bot, "position_mutation_lock", positions), patch.object(
        executor, "_PAPER_EXECUTION_LOCK", storage
    ), patch.object(writer, "_write_json", pause), ThreadPoolExecutor(max_workers=4) as pool:
        owner = pool.submit(worker, "entry" if opening else "manager")
        try:
            assert written.wait(10), "position not persisted"
            jobs = {name: pool.submit(worker, name) for name in blocked}
            for name, event in blocked.items():
                assert event.wait(5) and not jobs[name].done(), name
            if not opening:
                assert drain.begin_draining()
            assert not drain.wait_for_shutdown_work(0)
        finally:
            resume.set()
        first = owner.result(timeout=15)
        accepted, denial = jobs["duplicate"].result(timeout=15)
        health = jobs["reader"].result(timeout=15)
        if opening:
            jobs["manager"].result(timeout=15)
        assert drain.wait_for_shutdown_work(0)
        assert not accepted and not denial.get("paper_executor_called")
        assert not health["real_execution_enabled"]
        assert health["falcon_paper_epoch_open_positions"] == int(opening)
        assert health["falcon_paper_epoch_lifecycle_outbox_pending"] == 0
        assert health["falcon_paper_epoch_entry_log_ready"]
        if opening:
            assert first[0] and first[1]["status"] == "PAPER_OPENED"
            assert denial["status"] == "FALCON_PAPER_ADMISSION_STATE_CHANGED"
            assert denial["reasons"] == ["FALCON_POSITION_ALREADY_OPEN"]
            assert health["falcon_paper_epoch_pending_outcome"] == 0
        else:
            assert denial["status"] == "ENTRY_BLOCKED_RUNTIME_DRAIN"
            assert not health["falcon_paper_epoch_runtime_integration_ready"]
            assert health["falcon_paper_epoch_admission_status"] == denial["status"]
        print(f"race={phase} waited={','.join(blocked)} duplicate={denial['status']}")
        return first


def check_central_exposure(main, client, auth, state, root, phase):
    """The shared exposure view must not hide order evidence or import it into the epoch."""
    path = "/central/positions"
    assert client.get(path).status_code == 401
    legacy = dict(bot="FALCON", trade_id="legacy", mode="PAPER", symbol="ETHUSDT",
                  side="LONG", status="OPEN", execution_sent=False)
    review = dict(legacy, trade_id="review", metadata={"order_id": "fixture"})
    shared = {"ok": True, "open_trades": [legacy, review], "closed_trades": []}
    registry = main.central_trade_registry
    inferred = dict(legacy, trade_id="inferred", source="paper_log")
    del inferred["mode"]
    malformed = dict(legacy, trade_id="malformed", metadata="unreadable")
    fixture = root / f"exposure-{phase}.json"
    stored = {"open_trades": {r["trade_id"]: r for r in (legacy, inferred, malformed, review)},
              "closed_trades": [], "ok": True}
    with fixture.open("x", encoding="utf-8") as handle:
        json.dump(stored, handle)
    original = fixture.read_bytes(), fixture.stat().st_mtime_ns
    with patch.object(registry, "TRADE_REGISTRY_FILE", str(fixture)), patch.object(
        registry, "load_registry", side_effect=AssertionError("unexpected mutating read")
    ) as mutating:
        response = client.get(path, auth=auth)
        assert response.status_code == 200
        assert [r["trade_id"] for r in response.get_json()["positions"]] == [
            "inferred", "malformed", "review", *(row["trade_id"] for row in state["open_positions"])
        ]
        assert main.central_trade_registry_snapshot(
            include_trades=False
        )["falcon_paper_legacy_quarantined_open_count"] == 1
        mutating.assert_not_called()
    assert original == (fixture.read_bytes(), fixture.stat().st_mtime_ns)
    with patch.object(registry, "load_registry_raw_read_only", return_value=shared) as reader, patch.object(
        registry, "load_registry", side_effect=AssertionError("unexpected mutating read")
    ) as mutating:
        response = client.get(path, auth=auth)
        assert response.status_code == 200, response.status_code
        data = response.get_json()
        assert data["falcon_paper_epoch_included"] and data["count"] == len(state["open_positions"]) + 1
        assert data["positions"] == [review, *state["open_positions"]]
        assert main.central_trade_registry_snapshot(
            include_trades=False
        )["falcon_paper_legacy_quarantined_open_count"] == 1
        reader.return_value = {"ok": False}
        unavailable = client.get(path, auth=auth)
        assert unavailable.status_code == 503 and unavailable.get_json()["count"] is None
        mutating.assert_not_called()


def runtime_cycle(phase, ctx, signal, root, failure, *, scanner=False, race=False,
                  lost_projection=False, ack_loss=None):
    import socket
    assert socket.create_connection.__name__ == "forbidden"
    assert os.environ["CENTRAL_AUTO_START_RUNTIME"] == "false"
    assert os.environ["CENTRAL_DATA_DIR"] == str(root)
    auth = ("synthetic", "offline-only")
    os.environ.update(
        ENABLE_FALCON="true", CENTRAL_DEFER_BOT_STARTUP="1",
        CENTRAL_PERSONAL_HTTP_USER=auth[0], CENTRAL_PERSONAL_HTTP_PASSWORD=auth[1],
        UPSTASH_REDIS_REST_URL="https://example.invalid", UPSTASH_REDIS_REST_TOKEN="fake",
    )
    import exchange_manager
    # On Windows pandas asks platform.machine() to shell out. Keep subprocess blocked.
    with patch.object(platform, "machine", return_value="AMD64"), patch.object(
        exchange_manager, "get_exchange", return_value=object()
    ):
        import central_wsgi
    main = central_wsgi.central_main
    if root == Path("/data"):
        assert main._central_persistent_registry_startup_admission_v1() == {
            "ok": True, "status": "PERSISTENT_TRADE_REGISTRY_READY",
        }
    assert not main.CENTRAL_RUNTIME_STARTED and not main.CENTRAL_RUNTIME_READY
    client = central_wsgi.app.test_client()
    prefix = "/paper_integrated/"
    routes = ("health", "falcon_epoch/state", "falcon_epoch/events")
    for route in routes:
        assert client.get(prefix + route).status_code == 401
        assert client.get(prefix + route, auth=auth).status_code == 503
    with patch.object(platform, "machine", return_value="AMD64"), patch.object(
        exchange_manager, "get_exchange", return_value=object()
    ):
        bot, shutdown = start_falcon(main, client)
    if phase == "unbound":
        assert bot.FALCON_PAPER_EPOCH_CONFIGURED and bot.FALCON_PAPER_EPOCH_CONTEXT is None
        assert bot.central_trade_registry is None
        assert bot.falcon_paper_persistence_reconciliation_required()
        assert not bot.falcon_persist_paper_persistence_latch("fixture")["ok"]
        try:
            bot.get_positions()
        except RuntimeError as exc:
            assert str(exc) == "FALCON_PAPER_EPOCH_LEGACY_STATE_READ_BLOCKED"
        else:
            raise AssertionError("legacy fallback after losing epoch selectors")
        response = client.get(prefix + "health", auth=auth)
        health = response.get_json()
        assert response.status_code == 200 and not health["ok"]
        assert not health["real_execution_enabled"] and not health["admission_ready"]
        assert not health["falcon_paper_epoch_admission_ready"]
        assert health["open_positions"] is health["falcon_paper_epoch_open_positions"] is None
        assert client.get(prefix + "falcon_epoch/state", auth=auth).get_json()["ok"] is False
        return shutdown
    assert bot.FALCON_PAPER_EPOCH_CONTEXT.epoch_id == ctx.epoch_id

    def read(route):
        response = main.app.test_client().get(prefix + route, auth=auth)
        data = response.get_json()
        assert response.status_code == 200, (route, response.status_code, data.get("status"))
        if route != "health":
            assert "no-store" in response.headers.get("Cache-Control", "")
            assert data["ok"] and data["runtime_admission_evaluated"] is False
        assert data["falcon_paper_epoch_id"] == ctx.epoch_id
        return data

    redis_path = root / "synthetic-redis.json"
    records = json.loads(redis_path.read_bytes()) if redis_path.exists() else {}
    failing_key = ctx.redis_key("falcon:" + failure) if failure in ("signals", "events") else None
    lost_key = ctx.redis_key("falcon:" + ack_loss) if ack_loss else None
    rejected = []
    busy_at_write = []
    pending_samples = []
    allowed = {ctx.redis_key("falcon:" + key) for key in ("events", "signals", "trades", "funnel")}
    if scanner:
        allowed.add(ctx.redis_key("falcon:last_scanned_candles_by_symbol"))
    touched = set()

    def get(key):
        touched.add(key)
        if lost_projection and not ack_loss and key == bot.SIGNALS_KEY:
            return None
        return records.get(key)

    def put(key, value):
        touched.add(key)
        busy_at_write.append(not bot.RUNTIME_DRAIN.wait_for_shutdown_work(0))
        if key == failing_key:
            rejected.append(key)
            return False
        if key == lost_key:
            # Health must not call back into Redis while its SET is in flight.
            pending_samples.append(read("health"))
            rejected.append(key)
            return True  # ACK but no durable record (e.g. immediate eviction).
        records[key] = value
        redis_path.write_text(json.dumps(records), encoding="utf-8")
        return True

    with patch.object(bot.redis, "get", get), patch.object(bot.redis, "set", put), patch.object(
        bot, "safe_send_telegram", return_value=True
    ) as notify, patch.object(bot, "safe_fetch_price", return_value=94.0) as quote:
        cold = read("health")
        assert cold["falcon_paper_epoch_runtime_integration_ready"] is False
        assert cold["falcon_paper_epoch_manager_ready"] is False
        accepted, detail = bot._falcon_process_paper_entry_serialized(dict(signal), {})
        assert not accepted and not detail.get("paper_executor_called")
        assert detail["status"] == cold["falcon_paper_epoch_runtime_integration_status"]
        latched = failure and phase != "open"
        if not latched:
            initial = read("falcon_epoch/state")
            assert len(initial["open_positions"]) == int(phase == "close")
        latch = ctx.state_path("reconciliation_latch")
        previous = latch.read_bytes()
        if race and phase == "close":
            race_cycle(bot, phase, ctx, signal, read)
        else:
            run_once(bot, "management", bot.management_loop, bot.MANAGEMENT_SLEEP_SECONDS)
        assert bot.HEALTH["falcon_paper_epoch_manager_ready"]
        if phase == "open":
            assert touched == {bot.SIGNALS_KEY, bot.FALCON_PAPER_EPOCH_EVENTS_KEY}
            touched.clear()
        assert quote.call_count == int(phase == "close")
        health = read("health")
        if lost_projection and phase != "open":
            assert health["falcon_reconciliation_required"]
            assert health["falcon_paper_epoch_admission_status"] == "FALCON_PAPER_EPOCH_REDIS_PROJECTION_CONFLICT"
            assert not health["falcon_paper_epoch_runtime_integration_ready"]
            assert not health["falcon_paper_epoch_admission_ready"]
            assert read("falcon_epoch/state")["positions"][0]["status"] == "CLOSED"
            accepted, detail = bot._falcon_process_paper_entry_serialized(dict(signal), {})
            assert not accepted and not detail.get("paper_executor_called")
            assert latch.read_bytes() == previous and not notify.called
            assert not busy_at_write and touched <= allowed
            return shutdown
        if latched:
            assert bot.HEALTH["falcon_paper_epoch_manager_status"] == "MANAGED_WITH_RECONCILIATION_REQUIRED"
            assert not health["falcon_paper_epoch_admission_ready"]
            assert not health["falcon_paper_epoch_runtime_integration_ready"]
            assert latch.read_bytes() == previous
            assert not rejected and not notify.called
            assert set(records) <= allowed and touched <= allowed
            return shutdown
        assert health["falcon_paper_epoch_admission_ready"], health["falcon_paper_epoch_admission_status"]
        assert health["falcon_paper_epoch_runtime_integration_ready"]
        assert not health["real_execution_enabled"]
        if phase == "open":
            from runtime_drain_v1 import RuntimeDrainState
            from falcon_paper_epoch_sizing import build_falcon_paper_epoch_plan
            import paper_executor_integrated as executor
            drained = RuntimeDrainState()
            drained.begin_draining()
            plan = build_falcon_paper_epoch_plan(
                signal, paper_epoch_id=ctx.epoch_id,
                signal_candle_cutoff_ms=ctx.signal_candle_cutoff_ms,
            )
            def snapshot():
                return {p.name: p.read_bytes() for p in ctx.epoch_dir.iterdir() if p.is_file()}
            pristine = snapshot()
            # A healthy heartbeat is insufficient if the worker has drifted
            # from the verified disk authority, Registry or Redis namespace.
            reason = "FALCON_PAPER_EPOCH_MANAGER_BINDING_MISMATCH"
            with patch.object(bot, "SIGNALS_KEY", "falcon:signals"):
                split = read("health")
                assert not split["falcon_paper_epoch_runtime_integration_ready"]
                assert split["falcon_paper_epoch_runtime_integration_status"] == reason
                attempt = executor.execute_paper_from_engine(plan)
                assert not attempt["ok"] and attempt["payload"]["status"] == reason
                accepted, detail = bot._falcon_process_paper_entry_serialized(dict(signal), {})
                assert not accepted and detail["status"] == reason
                assert not detail.get("paper_executor_called")
                assert pristine == snapshot() and not touched and not notify.called
            run_once(bot, "management", bot.management_loop, bot.MANAGEMENT_SLEEP_SECONDS)
            assert read("health")["falcon_paper_epoch_runtime_integration_ready"]
            with patch.object(main, "CENTRAL_RUNTIME_READY", False):
                assert client.get("/healthz").status_code == 503
                starting = executor.paper_integrated_health()
                attempt = executor.execute_paper_from_engine(plan)
                assert not attempt["ok"], attempt["payload"]["status"]
                reason = "FALCON_PAPER_EPOCH_CENTRAL_RUNTIME_NOT_READY"
                assert attempt["payload"]["status"] == reason
                assert not starting["falcon_paper_epoch_runtime_integration_ready"]
                assert starting["falcon_paper_epoch_runtime_integration_status"] == reason
                accepted, detail = bot._falcon_process_paper_entry_serialized(dict(signal), {})
                assert not accepted and detail["status"] == reason
                assert not detail.get("paper_executor_called")
                assert pristine == snapshot() and not touched and not notify.called
            assert client.get("/healthz").status_code == 200
            # A denied scanner attempt invalidates integration until a fresh cycle.
            assert not read("health")["falcon_paper_epoch_runtime_integration_ready"]
            run_once(bot, "management", bot.management_loop, bot.MANAGEMENT_SLEEP_SECONDS)
            assert read("health")["falcon_paper_epoch_runtime_integration_ready"]
            assert pristine == snapshot() and not touched and not notify.called
            with patch.object(bot, "RUNTIME_DRAIN", drained), patch.object(
                executor, "RUNTIME_DRAIN", drained
            ):
                stopping = read("health")
                assert not stopping["falcon_paper_epoch_runtime_integration_ready"]
                assert stopping["falcon_paper_epoch_admission_status"] == "ENTRY_BLOCKED_RUNTIME_DRAIN"
                attempt = executor.execute_paper_from_engine(plan)
                assert not attempt["ok"], attempt["payload"]["status"]
                assert attempt["payload"]["status"] == "ENTRY_BLOCKED_RUNTIME_DRAIN"
                accepted, detail = bot._falcon_process_paper_entry_serialized(dict(signal), {})
                assert not accepted and detail["status"] == "ENTRY_BLOCKED_RUNTIME_DRAIN"
                assert not detail.get("paper_executor_called")
                assert pristine == snapshot() and not touched
        if scanner:
            ts = ctx.signal_candle_cutoff_ms + 86_400_000
            if phase == "open":
                if ack_loss:
                    assert scan_once(bot, root, ts) == 0
                    decision = bot.HEALTH["last_execution_decision"]
                    assert rejected == [lost_key] and lost_key not in records
                    pending, = pending_samples
                    assert pending["falcon_paper_epoch_admission_status"] == "FALCON_PAPER_EPOCH_REDIS_PROJECTION_PENDING"
                    assert not pending["falcon_paper_epoch_runtime_integration_ready"]
                    assert not decision["allowed"] and not notify.called
                    assert decision["position_persisted"] is True
                    assert decision["reconciliation_required"] and decision["paper_executor_called"]
                    assert decision["status"] == "FALCON_PAPER_EPOCH_REDIS_PROJECTION_CONFLICT"
                    assert not decision["exchange_executor_called"] and not decision["sent"]
                    assert latch.read_bytes() == previous
                    stored, = read("falcon_epoch/state")["positions"]
                    assert stored["status"] == "OPEN" and stored["trade_id"] == decision["trade_id"]
                    assert not stored["simulated_fill"]["exchange_order_sent"]
                    assert not read("health")["falcon_paper_epoch_runtime_integration_ready"]
                    history = json.loads(records.get(bot.FALCON_PAPER_EPOCH_EVENTS_KEY, "[]"))
                    assert [row["event_type"] for row in history] == ([] if ack_loss == "events" else ["SIGNAL"])
                    assert bot.RUNTIME_DRAIN.wait_for_shutdown_work(0)
                    assert set(records) <= allowed and touched <= allowed
                    return shutdown
                assert scan_once(bot, root, ctx.signal_candle_cutoff_ms) == 0
                assert bot.HEALTH["last_execution_decision"]["status"] == (
                    "FALCON_SIGNAL_CANDLE_PRECEDES_EPOCH_CUTOFF"
                )
                assert not read("falcon_epoch/state")["positions"] and not notify.called
                assert scan_once(bot, root, ts) == 1, bot.HEALTH.get("last_warning")
                assert notify.call_count == 1
                assert bot.HEALTH["last_execution_decision"]["status"] == "PAPER_OPENED"
            else:
                assert json.loads(records[bot.LAST_CANDLES_KEY]) == {"BTCUSDT": ts}
                if phase == "replay":
                    assert scan_once(bot, root, ts) == 0
                    records.pop(bot.LAST_CANDLES_KEY)
                    assert scan_once(bot, root, ts) == 0
                    assert bot.had_trade_today("BTCUSDT", "2026-12-16")
                    assert not notify.called
            assert bot.RUNTIME_DRAIN.wait_for_shutdown_work(0)
        elif phase != "close":
            signal.update(direction="LONG", range_start_ny="09:30", range_end_ny="09:45",
                          range_minutes=15, range_high=99.0, range_low=95.0)
            assert bot.had_trade_today(signal["symbol"], signal["ny_date"]) == (phase == "replay")
            if race and phase == "open":
                quote.return_value = 100.0
                accepted, decision = race_cycle(bot, phase, ctx, signal, read)
                assert quote.call_count == 1
            else:
                accepted, decision = bot._falcon_process_paper_entry_serialized(signal, {})
            assert bot.RUNTIME_DRAIN.wait_for_shutdown_work(0)
            if phase == "open":
                assert busy_at_write and all(busy_at_write)
            if failure:
                assert rejected == [failing_key], decision.get("status")
                assert not accepted and decision["reconciliation_required"]
                assert not decision["exchange_executor_called"] and decision["paper_executor_called"]
                assert not notify.called
                payload = json.loads(latch.read_bytes())
                assert payload["reconciliation_required"] is True
                assert payload["reason"] == "FALCON_EPOCH_" + failure[:-1].upper() + "_HISTORY_WRITE_FAILED"
                assert payload["paper_epoch_id"] == ctx.epoch_id
                assert set(records) <= allowed and touched <= allowed
                return shutdown
            assert accepted == (phase == "open"), decision.get("status")
            assert decision["exchange_executor_called"] is False
            if accepted:
                assert decision["status"] == "PAPER_OPENED" and decision["paper_notional_usdt"] == 10
            else:
                assert decision["reasons"] == ["FALCON_DAILY_TRADE_ALREADY_RECORDED"]
            assert notify.call_count == int(phase == "open")
        state = read("falcon_epoch/state")
        events = read("falcon_epoch/events")
        if scanner:
            check_central_exposure(main, client, auth, state, root, phase)
            assert read("falcon_epoch/state")["positions"] == state["positions"]
            if phase == "open":
                # Keep the same worker and heartbeat; only disk authority changes.
                with tempfile.TemporaryDirectory(dir=ctx.epoch_dir.parent) as conflict:
                    (Path(conflict) / "manifest.json").write_bytes(b'{"status":"ACTIVE"}')
                    with patch.object(bot.redis, "get") as fetch:
                        blocked = client.get(prefix + "health", auth=auth).get_json()
                        assert blocked["falcon_paper_epoch_admission_ready"] is False
                        assert blocked["falcon_paper_epoch_runtime_integration_ready"] is False
                        assert blocked["falcon_paper_epoch_open_positions"] is None
                        denied = client.get(prefix + "falcon_epoch/state", auth=auth).get_json()
                        assert denied["ok"] is False and denied["positions"] is None
                        response = client.get(prefix + "falcon_epoch/events", auth=auth)
                        assert response.status_code == 503
                        assert response.get_json()["events"] is None
                        fetch.assert_not_called()
                assert read("falcon_epoch/events")["events"] == events["events"]
        assert state["count"] == 1 and len(state["open_positions"]) == int(phase == "open")
        position, = state["positions"]
        assert position["simulated_fill"]["filled_quantity"] == 0.1
        assert position["simulated_fill"]["exchange_order_sent"] is False
        if scanner:
            row, = json.loads(records[bot.SIGNALS_KEY])
            stored, = json.loads(ctx.state_path("paper_positions").read_bytes())
            payload = stored["raw_plan"]["payload"]
            assert row["signal_ts"] == payload["signal_ts"] == ts
            assert row["ny_date"] == position["ny_date"] == "2026-12-16"
            assert row["setup"] == "FALCON15" and row["side"] == "LONG"
            assert row["entry"] == position["entry"] == 100.0
            assert row["range_low"] == 98 and row["range_high"] == 99
            assert row["paper_executor_trade_id"] == stored["trade_id"]
            assert row["signal_id"] == payload["signal_id"]
            assert bot.falcon_signal_identity_receipt(row) == payload["signal_identity_receipt"]
            assert 94 < row["stop"] == position["simulated_disaster_stop"]["trigger_price"] < 98
            check_report(bot, ctx, phase, stored, records)
        else:
            assert position["simulated_disaster_stop"]["trigger_price"] == 95
        assert position["status"] == ("OPEN" if phase == "open" else "CLOSED")
        assert len(json.loads(records[bot.SIGNALS_KEY])) == 1
        assert events["count"] >= 1 and all(
            row["paper_epoch_id"] == ctx.epoch_id for row in events["events"]
        )
        assert set(records) <= allowed, set(records) - allowed
        assert touched <= allowed, touched - allowed
        assert not (root / "shared_registry.json").exists()
    return shutdown
