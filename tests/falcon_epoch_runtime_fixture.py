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
import time
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


def synthetic_reader(source):
    """Run in-memory SCAN and paired-read fixtures through the real HTTP guard."""
    from base64 import b64encode
    from redis_bandwidth import install_redis_get_timeout

    def encode(item):
        return b64encode(item.encode("utf-8")).decode("ascii") if isinstance(item, str) else item

    class Reader:
        def __init__(self):
            self._http = SimpleNamespace(_client=self)
            install_redis_get_timeout(self)

        def post(self, url, **kwargs):
            assert url == "offline-only"
            command = kwargs["json"]
            if command[0] == "SCAN":
                cursor, keys = source.scan(int(command[1]), match=command[3], count=command[5])
                self.result = cursor, keys
                wire = [encode(str(cursor)), [encode(key) for key in keys]]
            else:
                assert command[0] == "EVAL_RO" and command[2] == 2
                self.result = source.eval_ro(command[1], keys=command[3:])
                wire = [encode(field) for field in self.result]
            return SimpleNamespace(status_code=200, content=json.dumps({"result": wire}).encode())

        def scan(self, cursor, *, match, count):
            self._http._client.post("offline-only", json=["SCAN", str(cursor), "MATCH", match, "COUNT", count])
            return self.result

        def eval_ro(self, script, *, keys):
            self._http._client.post("offline-only", json=["EVAL_RO", script, len(keys), *keys])
            return self.result

        def close(self):
            pass

    return Reader()


def synthetic_proposal(ctx, plan, signal):
    """A pair from the original synthetic observation, never from a stored plan."""
    import paper_executor_integrated as executor

    trade = executor._build_trade_id(plan)
    row = dict(signal, paper_epoch_id=ctx.epoch_id, paper_executor_trade_id=trade)
    decision = dict(trade_id=trade, idempotency_key=plan["idempotency_key"], allowed=True,
                    status="PAPER_OPENED", decision="PAPER_ACCEPTED", paper_executor_called=True,
                    paper_notional_usdt=plan["capital_allocated"], sent=False, send_attempted=False,
                    exchange_executor_called=False)
    event = dict(row, event_type="SIGNAL", trade_id=trade, execution_decision=decision)
    return row, event


def synthetic_entry_evidence(ctx, *, proposed_event=None):
    """Direct executor tests without Redis only simulate a first opening."""
    import paper_executor_integrated as executor

    rows = json.loads(ctx.state_path("paper_positions").read_bytes())
    if proposed_event is not None:
        return executor.EpochAdmissionEvidence.capture(rows, [], proposed_event, None)
    return tuple(row["trade_id"] for row in rows)


def confirm_synthetic_projection(ctx, pair):
    """Simulate a matching readback only in tests without a Redis transport."""
    import paper_executor_integrated as executor

    positions = json.loads(ctx.state_path("paper_positions").read_bytes())
    pending = executor.epoch_pending_projection(ctx, positions)
    assert pending == ("PENDING", *pair, json.loads((ctx.epoch_dir / "paper_opening_receipt.json").read_bytes())["sha256"])
    executor.epoch_pending_projection(ctx, positions, finish="VERIFIED", expected=pending)
    assert executor.epoch_pending_projection(ctx, positions) is None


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
    server = SimpleNamespace(cfg=config)
    worker = SimpleNamespace()
    config.on_starting(server)
    config.post_fork(server, worker)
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
        config.post_worker_init(worker)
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
        config.worker_exit(server, worker)
        if hasattr(worker, "central_runtime_owner"):
            assert not worker.central_runtime_owner.closed
            worker.central_runtime_owner.close()  # simulate process exit
        config._DRAIN_MONITOR_THREAD.join(5)
        assert config._DRAIN_COMPLETE.is_set() and delegated == [15]
        assert not config._DRAIN_MONITOR_THREAD.is_alive()
        assert main.RUNTIME_DRAIN.is_draining() and main.RUNTIME_DRAIN.wait_for_shutdown_work(0)
        assert client.get("/healthz").status_code == 503

    return shutdown


def start_falcon(main, client, *, boot=start_worker, cancelled_import=False):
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
        shutdown = boot(main, client)
    assert set(main.LOADED_BOTS) == {"FALCON"}
    bot = main.LOADED_BOTS["FALCON"]
    assert bot.record_event._history_single_writer is True
    if cancelled_import:
        assert main.RUNTIME_DRAIN.is_draining() and not main.CENTRAL_RUNTIME_READY
        assert not main.BOT_THREADS_STARTED and not workers
        return bot, shutdown
    assert main.BOT_THREADS_STARTED == {"FALCON"}
    assert workers == {"scanner": bot.scanner_loop, "management": bot.management_loop,
                       "watchdog": bot.watchdog_loop, "summary": bot.summary_loop}
    return bot, shutdown


def run_once(bot, name, loop, interval, *, concurrent=False, scan_ms=None):
    """Run the real guarded loop up to its first scheduled sleep."""
    class EndCycle(BaseException):
        pass

    def stop(seconds):
        assert seconds == interval
        raise EndCycle

    candle_clock = patch("falcon_paper_epoch_sizing.time", wraps=time) if scan_ms is not None else nullcontext()
    with patch.object(bot, "time", wraps=bot.time) as clock, candle_clock as source_clock:
        clock.sleep.side_effect = stop
        if scan_ms is not None:
            if isinstance(scan_ms, tuple):
                source_clock.time_ns.side_effect = [ms * 1_000_000 for ms in scan_ms]
            else:
                source_clock.time_ns.return_value = scan_ms * 1_000_000
        try:
            bot.run_thread_guarded(name, loop)
        except EndCycle:
            pass
        else:
            assert concurrent and bot.RUNTIME_DRAIN.is_draining(), f"{name} returned early"
    assert bot.HEALTH["last_error"] is None, bot.HEALTH["last_error"]
    if not concurrent:
        assert bot.RUNTIME_DRAIN.wait_for_shutdown_work(0)


def public_feed():
    """Use the public SDK parsers and shared guards, never market discovery or HTTP."""
    import ccxt
    import exchange_manager

    feed = ccxt.bingx()
    market = dict(id="BTC-USDT", symbol="BTC/USDT:USDT", type="swap", spot=False,
                  swap=True, inverse=False, linear=True, contract=True,
                  base="BTC", quote="USDT", settle="USDT")
    feed.markets = {market["symbol"]: market}
    feed.markets_by_id = {market["id"]: [market]}
    guards = exchange_manager.install_shared_market_data_throttle_guards(feed)
    assert guards["ohlcv"] and guards["ticker"]
    return feed


def scan_once(bot, root, candle_ts, *, fault=None):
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
    # Feed newest first as raw swap klines. The SDK must sort and convert them
    # before Falcon selects the confirmed bar, not the extreme forming candle.
    rows = [
        dict(time=ts, open=str(o), high=str(h), low=str(low), close=str(c), volume=str(v))
        for ts, o, h, low, c, v in reversed(prices)
    ]
    scan_ms = candle_ts + interval + 1000
    if fault == "stale":
        scan_ms += interval
    elif fault == "future":
        scan_ms -= interval
    elif fault == "missing":
        rows.pop(7)
    elif fault == "duplicate":
        rows.insert(7, rows[7].copy())
    elif fault == "inverted":
        rows[7]["high"] = "1"
    elif fault == "rollover":
        scan_ms = (scan_ms, scan_ms + interval)
    elif fault == "executor-rollover":
        # Window at OHLCV read, submission, executor arrival and final disk guard.
        scan_ms = (scan_ms, scan_ms, scan_ms, scan_ms + interval)
    with patch.object(bot, "WATCHLIST_FILE", str(watchlist)), patch.object(
        bot.exchange, "swapV3PublicGetQuoteKlines", return_value={"code": 0, "msg": "", "data": rows}
    ) as candles:
        run_once(bot, "scanner", bot.scanner_loop, bot.SCAN_SLEEP_SECONDS, scan_ms=scan_ms)
    candles.assert_called_once_with({"symbol": "BTC-USDT", "interval": "15m", "limit": bot.OHLCV_LIMIT})
    assert bot.HEALTH["watchlist_source"] == str(watchlist)
    return bot.HEALTH["last_signals_sent"]


def check_report(bot, ctx, phase, stored):
    import outcome_evaluator
    # Anchor daily assertions to the simulated trade, even across UTC midnight.
    closed = phase != "open"
    now = datetime.fromtimestamp(stored["closed_epoch" if closed else "opened_epoch"], bot.TIMEZONE_BR)
    opened = datetime.fromtimestamp(stored["opened_epoch"], bot.TIMEZONE_BR)
    # Hide only reads. The fake Redis persists all keys on SET, so patching
    # the backing store here would flush empty history during a funnel reset.
    hidden = {bot.SIGNALS_KEY, bot.TRADES_KEY, bot.EVENTS_KEY, bot.FALCON_PAPER_EPOCH_EVENTS_KEY}
    get = bot.redis.get

    def report_get(key):
        return "[]" if key in hidden else get(key)

    with patch.object(bot, "agora_sp", return_value=now), patch.object(bot.redis, "get", report_get):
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

    def pause(path, payload, **kwargs):
        ok = write(path, payload, **kwargs)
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


def check_scanner_receipts(ctx, client, auth, phase, root, stored, signal, events, durable):
    """Follow the same synthetic trade through every worker, not just matching totals."""
    def get(route):
        assert client.get(route).status_code == 401
        response = client.get(route, auth=auth)
        data = response.get_json()
        assert response.status_code == 200 and data["ok"], (route, data.get("status"))
        return data

    def log(route, field):
        data = get(route)
        entries = [json.loads(s) for s in ctx.state_path(field).read_bytes().splitlines()]
        assert data["count"] == len(entries) and data["items"] == entries, route
        return entries

    trade = stored["trade_id"]
    key = stored["idempotency_key"]
    opening, = log("/paper_integrated/log", "paper_log")
    assert opening["event"] == "PAPER_TRADE_OPENED" and opening["idempotency_key"] == key
    original = opening["result"]["position"]
    assert original["status"] == "OPEN" and original["idempotency_key"] == key
    assert original["real_exchange_order_id"] is None and not original["exchange_executor_called"]
    fill, stop = original["simulated_fill"], original["simulated_disaster_stop"]
    assert stored["simulated_fill"] == fill and stored["simulated_disaster_stop"] == stop
    assert fill["status"] == "SIMULATED_FULL" and fill["price"] == signal["entry"]
    assert fill["filled_quantity"] == fill["requested_quantity"] == stop["quantity"] == 0.1
    assert fill["filled_at"] == stop["armed_at"] == stored["opened_at"]
    assert fill["exchange_order_sent"] is stop["exchange_order_sent"] is False
    assert stop["close_side"] == "SELL" and stop["trigger_price"] == signal["stop"]
    seen = json.loads(ctx.state_path("paper_seen").read_bytes())
    assert list(seen) == [key] and seen[key]["trade_id"] == trade
    assert events["events"] == json.loads(durable[ctx.redis_key("falcon:events")])
    history = [(item["event_type"], item["execution_decision"]["status"]) for item in events["events"]]
    assert history == [
        ("TRADE_BLOCKED", "FALCON_SIGNAL_CANDLE_PRECEDES_EPOCH_CUTOFF"),
        ("TRADE_BLOCKED", "FALCON_PAPER_ENTRY_CANDLE_NOT_CURRENT"),
        ("SIGNAL", "PAPER_OPENED"),
    ], history
    projected, = [item for item in events["events"] if item["event_type"] == "SIGNAL"]
    assert projected["paper_executor_trade_id"] == signal["paper_executor_trade_id"] == trade
    decision = projected["execution_decision"]
    assert decision["trade_id"] == trade and decision["idempotency_key"] == key
    assert decision["sent"] is decision["send_attempted"] is decision["exchange_executor_called"] is False
    # record_event stores the scanner's short alias in trade_id. Only the
    # full executor id and decision above establish the execution linkage.
    assert projected["paper_epoch_id"] == ctx.epoch_id and projected["trade_id"] == signal["id"]
    for row in (opening, original, stop):
        assert row["paper_epoch_id"] == ctx.epoch_id and row["trade_id"] == trade
    transitions = log("/paper_lifecycle/log", "lifecycle_log")
    outcomes = log("/outcome/log", "outcome_log")
    view = get("/outcome/stats")
    assert view["read_scope"] == "FALCON_EPOCH_STATS_ONLY" and not view["runtime_admission_evaluated"]
    assert view["falcon_paper_epoch_id"] == ctx.epoch_id
    stats = json.loads(ctx.state_path("outcome_stats").read_bytes())
    assert view["stats"] == {"falcon_paper_epoch": stats}
    if phase == "open":
        assert not transitions and not outcomes and stats["evaluated_trade_ids"] == []
    else:
        closing, = transitions
        event, = outcomes
        outcome = event["outcome"]
        marker, = stats["evaluated_closed_executions"]
        assert stats["evaluated_trade_ids"] == [trade] and stats["global"]["trades"] == 1
        assert marker["trade_id"] == marker["identity_record"]["trade_id"] == trade
        assert marker["canonical_key"] == outcome["closed_execution_key"] == stored["outcome_execution_key"]
        assert marker["identity_kind"] == outcome["closed_execution_identity_kind"] == stored["outcome_execution_identity_kind"]
        assert event["paper_epoch_id"] == ctx.epoch_id and event["event"] == "PAPER_OUTCOME_EVALUATED"
        assert closing["paper_event"] == "PAPER_TRADE_CLOSED" and closing["quantity"] == stop["quantity"]
        for item in (closing, outcome):
            for name in ("trade_id", "paper_epoch_id", "bot", "side", "symbol", "entry",
                         "exit_price", "close_reason", "pnl_pct", "r_result"):
                assert item[name] == stored[name], name
        assert stored["pnl_pct"] == stats["global"]["pnl_total_pct"] == -6

    check_worker_witness(ctx, root, phase, durable)


def check_worker_witness(ctx, root, phase, durable):
    # Compare actual bytes with the preceding process. This file is solely
    # a test witness, outside the epoch, never read by the application.
    import hashlib
    names = ["paper_log", "paper_seen"]
    if phase != "open":
        names.extend(("paper_positions", "lifecycle_log", "outcome_log", "outcome_stats"))
    evidence = {name: hashlib.sha256(ctx.state_path(name).read_bytes()).hexdigest() for name in names}
    for name in ("events", "signals"):
        evidence[name] = hashlib.sha256(durable[ctx.redis_key("falcon:" + name)].encode()).hexdigest()
    if phase != "open":
        prior = "open" if phase == "close" else "close"
        expected = json.loads((root / f"receipt-{prior}.json").read_bytes())
        assert all(evidence[k] == v for k, v in expected.items()), "durable receipts changed"
    with (root / f"receipt-{phase}.json").open("x", encoding="ascii") as handle:
        json.dump(evidence, handle)
    print(f"receipts: {phase}, {len(evidence)} streams fingerprinted", flush=True)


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


def check_reply_loss(phase, ctx, root, client, auth):
    """A durable projection alone must not certify a pending settlement."""
    records = json.loads((root / "synthetic-redis.json").read_bytes())
    position, = json.loads(ctx.state_path("paper_positions").read_bytes())
    trade = position["trade_id"]
    opening, = ctx.state_path("paper_log").read_bytes().splitlines()
    assert json.loads(opening)["trade_id"] == trade
    seen = json.loads(ctx.state_path("paper_seen").read_bytes())
    assert list(seen) == [position["idempotency_key"]]
    assert next(iter(seen.values()))["trade_id"] == trade
    signal, = json.loads(records[ctx.redis_key("falcon:signals")])
    assert signal["paper_executor_trade_id"] == trade
    events = json.loads(records.get(ctx.redis_key("falcon:events"), "[]"))
    assert len(events) == 1
    if events:
        assert events[0]["event_type"] == "SIGNAL"
        assert events[0]["paper_executor_trade_id"] == trade
    for route, field in (("/outcome/log", "items"), ("/outcome/stats", "stats")):
        assert client.get(route).status_code == 401
        response = client.get(route, auth=auth)
        assert response.status_code == 200 and response.cache_control.no_store
        view = response.get_json()
        if field == "items":
            assert view["ok"] and view["count"] == len(view[field]) == int(phase != "open")
        else:
            assert view["ok"] and view[field]["falcon_paper_epoch"]["evaluated_trade_ids"] == (
                [] if phase == "open" else [trade]
            )


def runtime_cycle(phase, ctx, signal, root, failure, *, scanner=False, race=False,
                  lost_projection=False, ack_loss=None, reply_loss=None, redis_call=None,
                  scanner_disabled=False):
    import socket
    assert socket.create_connection.__name__ == "forbidden"
    assert os.environ["CENTRAL_AUTO_START_RUNTIME"] == "false"
    assert os.environ["CENTRAL_DATA_DIR"] == str(root)
    auth = ("synthetic", "offline-only")
    os.environ.update(
        ENABLE_FALCON=" true " if scanner_disabled else "true", CENTRAL_DEFER_BOT_STARTUP="1",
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
    if phase == "redirected-unbound":
        # The empty subdirectory also lacks the Central Registry. Require the
        # actual startup refusal instead of manufacturing a second Registry.
        assert main._trpsf_v1_active_file() == root / "trade_registry.json"
        assert main._central_persistent_registry_startup_admission_v1() == {
            "ok": False, "status": "PERSISTENT_TRADE_REGISTRY_MISSING",
        }
        try:
            main.start_central_runtime_once()
        except RuntimeError as exc:
            assert str(exc) == "CENTRAL_RUNTIME_STARTUP_BLOCKED:PERSISTENT_TRADE_REGISTRY_MISSING"
        else:
            raise AssertionError("runtime started under the redirected root")
        assert not main.CENTRAL_RUNTIME_STARTED and not main.CENTRAL_RUNTIME_READY
        assert client.get("/healthz").status_code == 503
        return None
    with patch.object(platform, "machine", return_value="AMD64"), patch.object(
        exchange_manager, "get_exchange", return_value=object()
    ):
        bot, shutdown = start_falcon(main, client)
    if phase in ("unbound", "prepare"):
        assert bot.FALCON_PAPER_EPOCH_CONFIGURED and bot.FALCON_PAPER_EPOCH_CONTEXT is None
        assert bot.central_trade_registry is None
        # Loading PREPARED without a first management tick must be safe even
        # before an explicit latch check sets the independent in-memory block.
        if phase == "unbound":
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
        assert health["falcon_reconciliation_required"] is True
        assert health["falcon_paper_epoch_runtime_integration_ready"] is False
        state = client.get(prefix + "falcon_epoch/state", auth=auth).get_json()
        assert state["ok"] is False and state["open_positions"] is None
        events = client.get(prefix + "falcon_epoch/events", auth=auth)
        assert events.status_code == 503
        assert events.get_json()["ok"] is False and events.get_json()["events"] is None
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
    timeout_key = ctx.redis_key("falcon:" + reply_loss) if reply_loss else None
    attempts = []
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

    def projection_sample(script, *, keys):
        assert keys == [ctx.redis_key("falcon:signals"), ctx.redis_key("falcon:events")]
        assert "PTTL" in script
        return [field for value in map(get, keys)
                for field in (value or "", -2 if value is None else -1)]

    import httpx

    def respond(request):
        command, script, count, signals, events, *args = json.loads(request.content)
        assert request.url.host == "example.invalid"
        if command == "EVAL_RO":
            from base64 import b64encode
            assert count == 2 and not args
            values = projection_sample(script, keys=[signals, events])
            if redis_call is not None:
                actual = redis_call(command, script, count, signals, events)
                assert actual == values
                values = actual
            return httpx.Response(200, json={"result": [
                b64encode(value.encode()).decode() if isinstance(value, str) else value for value in values
            ]})
        assert command == "EVAL" and count == 2 and "MSET" in script
        assert request.headers["Upstash-Encoding"] == "base64"
        assert [signals, events] == [bot.SIGNALS_KEY, bot.FALCON_PAPER_EPOCH_EVENTS_KEY]
        assert len(args) == 6 and args[3]
        assert bool(args[2]) == (json.loads(args[3])[-1]["event_type"] == "SIGNAL")
        assert args[:2] == [records.get(key, "") for key in (signals, events)]
        assert args[4:] == ["1" if key in records else "0" for key in (signals, events)]
        attempts.append(request.content)
        busy_at_write.append(not bot.RUNTIME_DRAIN.wait_for_shutdown_work(0))
        touched.update((signals, events))
        if redis_call is not None:
            assert not (lost_projection or failure or ack_loss)
            assert redis_call(command, script, count, signals, events, *args) == 1
        if failing_key:
            rejected.append(failing_key)
            return httpx.Response(200, json={"result": 0})
        if lost_key:
            pending_samples.append(read("health"))
            rejected.append(lost_key)
        records.update({key: value for key, value in zip((signals, events), args[2:4]) if value and key != lost_key})
        redis_path.write_text(json.dumps(records), encoding="utf-8")
        if timeout_key and args[2]:
            raise httpx.ReadTimeout("synthetic lost reply", request=request)
        return httpx.Response(200, json={"result": 1})

    def put(key, value):
        assert key not in (bot.SIGNALS_KEY, bot.FALCON_PAPER_EPOCH_EVENTS_KEY)
        touched.add(key)
        busy_at_write.append(not bot.RUNTIME_DRAIN.wait_for_shutdown_work(0))
        records[key] = value
        redis_path.write_text(json.dumps(records), encoding="utf-8")
        return True

    feed = public_feed()
    source_ms = []

    def sample(request):
        source_ms.append(time.time_ns() // 1_000_000)
        tick = dict(symbol="BTC-USDT", lastPrice="100.0" if phase == "open" else "94.0",
                    lastQty="1", closeTime=str(source_ms[-1]))
        return {"code": 0, "msg": "", "data": [tick]}

    with httpx.Client(transport=httpx.MockTransport(respond)) as transport, patch.object(
        bot.redis._http._client, "_delegate", transport
    ), patch.object(
        bot.redis, "get", get
    ), patch.object(bot.redis, "set", put), patch.object(
        bot, "safe_send_telegram", return_value=True
    ) as notify, patch.object(bot, "exchange", feed), patch.object(
        feed, "swapV2PublicGetQuoteTicker", side_effect=sample
    ) as quote:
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
        if scanner and phase == "close" and not lost_projection:
            # The unified parser may return the requested BTC pair even though
            # the raw quote belongs to a different contract. Do not act on it.
            before = {p: p.read_bytes() for p in ctx.epoch_dir.iterdir() if p.is_file()}
            redis_before = redis_path.read_bytes()
            wrong = dict(symbol="OTHER-USDT", lastQty="1", lastPrice="90.0",
                         closeTime=str(time.time_ns() // 1_000_000))
            with patch.object(feed, "swapV2PublicGetQuoteTicker",
                              return_value={"code": 0, "msg": "", "data": [wrong]}) as bad:
                run_once(bot, "management", bot.management_loop, bot.MANAGEMENT_SLEEP_SECONDS)
            bad.assert_called_once_with({"symbol": "BTC-USDT"})
            denied = read("health")
            assert not denied["falcon_paper_epoch_manager_ready"]
            assert not denied["falcon_paper_epoch_runtime_integration_ready"]
            assert "PAPER_PRICE_UNAVAILABLE" in denied["falcon_paper_epoch_manager_status"]
            assert denied["falcon_paper_epoch_open_positions"] == 1
            assert denied["falcon_paper_epoch_pending_outcome"] == 0
            accepted, detail = bot._falcon_process_paper_entry_serialized(dict(signal), {})
            assert not accepted and not detail.get("paper_executor_called")
            assert detail["status"] == denied["falcon_paper_epoch_runtime_integration_status"]
            assert not busy_at_write and not notify.called
            assert redis_path.read_bytes() == redis_before
            assert before == {p: p.read_bytes() for p in ctx.epoch_dir.iterdir() if p.is_file()}
            print("ticker: wrong contract denied, entry blocked, epoch and Redis unchanged")
        if race and phase == "close":
            race_cycle(bot, phase, ctx, signal, read)
        elif scanner and phase == "close" and not (lost_projection or scanner_disabled or latched):
            with patch.object(bot, "WATCHLIST_FILE", str(root / "absent-falcon.json")):
                run_once(bot, "management", bot.management_loop, bot.MANAGEMENT_SLEEP_SECONDS)
                blocked = read("health")
                assert blocked["falcon_paper_epoch_simulated_disaster_closes"] == 1
                assert not blocked["falcon_paper_epoch_runtime_integration_ready"]
                assert blocked["falcon_paper_epoch_runtime_integration_status"] == "FALCON_PAPER_EPOCH_WATCHLIST_INVALID"
                print("watchlist: protective stop executed without entry list")
        else:
            run_once(bot, "management", bot.management_loop, bot.MANAGEMENT_SLEEP_SECONDS)
        assert bot.HEALTH["falcon_paper_epoch_manager_ready"], bot.HEALTH["last_warning"]
        if phase == "open":
            assert touched == {bot.SIGNALS_KEY, bot.FALCON_PAPER_EPOCH_EVENTS_KEY}
            touched.clear()
        if phase == "close":
            quote.assert_called_once_with({"symbol": "BTC-USDT"})
            managed, = json.loads(ctx.state_path("paper_positions").read_bytes())
            assert source_ms == [managed["last_ticker_ms"]]
            assert managed["management_cycles"] == 1 + int(race)
        else:
            quote.assert_not_called()
        health = read("health")
        if reply_loss and phase != "open":
            assert not busy_at_write and not attempts
            assert records == json.loads(redis_path.read_bytes())
            if not scanner:
                check_reply_loss(phase, ctx, root, client, auth)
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
            if failing_key:
                assert not busy_at_write and not attempts
                assert not records and not redis_path.exists()
                accepted, detail = bot._falcon_process_paper_entry_serialized(dict(signal), {})
                assert not accepted and not detail.get("paper_executor_called")
                assert not busy_at_write and not attempts
            assert not health["falcon_paper_epoch_admission_ready"]
            assert not health["falcon_paper_epoch_runtime_integration_ready"]
            assert latch.read_bytes() == previous
            assert not rejected and not notify.called
            assert set(records) <= allowed and touched <= allowed
            return shutdown
        if scanner_disabled:
            assert phase == "close" and main.env_bool("ENABLE_FALCON") and bot.ENABLE_FALCON is False
            reason = "FALCON_PAPER_EPOCH_SCANNER_DISABLED"
            assert not health["falcon_paper_epoch_runtime_integration_ready"]
            assert health["falcon_paper_epoch_runtime_integration_status"] == reason
            assert not health["admission_ready"] and not health["falcon_paper_epoch_admission_ready"]
            assert not bot.HEALTH["falcon_paper_epoch_runtime_integration_ready"]
            assert bot.HEALTH["falcon_paper_epoch_runtime_integration_status"] == reason
            assert health["falcon_paper_epoch_simulated_disaster_closes"] == 1
            accepted, detail = bot._falcon_process_paper_entry_serialized(dict(signal), {})
            assert not accepted and detail["status"] == reason and not detail.get("paper_executor_called")
            print("scanner: disabled at restart, new entry blocked, protective stop preserved")
        else:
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
            if scanner:
                path = root / "offline-validation-watchlist.json"
                with patch.object(bot, "WATCHLIST_FILE", str(path)), patch.object(bot, "safe_fetch_ohlcv") as quotes:
                    for raw in (None, "[", "[]", '["BTCUSDT",null]', '["BTCUSDT",""]',
                                '["BTC/ETH"]', '{"symbols":["BTCUSDT"],"watchlist":["ETHUSDT"]}',
                                '{"symbols":[],"symbols":["BTCUSDT"]}'):
                        if raw is not None:
                            path.write_text(raw, encoding="utf-8")
                        run_once(bot, "scanner", bot.scanner_loop, bot.SCAN_SLEEP_SECONDS)
                        assert bot.HEALTH["watchlist_source"] is None
                        assert bot.HEALTH["watchlist_fallback_used"] is False
                        assert bot.HEALTH["last_watchlist_count"] == 0
                        assert bot.HEALTH["watchlist_error"] == "FALCON_PAPER_EPOCH_WATCHLIST_INVALID"
                        assert not read("health")["falcon_paper_epoch_runtime_integration_ready"]
                        quotes.assert_not_called()
                        assert pristine == snapshot() and not touched and not notify.called
                    path.write_text('{"symbols":["ETH/USDT:USDT","btc","BTCUSDT"]}', encoding="utf-8")
                    assert bot.load_watchlist() == ["BTCUSDT", "ETHUSDT"]
                    assert bot.HEALTH["watchlist_error"] is None
                    assert read("health")["falcon_paper_epoch_runtime_integration_ready"]
                    print("watchlist: eight invalid sources denied before quotes; explicit list restored")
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
            rollover_ts = ctx.signal_candle_cutoff_ms + 86_400_000
            ts = rollover_ts + 86_400_000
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
                for fault in ("stale", "future", "missing", "duplicate", "inverted"):
                    assert scan_once(bot, root, rollover_ts, fault=fault) == 0, fault
                    assert "PAPER_ENTRY_CANDLES_UNVERIFIED" in bot.HEALTH["last_warning"], fault
                    assert not read("falcon_epoch/state")["positions"] and not notify.called
                    assert json.loads(records[bot.LAST_CANDLES_KEY]) == {"BTCUSDT": ctx.signal_candle_cutoff_ms}
                in_executor = root == Path("/data")
                fault = "executor-rollover" if in_executor else "rollover"
                assert scan_once(bot, root, rollover_ts, fault=fault) == 0
                decision = bot.HEALTH["last_execution_decision"]
                assert decision["status"] == "FALCON_PAPER_ENTRY_CANDLE_NOT_CURRENT"
                assert bool(decision.get("paper_executor_called")) == in_executor
                assert not decision.get("position_persisted") and not decision.get("reconciliation_required")
                assert not decision["exchange_executor_called"] and not notify.called
                assert latch.read_bytes() == previous
                assert not read("falcon_epoch/state")["positions"]
                assert bot.SIGNALS_KEY not in records
                print(f"candles: stale, future, gap, duplicate, inverted, {fault} denied")
                assert json.loads(records[bot.LAST_CANDLES_KEY]) == {"BTCUSDT": rollover_ts}
                if reply_loss:
                    assert redis_call is not None and scan_once(bot, root, ts) == 0
                    decision = bot.HEALTH["last_execution_decision"]
                    assert decision["position_persisted"] and decision["reconciliation_required"]
                    assert not decision["allowed"] and not decision["exchange_executor_called"]
                    assert not notify.called and not read("health")["falcon_paper_epoch_admission_ready"]
                    assert len(attempts) == 3 and json.loads(attempts[-1])[7]
                    assert json.loads(records[bot.LAST_CANDLES_KEY]) == {"BTCUSDT": rollover_ts}
                    assert bot.RUNTIME_DRAIN.wait_for_shutdown_work(0)
                    durable = json.loads(redis_path.read_bytes())
                    assert records == durable
                    # Snapshot the committed bytes now, not after the manager
                    # resolves the ATTEMPTED receipt in the next process.
                    check_worker_witness(ctx, root, phase, durable)
                    assert set(records) <= allowed and touched <= allowed
                    print("REDIS_LOST_ACK applied=1 admission=blocked notified=0")
                    return shutdown
                assert scan_once(bot, root, ts) == 1, bot.HEALTH.get("last_warning")
                assert notify.call_count == 1
                assert bot.HEALTH["last_execution_decision"]["status"] == "PAPER_OPENED"
            else:
                # An unconfirmed opening stops the scan before its candle is
                # committed. The ledger, not the memo, has to prevent a replay.
                expected_ts = rollover_ts if reply_loss else ts
                assert json.loads(records[bot.LAST_CANDLES_KEY]) == {"BTCUSDT": expected_ts}
                if phase == "replay":
                    assert scan_once(bot, root, ts) == 0
                    assert json.loads(records[bot.LAST_CANDLES_KEY]) == {"BTCUSDT": ts}
                    records.pop(bot.LAST_CANDLES_KEY)
                    assert scan_once(bot, root, ts) == 0
                    assert bot.had_trade_today("BTCUSDT", "2026-12-17")
                    assert not notify.called
            assert bot.RUNTIME_DRAIN.wait_for_shutdown_work(0)
        elif phase != "close":
            signal.update(direction="LONG", range_start_ny="09:30", range_end_ny="09:45",
                          range_minutes=15, range_high=99.0, range_low=95.0)
            assert bot.had_trade_today(signal["symbol"], signal["ny_date"]) == (phase == "replay")
            # Only these direct (non-scanner) cases inject a candle window.
            # Never move the manager's quote clock during the race.
            boundary = signal["signal_ts"]
            with patch("falcon_paper_epoch_sizing.time", wraps=time) as clock:
                clock.time_ns.return_value = (boundary + 900_000) * 1_000_000
                if race and phase == "open":
                    accepted, decision = race_cycle(bot, phase, ctx, signal, read)
                    quote.assert_called_once_with({"symbol": "BTC-USDT"})
                else:
                    accepted, decision = bot._falcon_process_paper_entry_serialized(signal, {})
            assert bot.RUNTIME_DRAIN.wait_for_shutdown_work(0)
            if phase == "open":
                assert busy_at_write and all(busy_at_write)
            if phase == "open" and (reply_loss or failure):
                assert len(attempts) == 1 and not accepted and decision["reconciliation_required"]
                assert not decision["exchange_executor_called"] and decision["paper_executor_called"]
                assert decision["position_persisted"] and not notify.called
                persisted, = json.loads(ctx.state_path("paper_positions").read_bytes())
                assert decision["trade_id"] == persisted["trade_id"]
                assert latch.read_bytes() == previous
                assert json.loads((ctx.epoch_dir / "paper_opening_receipt.json").read_bytes())["status"] == "ATTEMPTED"
                assert not read("health")["falcon_paper_epoch_admission_ready"]
                if reply_loss:
                    assert not rejected and records == json.loads(redis_path.read_bytes())
                    check_reply_loss(phase, ctx, root, client, auth)
                else:
                    assert rejected == [failing_key] and not records
                assert set(records) <= allowed and touched <= allowed
                print(f"{phase}: pair attempts=1 lost_reply={bool(reply_loss)} blocked=True")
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
            assert row["ny_date"] == position["ny_date"] == "2026-12-17"
            assert row["setup"] == "FALCON15" and row["side"] == "LONG"
            assert row["entry"] == position["entry"] == 100.0
            assert row["range_low"] == 98 and row["range_high"] == 99
            assert row["paper_executor_trade_id"] == stored["trade_id"]
            assert row["signal_id"] == payload["signal_id"]
            assert bot.falcon_signal_identity_receipt(row) == payload["signal_identity_receipt"]
            assert 94 < row["stop"] == position["simulated_disaster_stop"]["trigger_price"] < 98
            # Reproduce a reporting-day rollover independently of wall time.
            # A funnel reset during the report must not persist the empty view
            # used to prove that reports rely on the disk ledger.
            keys = (bot.SIGNALS_KEY, bot.FALCON_PAPER_EPOCH_EVENTS_KEY)
            original = {key: records[key] for key in keys}
            assert bot.save_funnel({"date": "2000-01-01"})
            assert json.loads(records[bot.FUNNEL_KEY])["date"] == "2000-01-01"
            check_report(bot, ctx, phase, stored)
            durable = json.loads(redis_path.read_bytes())
            assert json.loads(durable[bot.FUNNEL_KEY])["date"] != "2000-01-01"
            for key in keys:
                assert durable[key] == records[key] == original[key], f"report changed {key}"
            check_scanner_receipts(ctx, client, auth, phase, root, stored, row, events, durable)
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
