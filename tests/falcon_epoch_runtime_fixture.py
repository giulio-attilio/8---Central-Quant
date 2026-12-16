"""Real Flask routes, Falcon manager and serialized scanner entry on synthetic data.

Called only in guarded children by run_falcon_epoch_cold_start_offline.py --runtime.
No runtime threads, external Redis, notifications, venue or actual order endpoints.
"""
import json
import os
import platform
from unittest.mock import patch


def runtime_cycle(phase, ctx, signal, root, failure):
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
        import main
        bot = main.load_bot("FALCON", main.BOT_CONFIGS["FALCON"])
    assert not main.CENTRAL_RUNTIME_STARTED and not main.CENTRAL_RUNTIME_READY
    assert bot.FALCON_PAPER_EPOCH_CONTEXT.epoch_id == ctx.epoch_id
    main.LOADED_BOTS["FALCON"] = bot
    client = main.app.test_client()
    prefix = "/paper_integrated/"
    routes = ("health", "falcon_epoch/state", "falcon_epoch/events")
    for route in routes:
        assert client.get(prefix + route).status_code == 401
        assert client.get(prefix + route, auth=auth).status_code == 503
    main.CENTRAL_RUNTIME_READY = True

    def read(route):
        response = client.get(prefix + route, auth=auth)
        data = response.get_json()
        assert response.status_code == 200, (route, response.status_code, data.get("status"))
        if route != "health":
            assert "no-store" in response.headers.get("Cache-Control", "")
            assert data["ok"] and data["runtime_admission_evaluated"] is False
        assert data["falcon_paper_epoch_id"] == ctx.epoch_id
        return data

    redis_path = root / "synthetic-redis.json"
    records = json.loads(redis_path.read_bytes()) if redis_path.exists() else {}
    failing_key = ctx.redis_key("falcon:" + failure) if failure else None
    rejected = []
    busy_at_write = []
    allowed = {ctx.redis_key("falcon:" + key) for key in ("events", "signals", "trades", "funnel")}
    touched = set()

    def get(key):
        touched.add(key)
        return records.get(key)

    def put(key, value):
        touched.add(key)
        busy_at_write.append(not bot.RUNTIME_DRAIN.wait_for_shutdown_work(0))
        if key == failing_key:
            rejected.append(key)
            return False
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
        result = bot._falcon_manage_paper_epoch_cycle()
        assert result["ok"], result["status"]
        assert quote.call_count == int(phase == "close")
        health = read("health")
        if latched:
            assert result["status"] == "MANAGED_WITH_RECONCILIATION_REQUIRED"
            assert not health["falcon_paper_epoch_admission_ready"]
            assert not health["falcon_paper_epoch_runtime_integration_ready"]
            assert latch.read_bytes() == previous
            assert not rejected and not notify.called
            assert set(records) <= allowed and touched <= allowed
            return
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
        if phase != "close":
            signal.update(direction="LONG", range_start_ny="09:30", range_end_ny="09:45",
                          range_minutes=15, range_high=99.0, range_low=95.0)
            assert bot.had_trade_today(signal["symbol"], signal["ny_date"]) == (phase == "replay")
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
                return
            assert accepted == (phase == "open"), decision.get("status")
            assert decision["exchange_executor_called"] is False
            if accepted:
                assert decision["status"] == "PAPER_OPENED" and decision["paper_notional_usdt"] == 10
            else:
                assert decision["reasons"] == ["FALCON_DAILY_TRADE_ALREADY_RECORDED"]
            assert notify.call_count == int(phase == "open")
        state = read("falcon_epoch/state")
        events = read("falcon_epoch/events")
        assert state["count"] == 1 and len(state["open_positions"]) == int(phase == "open")
        position, = state["positions"]
        assert position["simulated_fill"]["filled_quantity"] == 0.1
        assert position["simulated_fill"]["exchange_order_sent"] is False
        assert position["simulated_disaster_stop"]["trigger_price"] == 95
        assert position["status"] == ("OPEN" if phase == "open" else "CLOSED")
        assert len(json.loads(records[bot.SIGNALS_KEY])) == 1
        assert events["count"] >= 1 and all(
            row["paper_epoch_id"] == ctx.epoch_id for row in events["events"]
        )
        assert set(records) <= allowed and touched <= allowed
        assert not (root / "shared_registry.json").exists()
