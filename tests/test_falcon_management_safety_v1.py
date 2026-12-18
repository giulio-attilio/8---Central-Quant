from __future__ import annotations

import ast
import json
import math
import threading
import time as real_time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from runtime_drain_v1 import RuntimeDrainState


ROOT = Path(__file__).resolve().parents[1]
FALCON_SOURCE = ROOT / "bots" / "falcon.py"
BROKER_SOURCE = ROOT / "broker.py"


def _load_functions(names: tuple[str, ...], globals_dict: dict) -> dict:
    """Load selected final Falcon functions without importing its runtime module."""
    if "_falcon_process_paper_entry_serialized" in names:
        names = tuple(
            dict.fromkeys(
                (*names, "_falcon_process_paper_epoch_entry", "_falcon_runtime_drain_denial")
            )
        )
    if "management_loop" in names:
        names = tuple(
            dict.fromkeys(
                (*names,
                 "_falcon_manage_paper_epoch_cycle",
                 "falcon_position_has_live_order_evidence",
                 "falcon_position_is_quarantined_paper")
            )
        )
    if "scanner_loop" in names:
        names = tuple(
            dict.fromkeys(
                (*names,
                 "falcon_position_has_live_order_evidence",
                 "falcon_position_is_quarantined_paper",
                 "falcon_open_position_count_for_runtime")
            )
        )
    if "falcon_live_positions_count" in names:
        names = tuple(
            dict.fromkeys(
                (*names,
                 "falcon_position_has_live_order_evidence",
                 "falcon_position_is_quarantined_paper")
            )
        )
    tree = ast.parse(FALCON_SOURCE.read_text(encoding="utf-8"))
    selected = []
    for name in names:
        definitions = [
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == name
        ]
        assert definitions, name
        selected.append(definitions[-1])
    module = ast.Module(body=sorted(selected, key=lambda node: node.lineno), type_ignores=[])
    namespace = dict(globals_dict)
    namespace.setdefault("_falcon_epoch_entry_evidence", lambda *_a, **_kw: ())
    if "_falcon_process_paper_entry_serialized" in names:
        namespace.setdefault("RUNTIME_DRAIN", RuntimeDrainState())
    if "_falcon_manage_paper_epoch_cycle" in names:
        namespace.setdefault("time", real_time)
        namespace.setdefault("ENABLE_FALCON", True)
    if "management_loop" in names:
        namespace.setdefault("position_mutation_lock", threading.RLock())
    exec(compile(module, str(FALCON_SOURCE), "exec"), namespace)
    return namespace


def _load_broker_function(name: str, globals_dict: dict):
    tree = ast.parse(BROKER_SOURCE.read_text(encoding="utf-8"))
    names = ("_normalize_managed_order_payload", name) if name == "managed_order_snapshot" else (name,)
    definitions = [
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name in names
    ]
    assert {node.name for node in definitions} == set(names), name
    namespace = {"math": math, **globals_dict}
    exec(compile(ast.Module(body=sorted(definitions, key=lambda node: node.lineno), type_ignores=[]), str(BROKER_SOURCE), "exec"), namespace)
    return namespace[name]


def _safe_float(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def test_paper_entry_refreshes_position_snapshot_and_rechecks_open_symbol_under_lock():
    lock = threading.RLock()
    current = {
        "PID-CURRENT": {
            "symbol": "XRPUSDT",
            "setup": "ORB",
            "side": "LONG",
            "status": "OPEN",
        }
    }
    stale = {"PID-STALE": {"symbol": "BTCUSDT", "status": "OPEN"}}
    execution_calls = []

    def get_positions():
        assert lock._is_owned()
        return dict(current)

    namespace = _load_functions(
        ("_falcon_process_paper_entry_serialized",),
        {
            "position_mutation_lock": lock,
            "get_positions": get_positions,
            "falcon_open_position_count_for_runtime": lambda positions: len(positions),
            "MAX_OPEN_POSITIONS": 10,
            "has_open_position_for_symbol": lambda positions, symbol, setup, side: any(
                row.get("symbol") == symbol
                and row.get("setup") == setup
                and row.get("side") == side
                and row.get("status") == "OPEN"
                for row in positions.values()
            ),
            "had_trade_today": lambda *_args: False,
            "_falcon_process_entry_signal": lambda *_args: execution_calls.append(True),
            "HEALTH": {},
        },
    )

    allowed, decision = namespace["_falcon_process_paper_entry_serialized"](
        {"symbol": "XRPUSDT", "setup": "ORB", "side": "LONG", "ny_date": "2026-12-08"},
        stale,
    )

    assert allowed is False
    assert decision["status"] == "FALCON_PAPER_ADMISSION_STATE_CHANGED"
    assert decision["reasons"] == ["FALCON_POSITION_ALREADY_OPEN"]
    assert stale == current
    assert execution_calls == []


def test_paper_entry_calls_executor_with_refreshed_snapshot_while_lock_is_held():
    lock = threading.RLock()
    current = {"PID-NEWER": {"symbol": "BTCUSDT", "status": "OPEN"}}
    stale = {"PID-STALE": {"symbol": "ETHUSDT", "status": "OPEN"}}
    seen = {}

    namespace = _load_functions(
        ("_falcon_process_paper_entry_serialized",),
        {
            "position_mutation_lock": lock,
            "get_positions": lambda: dict(current),
            "falcon_open_position_count_for_runtime": lambda positions: len(positions),
            "MAX_OPEN_POSITIONS": 10,
            "has_open_position_for_symbol": lambda *_args: False,
            "had_trade_today": lambda *_args: False,
            "_falcon_process_entry_signal": lambda _sig, positions: (
                seen.update({"positions": dict(positions), "lock_held": lock._is_owned()})
                or (True, {"decision": "PAPER"})
            ),
            "HEALTH": {},
        },
    )

    allowed, _decision = namespace["_falcon_process_paper_entry_serialized"](
        {"symbol": "SOLUSDT", "setup": "ORB", "side": "SHORT", "ny_date": "2026-12-08"},
        stale,
    )

    assert allowed is True
    assert seen == {"positions": current, "lock_held": True}
    assert stale == current


def test_falcon_epoch_scanner_shutdown_after_waiting_for_lock_skips_entry():
    state = RuntimeDrainState()

    class Lock:
        def __enter__(self):
            state.begin_draining()  # scanner had started while the manager held the lock

        def __exit__(self, *_args):
            pass

    namespace = _load_functions(("_falcon_process_paper_entry_serialized",), {
        "RUNTIME_DRAIN": state, "HEALTH": {}, "position_mutation_lock": Lock(),
        "FALCON_PAPER_EPOCH_CONFIGURED": True,
    })
    namespace["_falcon_process_paper_epoch_entry"] = lambda *_a: pytest.fail("late write")
    allowed, reason = namespace["_falcon_process_paper_entry_serialized"]({}, {})
    assert not allowed and reason["status"] == "ENTRY_BLOCKED_RUNTIME_DRAIN"
    assert state.wait_for_shutdown_work(0)


def test_falcon_epoch_scanner_shutdown_waits_for_projection_even_on_exception():
    state = RuntimeDrainState()
    namespace = _load_functions(("_falcon_process_paper_entry_serialized",), {
        "RUNTIME_DRAIN": state, "HEALTH": {}, "position_mutation_lock": threading.RLock(),
        "FALCON_PAPER_EPOCH_CONFIGURED": True,
    })

    def projection(*_args):
        state.begin_draining()
        assert not state.wait_for_shutdown_work(0)
        assert not state.active_live_entries()
        raise OSError("simulated failure")

    namespace["_falcon_process_paper_epoch_entry"] = projection
    with pytest.raises(OSError, match="simulated failure"):
        namespace["_falcon_process_paper_entry_serialized"]({}, {})
    assert state.wait_for_shutdown_work(0)


def test_falcon_epoch_scanner_denies_before_executor_until_integrated_health_is_ready():
    lock = threading.RLock()
    calls = []
    context = SimpleNamespace(
        epoch_id="epoch-test", signal_candle_cutoff_ms=100
    )
    namespace = _load_functions(
        ("_falcon_process_paper_entry_serialized",),
        {
            "position_mutation_lock": lock,
            "FALCON_PAPER_EPOCH_CONFIGURED": True,
            "FALCON_PAPER_EPOCH_CONTEXT": context,
            "FALCON_MODE": "PAPER",
            "paper_integrated_health": lambda: {
                "admission_ready": False,
                "admission_status": "FALCON_PAPER_EPOCH_RUNTIME_INTEGRATION_INCOMPLETE",
                "falcon_paper_epoch_admission_ready": False,
                "falcon_paper_epoch_admission_status": "FALCON_PAPER_EPOCH_STATE_UNAVAILABLE",
                "falcon_paper_epoch_runtime_integration_ready": False,
                "falcon_paper_epoch_id": "epoch-test",
                "data_mount_verified": True,
                "falcon_paper_epoch_persistence_state_ready": False,
                "falcon_paper_epoch_persistence_state_status": "FALCON_PAPER_EPOCH_STATE_FILES_MISSING",
            },
            "get_paper_integrated_open_positions": lambda: calls.append("positions"),
            "build_falcon_paper_epoch_plan": lambda *_a, **_k: calls.append("plan"),
            "execute_paper_from_engine": lambda *_a, **_k: calls.append("executor"),
            "HEALTH": {},
        },
    )

    allowed, decision = namespace["_falcon_process_paper_entry_serialized"](
        {"symbol": "BTCUSDT", "setup": "FALCON15", "side": "LONG"}, {}
    )

    assert allowed is False
    assert decision["status"] == "FALCON_PAPER_EPOCH_STATE_UNAVAILABLE"
    assert calls == []
    assert namespace["HEALTH"]["falcon_paper_epoch_runtime_integration_ready"] is False


def test_falcon_epoch_key_map_keeps_telegram_summary_deduplication_global():
    from falcon_paper_epoch_registry import EPOCH_REDIS_KEYS

    context = SimpleNamespace(
        epoch_id="epoch-test",
        redis_key=lambda key: f"falcon:paper_epochs:epoch-test:{EPOCH_REDIS_KEYS[key]}"
    )
    namespace = _load_functions(
        ("_falcon_paper_epoch_redis_key_map",),
        {
            "EPOCH_REDIS_KEYS": EPOCH_REDIS_KEYS,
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
            "FALCON_CENTRAL_ONLY_TOMBSTONES_KEY": "falcon:central_only_reconcile:tombstones:v1",
        },
    )

    mapped = namespace["_falcon_paper_epoch_redis_key_map"](context)

    assert "falcon:daily_summary_sent" not in mapped
    assert "falcon:monthly_summary_sent" not in mapped
    assert mapped["falcon:positions"].startswith("falcon:paper_epochs:epoch-test:")
    assert mapped["falcon:management_alert_guard:v1"].startswith(
        "falcon:paper_epochs:epoch-test:"
    )


@pytest.mark.parametrize(
    "key",
    (
        "falcon:daily_summary_sent:2026-12-08",
        "falcon:monthly_summary_sent:11/2026",
    ),
)
def test_epoch_redis_wrappers_allow_only_canonical_global_summary_dedup_markers(key):
    stored = {key: "true"}
    writes = []
    health = {}
    namespace = _load_functions(
        (
            "_is_falcon_paper_legacy_state_key",
            "_is_falcon_paper_global_summary_dedup_key",
            "redis_get_json",
            "redis_set_json",
        ),
        {
            "FALCON_PAPER_EPOCH_CONFIGURED": True,
            "FALCON_PAPER_EPOCH_CONTEXT": object(),
            "FALCON_PAPER_EPOCH_EVENTS_KEY": "falcon:paper_epochs:test:events",
            "FALCON_PAPER_GLOBAL_EVENTS_KEY": "falcon:events",
            "DAILY_SUMMARY_KEY": "falcon:daily_summary_sent",
            "MONTHLY_SUMMARY_KEY": "falcon:monthly_summary_sent",
            "POSITIONS_KEY": "falcon:positions",
            "SIGNALS_KEY": "falcon:signals",
            "TRADES_KEY": "falcon:trades",
            "EVENTS_KEY": "falcon:events",
            "FUNNEL_KEY": "falcon:funnel",
            "LAST_CANDLES_KEY": "falcon:last_scanned_candles_by_symbol",
            "COOLDOWN_KEY": "falcon:cooldowns",
            "FALCON_MANAGEMENT_ALERT_GUARD_KEY": "falcon:management_alert_guard:v1",
            "FALCON_CENTRAL_ONLY_TOMBSTONES_KEY": "falcon:central_only_reconcile:tombstones:v1",
            "_FALCON_PAPER_EPOCH_LEGACY_STATE_KEYS": frozenset(
                {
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
            ),
            "HEALTH": health,
            "redis_lock": threading.RLock(),
            "redis": object(),
            "json": json,
            "datetime": datetime,
            "bandwidth_redis_get": lambda _redis, redis_key, *, caller: stored.get(redis_key),
            "bandwidth_redis_set": lambda _redis, redis_key, value, *, caller: writes.append((redis_key, value)),
        },
    )

    assert namespace["redis_get_json"](key, False) is True
    assert namespace["redis_set_json"](key, True) is True
    assert writes == [(key, "true")]
    assert health.get("falcon_paper_epoch_routing_status") is None


def test_epoch_generic_redis_cannot_cross_namespaces():
    from falcon_paper_epoch_registry import EPOCH_REDIS_KEYS

    calls = []
    prefix = "falcon:paper_epochs:active-epoch:"
    bound = SimpleNamespace(epoch_id="active-epoch")
    scope = _load_functions(
        ("_is_falcon_paper_legacy_state_key", "_is_falcon_paper_global_summary_dedup_key",
         "redis_get_json", "redis_set_json", "redis_list_append", "_append_falcon_event_bounded"),
        dict(HEALTH={}, redis=object(), redis_lock=threading.Lock(), json=json,
             _FALCON_PAPER_EPOCH_LEGACY_STATE_KEYS=frozenset(EPOCH_REDIS_KEYS),
             SIGNALS_KEY=prefix + "signals", TRADES_KEY=prefix + "trades",
             EVENTS_KEY="falcon:events", FALCON_PAPER_GLOBAL_EVENTS_KEY="falcon:events",
             FALCON_PAPER_EPOCH_EVENTS_KEY=prefix + "events",
             DAILY_SUMMARY_KEY="falcon:daily_summary_sent", MONTHLY_SUMMARY_KEY="falcon:monthly_summary_sent",
             falcon_paper_epoch_isolation_required=lambda: False,
             bandwidth_redis_get=lambda _, key, **kw: calls.append("get") or "[]",
             bandwidth_redis_set=lambda _, key, value, **kw: calls.append("set") or True),
    )
    leaks = []
    for configured, context in ((True, bound), (True, None), (False, None)):
        scope.update(FALCON_PAPER_EPOCH_CONFIGURED=configured, FALCON_PAPER_EPOCH_CONTEXT=context)
        for key in ("falcon:paper_epochs:old-epoch:signals", "falcon:paper_epochs:old-epoch:events",
                    "falcon:paper_epochs:old-epoch:positions", prefix + "unknown", prefix + "trades:extra"):
            calls.clear()
            data = scope["redis_get_json"](key, None)
            saved = scope["redis_set_json"](key, [])
            added = scope["redis_list_append"](key, {})
            with pytest.raises(RuntimeError, match="REDIS_NAMESPACE_INVALID"):
                scope["redis_get_json"](key, None, strict=True)
            assert scope["_append_falcon_event_bounded"]({}, key=key) is False
            if calls or data is not None or saved is not False or added is not False:
                leaks.append((configured, context is not None, key, tuple(calls)))
    assert not leaks, len(leaks)

    scope.update(FALCON_PAPER_EPOCH_CONFIGURED=True, FALCON_PAPER_EPOCH_CONTEXT=bound)
    scope["FUNNEL_KEY"] = prefix + "funnel"
    assert scope["redis_get_json"](scope["FUNNEL_KEY"], None, strict=True) == []
    assert scope["redis_set_json"](scope["FUNNEL_KEY"], {}) is True
    assert calls == ["get", "set"]
    calls.clear()
    scope["POSITIONS_KEY"] = prefix + "positions"
    assert scope["redis_get_json"](scope["POSITIONS_KEY"], None) is None
    assert scope["redis_set_json"](scope["POSITIONS_KEY"], {}) is False
    scope["SIGNALS_KEY"] = scope["FUNNEL_KEY"]
    assert scope["redis_get_json"](scope["FUNNEL_KEY"], None) is None
    assert scope["redis_set_json"](scope["FUNNEL_KEY"], {}) is False
    scope["SIGNALS_KEY"] = prefix + "signals"
    scope["FUNNEL_KEY"] = "falcon:paper_epochs:old-epoch:funnel"
    for key in (scope["FUNNEL_KEY"], prefix + "funnel"):
        assert scope["redis_set_json"](key, {}) is False
        assert scope["redis_get_json"](key, None) is None
    assert calls == []


def test_epoch_redis_wrappers_still_block_malformed_and_legacy_state_keys():
    health = {}
    namespace = _load_functions(
        (
            "_is_falcon_paper_legacy_state_key",
            "_is_falcon_paper_global_summary_dedup_key",
            "redis_get_json",
            "redis_set_json",
        ),
        {
            "FALCON_PAPER_EPOCH_CONFIGURED": True,
            "FALCON_PAPER_EPOCH_CONTEXT": object(),
            "FALCON_PAPER_EPOCH_EVENTS_KEY": "falcon:paper_epochs:test:events",
            "FALCON_PAPER_GLOBAL_EVENTS_KEY": "falcon:events",
            "DAILY_SUMMARY_KEY": "falcon:daily_summary_sent",
            "MONTHLY_SUMMARY_KEY": "falcon:monthly_summary_sent",
            "POSITIONS_KEY": "falcon:positions",
            "SIGNALS_KEY": "falcon:signals",
            "TRADES_KEY": "falcon:trades",
            "EVENTS_KEY": "falcon:events",
            "FUNNEL_KEY": "falcon:funnel",
            "LAST_CANDLES_KEY": "falcon:last_scanned_candles_by_symbol",
            "COOLDOWN_KEY": "falcon:cooldowns",
            "FALCON_MANAGEMENT_ALERT_GUARD_KEY": "falcon:management_alert_guard:v1",
            "FALCON_CENTRAL_ONLY_TOMBSTONES_KEY": "falcon:central_only_reconcile:tombstones:v1",
            "_FALCON_PAPER_EPOCH_LEGACY_STATE_KEYS": frozenset(
                {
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
            ),
            "HEALTH": health,
            "datetime": datetime,
        },
    )

    for key in (
        "falcon:daily_summary_sent:2026-02-30",
        "falcon:monthly_summary_sent:13/2026",
        "falcon:positions",
    ):
        assert namespace["redis_get_json"](key, "default") == "default"
        assert namespace["redis_set_json"](key, True) is False
    assert health["falcon_paper_epoch_routing_status"] == (
        "FALCON_PAPER_EPOCH_LEGACY_STATE_WRITE_BLOCKED"
    )


@pytest.mark.parametrize(
    ("function_name", "key_name", "expected_key", "now", "settings"),
    [
        (
            "maybe_send_daily_summary",
            "DAILY_SUMMARY_KEY",
            "falcon:daily_summary_sent:2026-12-08",
            datetime(2026, 12, 8, 17, 0),
            {"DAILY_SUMMARY_HOUR": 17, "DAILY_SUMMARY_MINUTE": 0},
        ),
        (
            "maybe_send_monthly_summary",
            "MONTHLY_SUMMARY_KEY",
            "falcon:monthly_summary_sent:11/2026",
            datetime(2026, 12, 1, 12, 0),
            {
                "MONTHLY_SUMMARY_DAY": 1,
                "MONTHLY_SUMMARY_HOUR": 12,
                "MONTHLY_SUMMARY_MINUTE": 0,
            },
        ),
    ],
)
def test_valid_epoch_summary_functions_use_shared_deduplication_markers(
    function_name, key_name, expected_key, now, settings
):
    reads = []
    sent = []
    namespace = _load_functions(
        (function_name,),
        {
            "FALCON_PAPER_EPOCH_CONFIGURED": True,
            "FALCON_PAPER_EPOCH_CONTEXT": object(),
            "DAILY_SUMMARY_KEY": "falcon:daily_summary_sent",
            "MONTHLY_SUMMARY_KEY": "falcon:monthly_summary_sent",
            "CENTRAL_AUTO_DAILY_SUMMARIES_ENABLED": True,
            "HEALTH": {},
            "agora_sp": lambda: now,
            "date_key": lambda: "2026-12-08",
            "timedelta": timedelta,
            "redis_get_json": lambda key, default: reads.append(key) or True,
            "safe_send_telegram": lambda *args, **kwargs: sent.append((args, kwargs)),
            **settings,
        },
    )

    namespace[function_name]()

    assert key_name in {"DAILY_SUMMARY_KEY", "MONTHLY_SUMMARY_KEY"}
    assert reads == [expected_key]
    assert sent == []


@pytest.mark.parametrize(
    "function_name",
    ("maybe_send_daily_summary", "maybe_send_monthly_summary"),
)
def test_invalid_epoch_configuration_suppresses_summary_telegram_side_effects(function_name):
    sent = []
    health = {}
    namespace = _load_functions(
        (function_name,),
        {
            "FALCON_PAPER_EPOCH_CONFIGURED": True,
            "FALCON_PAPER_EPOCH_CONTEXT": None,
            "HEALTH": health,
            "CENTRAL_AUTO_DAILY_SUMMARIES_ENABLED": True,
            "safe_send_telegram": lambda *args, **kwargs: sent.append((args, kwargs)),
        },
    )

    namespace[function_name]()

    assert sent == []
    assert health["falcon_paper_epoch_routing_status"] == (
        "FALCON_PAPER_EPOCH_CONFIGURATION_INVALID"
    )


def test_falcon_epoch_scanner_sends_validated_paper_plan_only_to_integrated_executor(monkeypatch):
    import falcon_paper_epoch_sizing as sizing
    monkeypatch.setattr(sizing, "time", SimpleNamespace(time_ns=lambda: 1_796_776_200_000_000_000))
    lock = threading.RLock()
    context = SimpleNamespace(
        epoch_id="epoch-test", signal_candle_cutoff_ms=100
    )
    signal = {
        "signal_id": "FALCON-SIGNAL-V2.7A.1:" + "A" * 64,
        "symbol": "BTCUSDT",
        "setup": "FALCON15",
        "side": "LONG",
        "ny_date": "2026-12-08",
        "signal_ts": 1_796_775_300_000,
        "timeframe": "15m",
        "execution_mode": "PAPER",
    }
    plan = {
        "status": "READY_FOR_EXECUTION",
        "idempotency_key": "FALCON-PAPER-EPOCH:epoch-test:" + signal["signal_id"],
        "requested_qty": 0.0002,
        "capital_allocated": 10.0,
        "payload": {"execution_mode": "PAPER", "paper_epoch_id": "epoch-test"},
    }
    from paper_executor_integrated import _build_trade_id
    position = {
        "trade_id": _build_trade_id(plan),
        "idempotency_key": plan["idempotency_key"],
        "bot": "FALCON",
        "mode": "PAPER",
        "paper_epoch_id": "epoch-test",
        "status": "OPEN",
        "requested_qty": plan["requested_qty"],
        "capital_allocated": plan["capital_allocated"],
        "exchange_executor_called": False,
        "real_exchange_order_id": None,
    }
    calls = {"executor": [], "signals": [], "events": [], "telegram": []}
    namespace = _load_functions(
        ("_falcon_process_paper_entry_serialized",),
        {
            "position_mutation_lock": lock,
            "FALCON_PAPER_EPOCH_CONFIGURED": True,
            "FALCON_PAPER_EPOCH_CONTEXT": context,
            "FALCON_MODE": "PAPER",
            "MAX_OPEN_POSITIONS": 10,
            "HEALTH": {},
            "TIMEFRAME": "15m",
            "epoch_entry_candle_is_current": sizing.epoch_entry_candle_is_current,
            "paper_integrated_health": lambda: {
                "admission_ready": False,
                "admission_status": "PAPER_STATE_FILES_MISSING",
                "falcon_paper_epoch_admission_ready": True,
                "falcon_paper_epoch_admission_status": "FALCON_PAPER_EPOCH_STATE_ADMISSION_READY",
                "falcon_paper_epoch_runtime_integration_ready": True,
                "falcon_paper_epoch_id": "epoch-test",
                "data_mount_verified": True,
                "falcon_paper_epoch_persistence_state_ready": True,
                "falcon_paper_epoch_persistence_state_status": "FALCON_PAPER_EPOCH_STATE_READY",
            },
            "get_paper_integrated_open_positions": lambda: {
                "ok": True, "positions": [], "count": 0
            },
            "falcon_open_position_count_for_runtime": lambda rows: len(rows),
            "has_open_position_for_symbol": lambda *_a, **_k: False,
            "had_trade_today": lambda *_a, **_k: False,
            "build_falcon_paper_epoch_plan": lambda received, **kwargs: (
                calls.update({
                    "signal": received,
                    "cutoff": kwargs["signal_candle_cutoff_ms"],
                    "epoch_id": kwargs["paper_epoch_id"],
                })
                or plan
            ),
            "execute_paper_from_engine": lambda payload, *, _epoch_projection: (
                calls["executor"].append(payload)
                or calls["signals"].append(_epoch_projection[0])
                or calls["events"].append(_epoch_projection[1])
                or {"ok": True, "payload": {
                    "ok": True, "status": "PAPER_OPENED", "position": position,
                    "trade_id": position["trade_id"], "idempotency_key": plan["idempotency_key"],
                    "exchange_executor_called": False, "paper_executor_called": True,
                    "paper_execution_enabled": True, "real_execution_enabled": False,
                    "errors": [], "warnings": [],
                }}
            ),
            "SIGNALS_KEY": "falcon:paper_epochs:epoch-test:signals",
            "_falcon_epoch_entry_evidence": lambda _ctx, *, opening_trade_id, opening_position: (opening_trade_id,),
            "record_event": lambda *args, **kw: dict(args[2], event_type=args[0]) if kw["_prepare_only"] else None,
            "funnel_inc": lambda key: calls.setdefault("funnel", []).append(key),
            "safe_send_telegram": lambda *args, **kwargs: calls["telegram"].append((args, kwargs)),
            "signal_message": lambda _sig: "paper signal",
        },
    )
    positions = {"stale": {"status": "OPEN"}}

    for invalid in ({"signal_ts": signal["signal_ts"] - 900_000},
                    {"signal_ts": signal["signal_ts"] + 900_000},
                    {"timeframe": "1h"}):
        allowed, denial = namespace["_falcon_process_paper_entry_serialized"](
            {**signal, **invalid}, {}
        )
        assert not allowed and denial["status"] == "FALCON_PAPER_ENTRY_CANDLE_NOT_CURRENT"
        assert not calls["executor"] and not calls["signals"] and not calls["telegram"]

    executor = namespace["execute_paper_from_engine"]
    for invalid in (None, {}, {"ok": True, "payload": {"status": "PAPER_OPENED", "position": position}},
                    {"ok": False, "payload": {"ok": False, "status": "PAPER_OPENED"}}):
        namespace["execute_paper_from_engine"] = lambda *args, **kwargs: invalid
        accepted, error = namespace["_falcon_process_paper_entry_serialized"](dict(signal), {})
        assert not accepted and error["status"] == "FALCON_PAPER_EPOCH_EXECUTOR_RESULT_INVALID"
        assert error["reconciliation_required"] and error["position_persisted"] is None
        assert error["paper_executor_called"] and not calls["telegram"]
    namespace["execute_paper_from_engine"] = executor

    allowed, decision = namespace["_falcon_process_paper_entry_serialized"](
        signal, positions
    )

    assert allowed is True
    assert decision["status"] == "PAPER_OPENED"
    assert decision["exchange_executor_called"] is False
    assert calls["signal"] is signal
    assert calls["cutoff"] == 100
    assert calls["epoch_id"] == "epoch-test"
    assert calls["executor"] == [{"plan": plan}]
    assert calls["signals"][0]["paper_epoch_id"] == "epoch-test"
    assert calls["events"][0]["event_type"] == "SIGNAL"
    assert calls["events"][0]["paper_executor_trade_id"] == position["trade_id"]
    assert positions == {position["trade_id"]: position}
    assert len(calls["telegram"]) == 1

    latch_calls = []
    namespace["falcon_persist_paper_persistence_latch"] = (
        lambda reason, **kwargs: (
            latch_calls.append((reason, kwargs))
            or {"ok": True, "status": "LATCH_PERSISTED"}
        )
    )
    namespace["_falcon_epoch_entry_evidence"] = lambda _ctx, *, opening_trade_id, opening_position: ("wrong-trade",)
    retry_signal = dict(signal)
    retry_signal.pop("execution_decision", None)
    failed, failed_decision = namespace[
        "_falcon_process_paper_entry_serialized"
    ](retry_signal, {})

    assert failed is False
    assert failed_decision["status"] == "FALCON_PAPER_EPOCH_REDIS_PROJECTION_UNAVAILABLE"
    assert failed_decision["reconciliation_required"] is True
    assert failed_decision["position_persisted"] and not latch_calls
    assert namespace["HEALTH"]["falcon_paper_epoch_runtime_integration_ready"] is False
    assert len(calls["telegram"]) == 1
    assert len(calls["funnel"]) == 1


def _position(**updates):
    value = {
        "symbol": "XRPUSDT",
        "side": "LONG",
        "execution_mode": "LIVE",
        "registry_mode": "REAL",
        "qty": 2.0,
        "initial_qty": 2.0,
        "remaining_qty": 2.0,
        "entry": 2.0,
        "stop": 1.8,
        "tp50": 2.2,
        "broker_stop_order_id": "STOP-1",
        "broker_stop_client_order_id": "FDS1-0123456789ABCDEF01234567",
        "disaster_stop_client_order_id": "FDS1-0123456789ABCDEF01234567",
        "disaster_stop_client_order_id_reserved": True,
        "disaster_stop_client_order_id_unique": True,
        "disaster_stop_operationally_armed": True,
        "broker_stop_amount": 2.0,
        "broker_stop_price": 1.8,
        "broker_stop_symbol": "XRPUSDT",
        "broker_stop_side": "SELL",
        "broker_stop_type": "STOP_MARKET",
        "broker_stop_position_side": "LONG",
        "broker_stop_reduce_only": False,
        "broker_stop_hedge_mode_detected": True,
        "broker_stop_trigger_type": "MARK_PRICE",
        "live_order_id": "ORDER-1",
        "live_client_order_id": "CLIENT-1",
        "lifecycle_id": "LIFECYCLE-1",
        "trade_registry_id": "TRADE-1",
    }
    value.update(updates)
    return value


class _ReadOnlyBroker:
    """Broker probe that permits snapshots and rejects every mutating operation."""

    MUTATING_METHODS = {
        "create_order",
        "cancel_order",
        "close_position",
        "managed_close_position_market",
        "replace_position_stop_order",
        "cancel_managed_stop_order",
        "create_position_stop_order",
    }

    def __init__(self, position_snapshot: dict, order_snapshot: dict, entry_snapshot: dict | None = None):
        self.position_snapshot = position_snapshot
        self.order_snapshot = order_snapshot
        self.entry_snapshot = entry_snapshot or {
            "ok": True,
            "status": "CLOSED",
            "order_id": "ORDER-1",
            "client_order_id": "CLIENT-1",
            "side": "BUY",
            "amount": 2.0,
            "filled": 2.0,
            "remaining": 0.0,
            "read_only": True,
            "sent": False,
        }
        self.read_calls: list[tuple] = []
        self.mutation_calls: list[tuple] = []

    def managed_position_snapshot(self, symbol, side, **kwargs):
        self.read_calls.append(("position", symbol, side, kwargs))
        return dict(self.position_snapshot)

    def managed_order_snapshot(self, symbol, order_id):
        self.read_calls.append(("order", symbol, order_id))
        return dict(self.entry_snapshot if str(order_id) == "ORDER-1" else self.order_snapshot)

    def __getattr__(self, name):
        if name in self.MUTATING_METHODS:
            def forbidden(*args, **kwargs):
                self.mutation_calls.append((name, args, kwargs))
                raise AssertionError(f"mutating Broker call attempted: {name}")

            return forbidden
        raise AttributeError(name)


def _position_snapshot(*, amount=2.0, closed=False, matched_count=1, ownership_safe=True):
    return {
        "ok": True,
        "status": "POSITION_SNAPSHOT",
        "amount": amount,
        "position_closed": closed,
        "matched_count": matched_count,
        "ownership_safe": ownership_safe,
        "read_only": True,
        "sent": False,
    }


def _order_snapshot(status="OPEN", *, ok=True, amount=2.0, filled=0.0):
    return {
        "ok": ok,
        "status": status,
        "id": "STOP-1",
        "order_id": "STOP-1",
        "client_order_id": "FDS1-0123456789ABCDEF01234567",
        "amount": amount,
        "filled": filled,
        "stop_price": 1.8,
        "symbol": "XRPUSDT",
        "side": "SELL",
        "type": "STOP_MARKET",
        "working_type": "MARK_PRICE",
        "position_side": "LONG",
        "reduce_only": False,
        "read_only": True,
        "sent": False,
    }


def _verifier(broker: _ReadOnlyBroker, health: dict | None = None):
    health = {} if health is None else health
    namespace = _load_functions(
        (
            "_falcon_management_norm_symbol",
            "_falcon_management_norm_side",
            "falcon_position_identity",
            "_falcon_stop_status_flags",
            "_falcon_management_bool",
            "_falcon_stop_creation_evidence",
            "_falcon_protective_stop_evidence",
            "_falcon_stop_not_found_evidence",
            "_falcon_update_stop_health",
            "falcon_verify_live_disaster_stop",
        ),
        {
            "safe_float": _safe_float,
            "time": real_time,
            "data_hora_sp_str": lambda: "15/07/2026 10:00:00",
            "central_broker": broker,
            "HEALTH": health,
            "falcon_real_remaining_qty": lambda pos: _safe_float(pos.get("remaining_qty")),
            "falcon_update_registry_management": lambda *_args, **_kwargs: {
                "ok": True,
                "read_only_test": True,
            },
            "FALCON_STOP_VERIFY_INTERVAL_SECONDS": 15,
            "FALCON_STOP_VERIFY_PERSIST_SECONDS": 60,
            "FALCON_MANAGEMENT_AMOUNT_TOLERANCE": 1e-9,
        },
    )
    return namespace["falcon_verify_live_disaster_stop"]


def test_stop_active_is_factually_verified_without_mutating_broker():
    broker = _ReadOnlyBroker(_position_snapshot(), _order_snapshot("OPEN"))
    position = _position()
    health = {}

    result = _verifier(broker, health=health)(position, now_epoch=1000.0, force=True, persist_registry=False)

    assert result["ok"] is True
    assert result["status"] == "DISASTER_STOP_ACTIVE_VERIFIED"
    assert result["management_allowed"] is True
    assert result["stop_order_active"] is True
    assert result["stop_order_filled"] is False
    assert result["protection_matches_position"] is True
    assert result["trigger_type"] == "MARK_PRICE"
    assert result["stop_order_type"] == "STOP_MARKET"
    assert result["entry_ownership_verified"] is True
    assert position["disaster_stop_active_verified"] is True
    assert health["falcon_disaster_stop_semantic_stop_valid"] is True
    assert health["falcon_disaster_stop_semantic_predicates"]["type_valid"] is True
    assert [call[0] for call in broker.read_calls] == ["position", "order", "order"]
    assert broker.mutation_calls == []


def test_stop_without_exchange_client_id_uses_verified_creation_order_id_only():
    stop = _order_snapshot("OPEN")
    stop["client_order_id"] = None
    position = _position(disaster_stop_order_id_readback_verified=True)
    broker = _ReadOnlyBroker(_position_snapshot(), stop)

    result = _verifier(broker)(
        position, now_epoch=1000.0, force=True, persist_registry=False
    )

    assert result["ok"] is True
    assert result["status"] == "DISASTER_STOP_ACTIVE_VERIFIED"
    assert result["stop_client_order_id_match"] is False
    assert result["stop_identity_verified_via_order_id"] is True
    assert position["disaster_stop_active_verified"] is True
    assert result["management_allowed"] is True
    assert broker.mutation_calls == []


def test_stop_without_client_id_or_creation_readback_remains_fail_closed():
    stop = _order_snapshot("OPEN")
    stop["client_order_id"] = None
    position = _position(disaster_stop_order_id_readback_verified=False)
    broker = _ReadOnlyBroker(_position_snapshot(), stop)

    result = _verifier(broker)(
        position, now_epoch=1000.0, force=True, persist_registry=False
    )

    assert result["ok"] is False
    assert result["status"] == "DISASTER_STOP_CLIENT_ORDER_ID_MISMATCH"
    assert result["management_allowed"] is False
    assert broker.mutation_calls == []


def test_stop_creation_readback_attestation_is_projected_into_registry_metadata():
    captured = {}

    class RegistryProbe:
        def register_open_trade(self, **kwargs):
            captured.update(kwargs)
            return {"ok": True, "trade_id": "TRADE-1"}

    tree = ast.parse(FALCON_SOURCE.read_text(encoding="utf-8"))
    definitions = [
        node for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "register_falcon_trade_registry_open"
    ]
    assert len(definitions) >= 2
    base_writer = definitions[0]
    namespace = {
        "central_trade_registry": RegistryProbe(),
        "TRADE_REGISTRY_IMPORT_ERROR": None,
        "HEALTH": {},
        "normalize_symbol_for_central": lambda value: value,
        "data_hora_sp_str": lambda: "2026-10-31 12:00:00",
        "FALCON_MODE": "PAPER",
        "TIMEFRAME": "15m",
    }
    module = ast.Module(body=[base_writer], type_ignores=[])
    ast.fix_missing_locations(module)
    exec(compile(module, str(FALCON_SOURCE), "exec"), namespace)

    result = namespace["register_falcon_trade_registry_open"]({
        "id": "FALCON-1",
        "symbol": "XRPUSDT",
        "side": "LONG",
        "entry": 2.0,
        "stop": 1.8,
        "tp50": 2.2,
        "setup": "TEST",
        "initial_qty": 2.0,
        "execution_mode": "LIVE",
        "registry_mode": "REAL",
        "lifecycle_id": "LIFECYCLE-1",
        "broker_stop_order_id": "STOP-1",
        "disaster_stop_order_id_readback_verified": True,
        "live_order": {
            "sent": True,
            "order_id": "ENTRY-1",
            "client_order_id": "ENTRY-CID-1",
            "disaster_stop": {
                "order_id": "STOP-1",
                "order_id_readback_verified": True,
            },
        },
    })

    assert result["ok"] is True
    assert captured["metadata"]["disaster_stop_order_id_readback_verified"] is True


def test_xrp_like_market_stop_plan_is_verified_and_diagnostics_are_propagated():
    normalizer = _load_broker_function(
        "_normalize_managed_order_payload",
        {"_cq_patch_safe_float": _safe_float},
    )
    stop = normalizer({
        "id": "STOP-1",
        "type": "market",
        "status": "open",
        "symbol": "XRPUSDT",
        "side": "sell",
        "amount": 2.0,
            "info": {
                "clientOrderID": "FDS1-0123456789ABCDEF01234567",
                "planType": "STOP_LOSS",
            "stopLossPrice": "1.8",
            "triggerPriceType": "MARK_PRICE",
            "positionSide": "LONG",
            "positionAction": "Close Long",
        },
    }, requested_symbol="XRPUSDT", requested_order_id="STOP-1")
    stop.update({"ok": True, "read_only": True, "sent": False})
    broker = _ReadOnlyBroker(_position_snapshot(), stop)
    health = {}

    result = _verifier(broker, health=health)(
        _position(), now_epoch=1000.0, force=True, persist_registry=False
    )

    assert result["status"] == "DISASTER_STOP_ACTIVE_VERIFIED"
    assert result["management_allowed"] is True
    assert result["semantic_stop_valid"] is True
    assert result["execution_type"] == "MARKET"
    assert result["plan_type"] == "STOP_LOSS"
    assert result["trigger_order_type"] is None
    assert result["stop_loss_evidence_present"] is True
    assert result["take_profit_evidence_present"] is False
    assert result["type_valid_reason"] == "MARKET_WITH_EXPLICIT_STOP_LOSS_EVIDENCE"
    assert health["falcon_disaster_stop_type_valid_reason"] == result["type_valid_reason"]
    assert broker.mutation_calls == []


@pytest.mark.parametrize(
    "updates",
    [
        {"type": "LIMIT"},
        {"side": "BUY"},
        {"position_side": "SHORT", "reduce_only": False},
    ],
)
def test_active_order_without_protective_type_side_or_close_semantics_is_rejected(updates):
    stop = _order_snapshot("OPEN")
    stop.update(updates)
    broker = _ReadOnlyBroker(_position_snapshot(), stop)

    result = _verifier(broker)(_position(), now_epoch=1000.0, force=True, persist_registry=False)

    assert result["management_allowed"] is False
    assert result["status"] == "DISASTER_STOP_EVIDENCE_INSUFFICIENT"
    assert result["stop_anomaly_reason"] == "STOP_TYPE_SIDE_OR_CLOSE_SEMANTICS_NOT_CONFIRMED"
    assert result["semantic_stop_valid"] is False
    assert result["stop_semantic_failure_reasons"]
    assert broker.mutation_calls == []


def _semantic_evidence(*, side="LONG", order_updates=None, hedge_mode=True, creation=None, identity_updates=None):
    order = _order_snapshot("OPEN")
    identity = {
        "symbol": "XRPUSDT",
        "side": side,
        "lifecycle_id": "LIFECYCLE-1",
        "order_id": "ORDER-1",
        "client_order_id": "CLIENT-1",
    }
    if identity_updates:
        identity.update(identity_updates)
    reference = 2.0
    if side == "SHORT":
        order.update({"side": "BUY", "position_side": "SHORT", "stop_price": 2.2})
    if order_updates:
        order.update(order_updates)
    namespace = _load_functions(
        (
            "_falcon_management_norm_symbol",
            "_falcon_management_norm_side",
            "_falcon_management_bool",
            "_falcon_protective_stop_evidence",
        ),
        {
            "safe_float": _safe_float,
            "FALCON_MANAGEMENT_AMOUNT_TOLERANCE": 1e-9,
        },
    )
    return namespace["_falcon_protective_stop_evidence"](
        order,
        identity,
        expected_amount=2.0,
        reference_price=reference,
        creation_evidence=creation,
        hedge_mode=hedge_mode,
        expected_stop_order_id="STOP-1",
    )


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_hedge_mode_accepts_opposite_close_side_with_matching_position_side(side):
    evidence = _semantic_evidence(side=side)

    assert evidence["semantic_stop_valid"] is True
    assert evidence["close_side_matches"] is True
    assert evidence["position_side_matches"] is True
    assert evidence["status_active"] is True


@pytest.mark.parametrize(
    ("side", "wrong_close_side"),
    [("LONG", "BUY"), ("SHORT", "SELL")],
)
def test_side_that_can_increase_hedge_position_is_rejected(side, wrong_close_side):
    evidence = _semantic_evidence(side=side, order_updates={"side": wrong_close_side})

    assert evidence["semantic_stop_valid"] is False
    assert evidence["close_side_matches"] is False


def test_conflicting_position_side_is_rejected():
    evidence = _semantic_evidence(order_updates={"position_side": "SHORT"})

    assert evidence["semantic_stop_valid"] is False
    assert evidence["position_side_matches"] is False


def test_trigger_market_alias_is_accepted_only_with_protective_semantics():
    evidence = _semantic_evidence(order_updates={"type": "TRIGGER_MARKET"})

    assert evidence["type_valid"] is True
    assert evidence["trigger_direction_valid"] is True
    assert evidence["semantic_stop_valid"] is True


@pytest.mark.parametrize("order_type", ["STOP", "STOP_MARKET", "STOP_LOSS", "TRIGGER_MARKET"])
def test_direct_protective_order_types_remain_accepted(order_type):
    evidence = _semantic_evidence(order_updates={"type": order_type})

    assert evidence["type_valid"] is True
    assert evidence["type_valid_reason"] == "DIRECT_PROTECTIVE_TYPE"
    assert evidence["semantic_stop_valid"] is True


def test_market_execution_with_explicit_stop_loss_plan_is_accepted_fail_closed():
    evidence = _semantic_evidence(order_updates={
        "type": "MARKET",
        "execution_type": "MARKET",
        "plan_type": "STOP_LOSS",
        "stop_loss_price": 1.8,
        "close_semantic": "Close Long",
    })

    assert evidence["execution_type"] == "MARKET"
    assert evidence["plan_type"] == "STOP_LOSS"
    assert evidence["stop_loss_evidence_present"] is True
    assert evidence["take_profit_evidence_present"] is False
    assert evidence["strong_ownership"] is True
    assert evidence["type_valid"] is True
    assert evidence["type_valid_reason"] == "MARKET_WITH_EXPLICIT_STOP_LOSS_EVIDENCE"
    assert evidence["semantic_stop_valid"] is True


def test_market_with_trigger_price_alone_is_not_a_semantic_stop():
    evidence = _semantic_evidence(order_updates={
        "type": "MARKET",
        "execution_type": "MARKET",
        "order_type": None,
        "plan_type": None,
        "trigger_order_type": None,
        "stop_loss_price": None,
    })

    assert evidence["trigger_direction_valid"] is True
    assert evidence["stop_loss_evidence_present"] is False
    assert evidence["type_valid"] is False
    assert evidence["type_valid_reason"] == "MARKET_WITHOUT_EXPLICIT_STOP_LOSS_EVIDENCE"
    assert evidence["semantic_stop_valid"] is False


@pytest.mark.parametrize(
    "order_updates",
    [
        {"plan_type": "TAKE_PROFIT"},
        {"take_profit_price": 2.2},
    ],
)
def test_market_with_any_take_profit_evidence_is_rejected(order_updates):
    payload = {
        "type": "MARKET",
        "execution_type": "MARKET",
    }
    payload.update(order_updates)
    evidence = _semantic_evidence(order_updates=payload)

    assert evidence["take_profit_evidence_present"] is True
    assert evidence["type_valid"] is False
    assert evidence["type_valid_reason"] == "TAKE_PROFIT_EVIDENCE_PRESENT"
    assert evidence["semantic_stop_valid"] is False


def test_simultaneous_stop_loss_and_take_profit_evidence_is_a_conflict():
    evidence = _semantic_evidence(order_updates={
        "type": "MARKET",
        "execution_type": "MARKET",
        "plan_type": "STOP_LOSS",
        "trigger_order_type": "TAKE_PROFIT_MARKET",
        "stop_loss_price": 1.8,
        "take_profit_price": 2.2,
    })

    assert evidence["stop_loss_evidence_present"] is True
    assert evidence["take_profit_evidence_present"] is True
    assert evidence["type_valid_reason"] == "SL_TP_EVIDENCE_CONFLICT"
    assert "SL_TP_EVIDENCE_CONFLICT" in evidence["factual_conflicts"]
    assert evidence["semantic_stop_valid"] is False


def test_market_requires_exact_stop_order_and_strong_lifecycle_identity():
    wrong_order = _semantic_evidence(order_updates={
        "id": "OTHER-STOP",
        "order_id": "OTHER-STOP",
        "type": "MARKET",
        "execution_type": "MARKET",
        "plan_type": "STOP_LOSS",
        "stop_loss_price": 1.8,
    })
    missing_lifecycle = _semantic_evidence(
        identity_updates={"lifecycle_id": None},
        order_updates={
            "type": "MARKET",
            "execution_type": "MARKET",
            "plan_type": "STOP_LOSS",
            "stop_loss_price": 1.8,
        },
    )

    assert wrong_order["order_identity_matches"] is False
    assert wrong_order["strong_ownership"] is False
    assert wrong_order["semantic_stop_valid"] is False
    assert missing_lifecycle["strong_ownership"] is False
    assert missing_lifecycle["type_valid_reason"] == "MARKET_WITHOUT_STRONG_OWNERSHIP"
    assert missing_lifecycle["semantic_stop_valid"] is False


def test_conflicting_creation_lifecycle_is_rejected():
    creation = {
        "eligible": True,
        "order_id": "STOP-1",
        "lifecycle_id": "OTHER-LIFECYCLE",
        "symbol": "XRPUSDT",
        "side": "SELL",
        "type": "STOP_MARKET",
        "position_side": "LONG",
        "stop_price": 1.8,
        "working_type": "MARK_PRICE",
        "amount": 2.0,
    }
    evidence = _semantic_evidence(creation=creation)

    assert "LIFECYCLE_ID_CONFLICT" in evidence["factual_conflicts"]
    assert evidence["semantic_stop_valid"] is False


@pytest.mark.parametrize("order_type", ["TAKE_PROFIT", "TAKE_PROFIT_MARKET", "TAKEPROFIT", "TP"])
def test_take_profit_alias_is_never_accepted_as_disaster_stop(order_type):
    evidence = _semantic_evidence(order_updates={"type": order_type})

    assert evidence["type_valid"] is False
    assert evidence["semantic_stop_valid"] is False


def test_one_way_requires_reduce_only_or_close_position():
    blocked = _semantic_evidence(
        hedge_mode=False,
        order_updates={"position_side": None, "reduce_only": False, "close_position": None},
    )
    allowed = _semantic_evidence(
        hedge_mode=False,
        order_updates={"position_side": None, "reduce_only": True, "close_position": None},
    )

    assert blocked["close_semantics_confirmed"] is False
    assert blocked["semantic_stop_valid"] is False
    assert allowed["reduce_only_confirmed"] is True
    assert allowed["semantic_stop_valid"] is True


def test_close_position_true_string_can_prove_full_close_without_quantity():
    evidence = _semantic_evidence(
        hedge_mode=False,
        order_updates={
            "position_side": None,
            "reduce_only": None,
            "close_position": "true",
            "amount": None,
            "remaining": None,
        },
    )

    assert evidence["close_position_confirmed"] is True
    assert evidence["full_close_confirmed"] is True
    assert evidence["quantity_covers_position"] is True
    assert evidence["semantic_stop_valid"] is True


def test_close_long_alias_can_prove_hedge_leg_semantics_when_position_side_is_absent():
    evidence = _semantic_evidence(
        hedge_mode=True,
        order_updates={"position_side": None, "close_semantic": "Close Long"},
    )

    assert evidence["position_side_matches"] is True
    assert evidence["close_semantics_confirmed"] is True
    assert evidence["semantic_stop_valid"] is True


def test_symbol_mismatch_and_undercoverage_are_fail_closed():
    symbol = _semantic_evidence(order_updates={"symbol": "SOLUSDT"})
    quantity = _semantic_evidence(order_updates={"amount": 1.5, "remaining": 1.5})

    assert symbol["symbol_matches"] is False
    assert symbol["semantic_stop_valid"] is False
    assert quantity["quantity_covers_position"] is False
    assert quantity["semantic_stop_valid"] is False


@pytest.mark.parametrize(
    ("side", "wrong_stop"),
    [("LONG", 2.2), ("SHORT", 1.8)],
)
def test_trigger_in_non_protective_direction_is_rejected(side, wrong_stop):
    evidence = _semantic_evidence(side=side, order_updates={"stop_price": wrong_stop})

    assert evidence["trigger_direction_valid"] is False
    assert evidence["semantic_stop_valid"] is False


def test_creation_evidence_only_fills_missing_fields_and_never_overwrites_conflict():
    creation = {
        "eligible": True,
        "order_id": "STOP-1",
        "lifecycle_id": "LIFECYCLE-1",
        "symbol": "XRPUSDT",
        "side": "SELL",
        "type": "STOP_MARKET",
        "position_side": "LONG",
        "reduce_only": False,
        "stop_price": 1.8,
        "working_type": "MARK_PRICE",
        "amount": 2.0,
        "hedge_mode_detected": True,
    }
    missing = _semantic_evidence(
        creation=creation,
        order_updates={
            "symbol": None,
            "type": None,
            "position_side": None,
            "stop_price": None,
            "working_type": None,
            "amount": None,
            "remaining": None,
        },
    )
    conflict = _semantic_evidence(creation=creation, order_updates={"side": "BUY"})

    assert missing["creation_fallback_eligible"] is True
    assert missing["semantic_stop_valid"] is True
    assert missing["order_type_source"] == "CENTRAL_CREATION_FALLBACK"
    assert conflict["factual_conflict"] is True
    assert "SIDE_CONFLICT" in conflict["factual_conflicts"]
    assert conflict["actual_side"] == "BUY"
    assert conflict["semantic_stop_valid"] is False


def test_creation_fallback_requires_exact_stop_order_and_strong_lifecycle_identity():
    namespace = _load_functions(
        ("_falcon_stop_creation_evidence",),
        {},
    )
    build = namespace["_falcon_stop_creation_evidence"]
    position = _position()
    eligible = build(position, {
        "lifecycle_id": "LIFECYCLE-1",
        "order_id": "ORDER-1",
        "client_order_id": "CLIENT-1",
    }, "STOP-1")
    missing_lifecycle = build(position, {"order_id": "ORDER-1"}, "STOP-1")
    wrong_stop = build(position, {
        "lifecycle_id": "LIFECYCLE-1",
        "order_id": "ORDER-1",
    }, "OTHER-STOP")

    assert eligible["eligible"] is True
    assert missing_lifecycle["eligible"] is False
    assert wrong_stop["eligible"] is False


@pytest.mark.parametrize("position_alias", ["posSide", "position_side"])
def test_broker_normalizer_recognizes_position_and_close_aliases(position_alias):
    normalizer = _load_broker_function(
        "_normalize_managed_order_payload",
        {"_cq_patch_safe_float": _safe_float},
    )
    normalized = normalizer({
        "id": "STOP-1",
        "status": "open",
        "info": {
            "symbol": "XRP-USDT",
            "planType": "TRIGGER_MARKET",
            "side": "SELL",
            position_alias: "LONG",
            "closePosition": "true",
            "triggerPrice": "1.8",
            "triggerPriceType": "MARK_PRICE",
            "origQty": "2.0",
            "positionAction": "Close Long",
        },
    }, requested_symbol="XRPUSDT", requested_order_id="STOP-1")

    assert normalized["position_side"] == "LONG"
    assert normalized["close_position"] == "true"
    assert normalized["type"] == "TRIGGER_MARKET"
    assert normalized["stop_price"] == pytest.approx(1.8)
    assert normalized["working_type"] == "MARK_PRICE"
    assert normalized["close_semantic"] == "Close Long"
    assert normalized["raw_info_available"] is True
    assert normalized["raw_info_exposed"] is False


def test_broker_normalizer_keeps_market_execution_and_stop_plan_separate():
    normalizer = _load_broker_function(
        "_normalize_managed_order_payload",
        {"_cq_patch_safe_float": _safe_float},
    )
    normalized = normalizer({
        "id": "STOP-1",
        "type": "market",
        "orderType": "market",
        "status": "open",
        "info": {
            "symbol": "XRP-USDT",
            "orderType": "STOP_LOSS",
            "planType": "STOP_LOSS",
            "triggerOrderType": "STOP_MARKET",
            "stopLossPrice": "1.0842",
            "side": "SELL",
            "positionSide": "LONG",
            "origQty": "9",
        },
    }, requested_symbol="XRPUSDT", requested_order_id="STOP-1")

    assert normalized["type"] == "MARKET"
    assert normalized["execution_type"] == "MARKET"
    assert normalized["order_type"] == "MARKET"
    assert normalized["plan_type"] == "STOP_LOSS"
    assert normalized["trigger_order_type"] == "STOP_MARKET"
    assert normalized["stop_loss_price"] == pytest.approx(1.0842)
    assert normalized["take_profit_price"] is None
    assert normalized["stop_price"] == pytest.approx(1.0842)
    assert normalized["type_sources"] == [
        {"field": "execution_type", "source": "payload.type", "value": "MARKET"},
        {"field": "order_type", "source": "payload.orderType", "value": "MARKET"},
        {"field": "order_type", "source": "info.orderType", "value": "STOP_LOSS"},
        {"field": "plan_type", "source": "info.planType", "value": "STOP_LOSS"},
        {"field": "trigger_order_type", "source": "info.triggerOrderType", "value": "STOP_MARKET"},
    ]


def test_active_stop_does_not_authorize_management_without_entry_fill_identity():
    entry = {
        "ok": True,
        "status": "CLOSED",
        "order_id": "ORDER-1",
        "client_order_id": "OTHER-CLIENT",
        "side": "BUY",
        "filled": 2.0,
        "read_only": True,
        "sent": False,
    }
    broker = _ReadOnlyBroker(_position_snapshot(), _order_snapshot("OPEN"), entry_snapshot=entry)

    result = _verifier(broker)(_position(), now_epoch=1000.0, force=True, persist_registry=False)

    assert result["entry_ownership_verified"] is False
    assert result["management_allowed"] is False
    assert result["status"] == "ENTRY_LIFECYCLE_OWNERSHIP_NOT_CONFIRMED"
    assert broker.mutation_calls == []


def test_active_stop_with_different_factual_order_id_is_never_authorized():
    stop = _order_snapshot("OPEN")
    stop["order_id"] = "OTHER-STOP"
    stop["id"] = "OTHER-STOP"
    broker = _ReadOnlyBroker(_position_snapshot(), stop)

    result = _verifier(broker)(_position(), now_epoch=1000.0, force=True, persist_registry=False)

    assert result["stop_order_identity_match"] is False
    assert result["management_allowed"] is False
    assert result["status"] == "DISASTER_STOP_IDENTITY_MISMATCH"
    assert result["stop_anomaly_reason"] == "STOP_ORDER_IDENTITY_MISMATCH"
    assert broker.mutation_calls == []


def test_missing_stop_with_open_position_is_critical_and_never_mutates_broker():
    broker = _ReadOnlyBroker(
        _position_snapshot(),
        {"ok": False, "status": "ORDER_NOT_FOUND", "read_only": True, "sent": False},
    )

    result = _verifier(broker)(_position(), now_epoch=1000.0, force=True, persist_registry=False)

    assert result["ok"] is False
    assert result["status"] == "DISASTER_STOP_NOT_FOUND"
    assert result["management_allowed"] is False
    assert result["stop_anomaly_detected"] is True
    assert result["stop_anomaly_reason"] == "DISASTER_STOP_NOT_FOUND"
    assert result["manual_intervention_required"] is True
    assert result["failsafe_eligible"] is False
    assert broker.mutation_calls == []


def test_generic_stop_snapshot_error_is_not_reclassified_as_not_found_or_filled():
    broker = _ReadOnlyBroker(
        _position_snapshot(),
        {"ok": False, "status": "ORDER_SNAPSHOT_ERROR", "read_only": True, "sent": False},
    )

    result = _verifier(broker)(_position(), now_epoch=1000.0, force=True, persist_registry=False)

    assert result["status"] == "STOP_ORDER_VERIFICATION_ERROR"
    assert result["stop_anomaly_reason"] == "STOP_ORDER_VERIFICATION_ERROR"
    assert result["central_only_reconcile_required"] is False
    assert result["stop_order_filled"] is False
    assert result["failsafe_eligible"] is False
    assert broker.mutation_calls == []


@pytest.mark.parametrize(
    ("terminal_status", "filled", "manual_suspected", "broker_stop_suspected"),
    [
        ("FILLED", 2.0, False, True),
        ("CANCELED", 0.0, True, False),
        ("ORDER_NOT_FOUND", 0.0, True, False),
    ],
)
def test_broker_flat_with_terminal_stop_becomes_central_only_reconciliation(
    terminal_status, filled, manual_suspected, broker_stop_suspected
):
    broker = _ReadOnlyBroker(
        _position_snapshot(amount=0.0, closed=True, matched_count=0),
        _order_snapshot(terminal_status, ok=terminal_status != "ORDER_NOT_FOUND", filled=filled),
    )
    if terminal_status == "ORDER_NOT_FOUND":
        broker.order_snapshot = {
            "ok": False,
            "status": terminal_status,
            "read_only": True,
            "sent": False,
        }
    position = _position()

    result = _verifier(broker)(position, now_epoch=1000.0, force=True, persist_registry=False)

    assert result["ok"] is True
    assert result["status"] == "CENTRAL_ONLY_RECONCILE_REQUIRED"
    assert result["central_only_reconcile_required"] is True
    assert result["management_allowed"] is False
    assert result["manual_user_close_suspected"] is manual_suspected
    assert result["broker_stop_execution_suspected"] is broker_stop_suspected
    assert position["central_only_evidence"]["matched_count"] == 0
    assert position["central_only_evidence"]["read_only"] is True
    assert position["central_only_evidence"]["sent"] is False
    assert broker.mutation_calls == []


def test_broker_flat_with_stop_still_active_is_blocked_not_terminal():
    broker = _ReadOnlyBroker(
        _position_snapshot(amount=0.0, closed=True, matched_count=0),
        _order_snapshot("OPEN"),
    )

    result = _verifier(broker)(_position(), now_epoch=1000.0, force=True, persist_registry=False)

    assert result["ok"] is False
    assert result["status"] == "BROKER_FLAT_STOP_TERMINAL_STATE_UNCONFIRMED"
    assert result["central_only_reconcile_required"] is False
    assert result["management_allowed"] is False
    assert result["manual_intervention_required"] is True
    assert broker.mutation_calls == []


def test_triggered_is_not_treated_as_filled_or_as_flat_terminal_evidence():
    broker = _ReadOnlyBroker(
        _position_snapshot(amount=0.0, closed=True, matched_count=0),
        _order_snapshot("TRIGGERED", filled=0.0),
    )

    result = _verifier(broker)(_position(), now_epoch=1000.0, force=True, persist_registry=False)

    assert result["stop_order_triggered"] is True
    assert result["stop_order_filled"] is False
    assert result["status"] == "BROKER_FLAT_STOP_TERMINAL_STATE_UNCONFIRMED"
    assert result["central_only_reconcile_required"] is False
    assert broker.mutation_calls == []


def test_partial_terminal_stop_fill_never_becomes_reliable_full_fill_evidence():
    broker = _ReadOnlyBroker(
        _position_snapshot(amount=0.0, closed=True, matched_count=0),
        _order_snapshot("FILLED", amount=2.0, filled=0.5),
    )
    position = _position()

    result = _verifier(broker)(position, now_epoch=1000.0, force=True, persist_registry=False)

    assert result["central_only_reconcile_required"] is True
    assert result["stop_order_filled"] is True
    assert result["stop_order_full_fill_confirmed"] is False
    assert result["manual_user_close_suspected"] is True
    assert position["central_only_evidence"]["stop_order_full_fill_confirmed"] is False
    assert broker.mutation_calls == []


@pytest.mark.parametrize(
    "updates",
    [
        {"order_id": "OTHER-STOP"},
        {"type": "LIMIT"},
        {"side": "BUY"},
        {"filled": 0.5},
    ],
)
def test_stop_fill_requires_exact_protective_identity_and_complete_quantity(updates):
    order = _order_snapshot("FILLED", filled=2.0)
    order.update({"average": 1.79, **updates})
    namespace = _load_functions(
        (
            "_falcon_management_norm_symbol",
            "_falcon_management_norm_side",
            "falcon_position_identity",
            "_falcon_stop_status_flags",
            "_falcon_management_bool",
            "_falcon_protective_stop_evidence",
            "_falcon_confirmed_stop_fill_evidence",
        ),
        {
            "safe_float": _safe_float,
            "FALCON_MANAGEMENT_AMOUNT_TOLERANCE": 1e-9,
        },
    )
    position = _position(entry_ownership_verified=True)

    evidence = namespace["_falcon_confirmed_stop_fill_evidence"](
        position,
        "PID-1",
        order,
        2.0,
    )

    assert evidence["confirmed"] is False


def test_stop_fill_can_close_lifecycle_only_with_exact_factual_evidence():
    order = _order_snapshot("FILLED", filled=2.0)
    order["average"] = 1.79
    namespace = _load_functions(
        (
            "_falcon_management_norm_symbol",
            "_falcon_management_norm_side",
            "falcon_position_identity",
            "_falcon_stop_status_flags",
            "_falcon_management_bool",
            "_falcon_protective_stop_evidence",
            "_falcon_confirmed_stop_fill_evidence",
        ),
        {
            "safe_float": _safe_float,
            "FALCON_MANAGEMENT_AMOUNT_TOLERANCE": 1e-9,
        },
    )

    evidence = namespace["_falcon_confirmed_stop_fill_evidence"](
        _position(entry_ownership_verified=True),
        "PID-1",
        order,
        2.0,
    )

    assert evidence["confirmed"] is True
    assert evidence["actual_stop_order_id"] == "STOP-1"
    assert evidence["average"] == pytest.approx(1.79)


def _alert_namespace(redis_store: dict, health: dict):
    def redis_get_json(key, default=None):
        value = redis_store.get(key, default)
        return dict(value) if isinstance(value, dict) else value

    def redis_set_json(key, value):
        redis_store[key] = dict(value)
        return True

    return _load_functions(
        (
            "_falcon_management_norm_symbol",
            "_falcon_management_norm_side",
            "falcon_position_identity",
            "falcon_position_identity_fingerprint",
            "_falcon_prune_timestamped_map",
            "_falcon_management_alert_fingerprint",
            "falcon_management_alert_decision",
            "falcon_clear_management_alert",
        ),
        {
            "safe_float": _safe_float,
            "time": real_time,
            "data_hora_sp_str": lambda: "15/07/2026 10:00:00",
            "redis_get_json": redis_get_json,
            "redis_set_json": redis_set_json,
            "FALCON_MANAGEMENT_ALERT_GUARD_KEY": "test:alerts",
            "FALCON_MANAGEMENT_ALERT_COOLDOWN_SECONDS": 3600,
            "management_alert_guard_lock": threading.RLock(),
            "_management_alert_guard_memory": {},
            "HEALTH": health,
        },
    )


def test_management_spam_guard_persists_before_suppressing_and_clear_rearms():
    redis_store: dict = {}
    health: dict = {}
    namespace = _alert_namespace(redis_store, health)
    decide = namespace["falcon_management_alert_decision"]
    clear = namespace["falcon_clear_management_alert"]
    position = _position()

    first = decide(position, "CENTRAL_ONLY_RECONCILE_REQUIRED", now_epoch=1000.0, position_id="PID-1")
    repeated = decide(position, "CENTRAL_ONLY_RECONCILE_REQUIRED", now_epoch=1001.0, position_id="PID-1")

    assert first["send"] is True and first["persisted"] is True
    assert repeated["send"] is False and repeated["suppressed"] is True
    assert repeated["entry"]["attempt_count"] == 1
    assert repeated["entry"]["suppressed_count"] == 1
    assert health["falcon_management_spam_guard_status"] == "SUPPRESSED_COOLDOWN"
    assert clear(position, position_id="PID-1")["removed"] == 1

    rearmed = decide(position, "CENTRAL_ONLY_RECONCILE_REQUIRED", now_epoch=1002.0, position_id="PID-1")
    assert rearmed["send"] is True
    assert rearmed["entry"]["attempt_count"] == 1

    unsafe_first = decide(position, "TP50:MANAGED_CLOSE_POSITION_NOT_SAFE", now_epoch=1003.0, position_id="PID-1")
    unsafe_repeat = decide(position, "TP50:MANAGED_CLOSE_POSITION_NOT_SAFE", now_epoch=1004.0, position_id="PID-1")
    assert unsafe_first["send"] is True
    assert unsafe_repeat["send"] is False
    assert unsafe_repeat["entry"]["suppressed_count"] == 1


def _reconcile_namespace(positions: dict, redis_store: dict, saved: list, now_epoch: float):
    class _Clock:
        @staticmethod
        def time():
            return now_epoch

    def redis_get_json(key, default=None):
        value = redis_store.get(key, default)
        return dict(value) if isinstance(value, dict) else value

    def redis_set_json(key, value):
        redis_store[key] = dict(value)
        return True

    def save_positions(value):
        positions.clear()
        positions.update(value)
        saved.append(dict(value))
        return True

    namespace = _load_functions(
        (
            "_falcon_management_norm_symbol",
            "_falcon_management_norm_side",
            "falcon_position_identity",
            "falcon_position_identity_fingerprint",
            "falcon_position_tombstone_keys",
            "_falcon_prune_timestamped_map",
            "falcon_reconcile_remove_position",
        ),
        {
            "safe_float": _safe_float,
            "time": _Clock,
            "data_hora_sp_str": lambda: "15/07/2026 10:00:00",
            "redis_get_json": redis_get_json,
            "redis_set_json": redis_set_json,
            "get_positions": lambda: positions,
            "save_positions": save_positions,
            "falcon_clear_management_alert": lambda *_args, **_kwargs: {
                "ok": True,
                "removed": 1,
                "no_order_sent": True,
            },
            "falcon_refresh_management_safety_health": lambda value: {"count": len(value)},
            "FALCON_CENTRAL_ONLY_TOMBSTONES_KEY": "test:tombstones",
            "FALCON_CENTRAL_ONLY_EVIDENCE_MAX_AGE_SECONDS": 300,
            "FALCON_MANAGEMENT_AMOUNT_TOLERANCE": 1e-9,
            "position_mutation_lock": threading.RLock(),
            "_central_only_tombstones_memory": {},
        },
    )
    return namespace["falcon_reconcile_remove_position"]


def _reconcilable_position(*, checked_epoch: float):
    return _position(
        central_only_reconcile_required=True,
        central_only_evidence={
            "broker_flat": True,
            "position_closed": True,
            "position_qty": 0.0,
            "matched_count": 0,
            "read_only": True,
            "sent": False,
            "checked_epoch": checked_epoch,
            "symbol": "XRPUSDT",
            "side": "LONG",
            "trade_id": "TRADE-1",
            "lifecycle_id": "LIFECYCLE-1",
            "order_id": "ORDER-1",
            "client_order_id": "CLIENT-1",
            "stop_order_status": "ORDER_NOT_FOUND",
            "stop_order_active": False,
        },
    )


def test_reconcile_remove_requires_exact_fresh_identity_and_persists_tombstone_first():
    positions = {"PID-1": _reconcilable_position(checked_epoch=990.0)}
    redis_store: dict = {}
    saved: list = []
    remove = _reconcile_namespace(positions, redis_store, saved, now_epoch=1000.0)

    mismatch = remove(order_id="OTHER", lifecycle_id="LIFECYCLE-1", trade_id="TRADE-1")
    assert mismatch["status"] == "POSITION_IDENTITY_CONFLICT"
    assert mismatch["ok"] is False
    assert "PID-1" in positions

    result = remove(
        position_id="PID-1",
        order_id="ORDER-1",
        client_order_id="CLIENT-1",
        lifecycle_id="LIFECYCLE-1",
        trade_id="TRADE-1",
    )

    assert result["ok"] is True
    assert result["status"] == "CENTRAL_ONLY_POSITION_REMOVED"
    assert result["removed"] is True
    assert positions == {}
    assert saved == [{}]
    tombstones = redis_store["test:tombstones"]
    assert "ORDER|ORDER-1" in tombstones
    assert "CLIENT|CLIENT-1" in tombstones
    assert "LIFECYCLE|LIFECYCLE-1" in tombstones
    assert all(item["reason"] == "CENTRAL_ONLY_BROKER_FLAT_RECONCILED" for item in tombstones.values())
    assert result["no_order_sent"] is True


def test_reconcile_remove_rejects_stale_flat_evidence_without_removing_position():
    positions = {"PID-1": _reconcilable_position(checked_epoch=600.0)}
    redis_store: dict = {}
    saved: list = []
    remove = _reconcile_namespace(positions, redis_store, saved, now_epoch=1000.0)

    result = remove(order_id="ORDER-1", lifecycle_id="LIFECYCLE-1", trade_id="TRADE-1")

    assert result["ok"] is False
    assert result["status"] == "POSITION_NOT_RECONCILABLE"
    assert result["removed"] is False
    assert "PID-1" in positions
    assert saved == []
    assert "test:tombstones" not in redis_store


def test_reconcile_remove_rejects_reused_position_id_with_different_requested_key():
    positions = {"PID-NEW": _reconcilable_position(checked_epoch=990.0)}
    redis_store: dict = {}
    saved: list = []
    remove = _reconcile_namespace(positions, redis_store, saved, now_epoch=1000.0)

    result = remove(
        position_id="PID-OLD",
        order_id="ORDER-1",
        client_order_id="CLIENT-1",
        lifecycle_id="LIFECYCLE-1",
        trade_id="TRADE-1",
    )

    assert result["ok"] is False
    assert result["status"] == "POSITION_IDENTITY_CONFLICT"
    assert result["conflicts"] == [{"position_id": "PID-NEW", "fields": ["position_id"]}]
    assert "PID-NEW" in positions
    assert saved == []


def test_reconciliation_tombstone_blocks_stale_save_but_allows_same_day_reentry_with_new_ids():
    old_position = _position(
        lifecycle_id="LIFECYCLE-OLD",
        live_order_id="ORDER-OLD",
        live_client_order_id="CLIENT-OLD",
    )
    new_position = _position(
        lifecycle_id="LIFECYCLE-NEW",
        live_order_id="ORDER-NEW",
        live_client_order_id="CLIENT-NEW",
    )
    tombstones = {
        "LIFECYCLE|LIFECYCLE-OLD": {"updated_epoch": 1000.0},
        "ORDER|ORDER-OLD": {"updated_epoch": 1000.0},
        "CLIENT|CLIENT-OLD": {"updated_epoch": 1000.0},
    }
    namespace = _load_functions(
        (
            "_falcon_management_norm_symbol",
            "_falcon_management_norm_side",
            "falcon_position_identity",
            "falcon_position_tombstone_keys",
            "_falcon_prune_timestamped_map",
            "falcon_filter_reconciled_positions",
        ),
        {
            "safe_float": _safe_float,
            "time": SimpleNamespace(time=lambda: 1001.0),
            "redis_get_json": lambda _key, _default=None: dict(tombstones),
            "FALCON_CENTRAL_ONLY_TOMBSTONES_KEY": "test:tombstones",
            "_central_only_tombstones_memory": {},
        },
    )
    filter_positions = namespace["falcon_filter_reconciled_positions"]

    assert filter_positions({"FALCON15:XRPUSDT:LONG:2026-07-15": old_position}) == {}
    assert filter_positions({"FALCON15:XRPUSDT:LONG:2026-07-15": new_position}) == {
        "FALCON15:XRPUSDT:LONG:2026-07-15": new_position
    }


def test_broker_order_snapshot_exposes_protective_evidence_read_only():
    calls: list[tuple] = []

    class Exchange:
        def fetch_order(self, order_id, symbol):
            calls.append(("fetch_order", order_id, symbol))
            return {
                "id": order_id,
                "status": "open",
                "type": "stop_market",
                "side": "sell",
                "amount": 2.0,
                "filled": 0.0,
                "remaining": 2.0,
                "datetime": "2026-07-15T10:00:00Z",
                "stopPrice": 1.8,
                "info": {
                    "clientOrderId": "STOP-CLIENT-1",
                    "workingType": "MARK_PRICE",
                    "positionSide": "LONG",
                    "reduceOnly": False,
                    "closePosition": False,
                },
            }

    snapshot = _load_broker_function(
        "managed_order_snapshot",
        {
            "exchange": lambda: Exchange(),
            "normalize_symbol": lambda value: str(value),
            "_cq_patch_safe_float": _safe_float,
            "REAL_POSITION_MANAGEMENT_HARDENING_VERSION": "TEST",
            "ccxt": SimpleNamespace(OrderNotFound=type("OrderNotFound", (Exception,), {})),
        },
    )("XRPUSDT", "STOP-1")

    assert calls == [("fetch_order", "STOP-1", "XRPUSDT")]
    assert snapshot["ok"] is True and snapshot["read_only"] is True and snapshot["sent"] is False
    assert snapshot["order_id"] == "STOP-1"
    assert snapshot["requested_order_id"] == "STOP-1"
    assert snapshot["type"] == "STOP_MARKET"
    assert snapshot["working_type"] == "MARK_PRICE"
    assert snapshot["side"] == "SELL"
    assert snapshot["position_side"] == "LONG"
    assert snapshot["reduce_only"] is False
    assert snapshot["close_position"] is False
    assert snapshot["amount"] == pytest.approx(2.0)
    assert snapshot["timestamp"] == "2026-07-15T10:00:00Z"


def test_broker_order_snapshot_normalizes_structured_order_not_found():
    class OrderNotFound(Exception):
        pass

    class Exchange:
        def fetch_order(self, _order_id, _symbol):
            raise OrderNotFound("missing")

    snapshot = _load_broker_function(
        "managed_order_snapshot",
        {
            "exchange": lambda: Exchange(),
            "normalize_symbol": lambda value: str(value),
            "_cq_patch_safe_float": _safe_float,
            "_managed_exception_details": lambda exc: {
                "error_type": type(exc).__name__,
                "error": "ORDER_LOOKUP_ERROR_SANITIZED",
            },
            "REAL_POSITION_MANAGEMENT_HARDENING_VERSION": "TEST",
            "ccxt": SimpleNamespace(OrderNotFound=OrderNotFound),
        },
    )("XRPUSDT", "STOP-404")

    assert snapshot["ok"] is False
    assert snapshot["status"] == "ORDER_NOT_FOUND"
    assert snapshot["error_type"] == "OrderNotFound"
    assert snapshot["read_only"] is True and snapshot["sent"] is False


class _StopLoop(BaseException):
    pass


class _SingleCycleClock:
    @staticmethod
    def time():
        return 1000.0

    @staticmethod
    def sleep(_seconds):
        raise _StopLoop


class _TwoCycleClock:
    sleep_calls = 0

    @classmethod
    def time(cls):
        return 1000.0 + cls.sleep_calls

    @classmethod
    def sleep(cls, _seconds):
        cls.sleep_calls += 1
        if cls.sleep_calls >= 2:
            raise _StopLoop


def test_management_loop_central_only_preflight_skips_all_normal_management_and_mutations():
    drain_state = RuntimeDrainState()
    position_lock = threading.RLock()
    broker = _ReadOnlyBroker(
        _position_snapshot(amount=0.0, closed=True, matched_count=0),
        _order_snapshot("CANCELED", filled=0.0),
    )
    positions = {"PID-1": _position()}
    saved: list[dict] = []
    forbidden_calls: list[str] = []

    def save_then_begin_drain(value):
        assert position_lock._is_owned()
        saved.append(dict(value))
        drain_state.begin_draining()
        return True

    def read_positions():
        assert position_lock._is_owned()
        return positions

    def forbidden(name):
        def fail(*_args, **_kwargs):
            forbidden_calls.append(name)
            raise AssertionError(f"normal management reached: {name}")

        return fail

    namespace = _load_functions(
        (
            "_falcon_management_norm_symbol",
            "_falcon_management_norm_side",
            "falcon_position_identity",
            "_falcon_stop_status_flags",
            "_falcon_management_bool",
            "_falcon_stop_creation_evidence",
            "_falcon_protective_stop_evidence",
            "_falcon_stop_not_found_evidence",
            "_falcon_update_stop_health",
            "falcon_verify_live_disaster_stop",
            "management_loop",
        ),
        {
            "safe_float": _safe_float,
            "time": _SingleCycleClock,
            "RUNTIME_DRAIN": drain_state,
            "position_mutation_lock": position_lock,
            "data_hora_sp_str": lambda: "15/07/2026 10:00:00",
            "central_broker": broker,
            "HEALTH": {},
            "get_positions": read_positions,
            "save_positions": save_then_begin_drain,
            "falcon_is_live_real_position": lambda _pos: True,
            "falcon_real_remaining_qty": lambda pos: _safe_float(pos.get("remaining_qty")),
            "falcon_update_registry_management": lambda *_args, **_kwargs: {"ok": True},
            "falcon_handle_terminal_stop_emergency": lambda *_args, **_kwargs: {
                "incident_detected": False,
                "status": "NO_TERMINAL_STOP_EMERGENCY",
            },
            "falcon_management_alert_decision": lambda *_args, **_kwargs: {
                "send": False,
                "suppressed": True,
            },
            "record_event": forbidden("record_event"),
            "safe_send_telegram": forbidden("telegram"),
            "safe_fetch_price": forbidden("price"),
            "update_mfe_mae": forbidden("mfe_mae"),
            "falcon_handle_live_stop_cross": forbidden("stop_close"),
            "close_position": forbidden("close"),
            "falcon_try_execute_tp50_real_partial": forbidden("tp50"),
            "falcon_apply_live_stop_update": forbidden("break_even_or_trailing"),
            "calc_chandelier_stop": forbidden("trailing"),
            "falcon_refresh_management_safety_health": lambda value: {"count": len(value)},
            "refresh_health_stats": lambda: None,
            "FALCON_STOP_VERIFY_INTERVAL_SECONDS": 15,
            "FALCON_STOP_VERIFY_PERSIST_SECONDS": 60,
            "FALCON_MANAGEMENT_AMOUNT_TOLERANCE": 1e-9,
            "MANAGEMENT_SLEEP_SECONDS": 1,
        },
    )

    namespace["management_loop"]()

    assert forbidden_calls == []
    assert len(saved) == 1
    assert drain_state.is_draining()
    assert drain_state.active_management_cycles() == 0
    assert positions["PID-1"]["central_only_reconcile_required"] is True
    assert positions["PID-1"]["live_management_block_reason"] == "CENTRAL_ONLY_RECONCILE_REQUIRED"
    assert [call[0] for call in broker.read_calls] == ["position", "order", "order"]
    assert broker.mutation_calls == []


def _run_live_management_for_unreconciled_position(position):
    drain_state = RuntimeDrainState()
    original_position = dict(position)
    positions = {"PID-HISTORIC": position}
    forbidden_calls: list[str] = []
    saved: list[dict] = []

    def forbidden(name):
        def fail(*_args, **_kwargs):
            forbidden_calls.append(name)
            raise AssertionError(f"historical position reached normal management: {name}")

        return fail

    def save_then_begin_drain(value):
        saved.append({key: dict(row) for key, row in value.items()})
        drain_state.begin_draining()
        return True

    namespace = _load_functions(
        (
            "falcon_position_has_live_order_evidence",
            "falcon_position_is_quarantined_paper",
            "management_loop",
        ),
        {
            "safe_float": _safe_float,
            "time": _SingleCycleClock,
            "RUNTIME_DRAIN": drain_state,
            "FALCON_MODE": "LIVE",
            "data_hora_sp_str": lambda: "02/12/2026 10:00:00",
            "HEALTH": {},
            "get_positions": lambda: positions,
            "save_positions": save_then_begin_drain,
            "falcon_is_live_real_position": lambda _pos: False,
            "falcon_management_alert_decision": lambda *_args, **_kwargs: {
                "send": False,
                "suppressed": True,
            },
            "safe_fetch_price": forbidden("price"),
            "update_mfe_mae": forbidden("mfe_mae"),
            "close_position": forbidden("close"),
            "record_event": forbidden("event"),
            "safe_send_telegram": forbidden("telegram"),
            "falcon_refresh_management_safety_health": lambda value: {"count": len(value)},
            "refresh_health_stats": lambda: None,
            "MANAGEMENT_SLEEP_SECONDS": 1,
        },
    )

    namespace["management_loop"]()
    return namespace, positions, original_position, saved, forbidden_calls


def _unreconciled_paper_management_row(**updates):
    row = {
        "symbol": "XRPUSDT",
        "side": "LONG",
        "entry": 2.0,
        "stop": 1.8,
        "tp50": 2.2,
        "execution_mode": "PAPER",
        "registry_mode": "PAPER",
    }
    row.update(updates)
    return row


def test_live_management_preserves_unreconciled_paper_position_without_advancing_it():
    historical_paper = _unreconciled_paper_management_row()

    namespace, positions, original, saved, forbidden_calls = (
        _run_live_management_for_unreconciled_position(historical_paper)
    )

    assert forbidden_calls == []
    assert positions["PID-HISTORIC"] == original
    assert saved == [{"PID-HISTORIC": original}]
    assert namespace["HEALTH"]["falcon_live_management_reconciliation_ready"] is True


@pytest.mark.parametrize(
    ("runtime_mode", "position_updates", "expected_open"),
    (
        ("LIVE", {}, False),
        ("LIVE", {"execution_mode": "", "registry_mode": ""}, True),
        ("LIVE", {"live_order": {"clientOrderId": "UNVERIFIED"}}, True),
        ("LIVE", {"registry_mode": "VERIFY"}, True),
        ("PAPER", {}, True),
    ),
)
def test_quarantined_paper_blocks_only_paper_symbol_duplicate_checks(
    runtime_mode, position_updates, expected_open
):
    functions = _load_functions(
        (
            "falcon_position_has_live_order_evidence",
            "falcon_position_is_quarantined_paper",
            "has_open_position_for_symbol",
        ),
        {
            "FALCON_MODE": runtime_mode,
            "ALLOW_SAME_SYMBOL_BOTH_SETUPS": False,
        },
    )
    position = _unreconciled_paper_management_row(**position_updates)

    assert functions["has_open_position_for_symbol"](
        {"PID-HISTORIC": position}, "XRPUSDT"
    ) is expected_open


@pytest.mark.parametrize(
    ("runtime_mode", "rows", "expected_count"),
    (
        ("LIVE", [_unreconciled_paper_management_row()], 0),
        ("LIVE", [_unreconciled_paper_management_row(), {"execution_mode": "LIVE"}], 1),
        (
            "LIVE",
            [
                _unreconciled_paper_management_row(),
                _unreconciled_paper_management_row(live_order_id="UNKNOWN"),
            ],
            1,
        ),
        ("PAPER", [_unreconciled_paper_management_row()], 1),
    ),
)
def test_runtime_position_limit_excludes_only_quarantined_paper_rows(
    runtime_mode, rows, expected_count
):
    functions = _load_functions(
        (
            "falcon_position_has_live_order_evidence",
            "falcon_position_is_quarantined_paper",
            "falcon_open_position_count_for_runtime",
        ),
        {"FALCON_MODE": runtime_mode},
    )

    assert functions["falcon_open_position_count_for_runtime"](
        {str(index): row for index, row in enumerate(rows)}
    ) == expected_count


@pytest.mark.parametrize(
    ("position", "expected_count"),
    (
        ({"execution_mode": "PAPER", "registry_mode": "PAPER"}, 0),
        ({"execution_mode": "paper", "registry_mode": ""}, 0),
        ({"registry_mode": "REAL"}, 1),
        ({"execution_mode": "LIVE"}, 1),
        ({}, 1),
        ({"execution_mode": "PAPER", "live_order_id": "UNVERIFIED"}, 1),
        ({"execution_mode": "LIVE", "status": "CLOSED"}, 0),
    ),
)
def test_live_position_cap_fails_closed_for_every_open_non_paper_row(
    position, expected_count
):
    functions = _load_functions(("falcon_live_positions_count",), {})

    assert functions["falcon_live_positions_count"]({"PID": position}) == expected_count


def test_live_position_cap_rejects_non_mapping_snapshot_rows():
    functions = _load_functions(("falcon_live_positions_count",), {})

    with pytest.raises(ValueError, match="FALCON_POSITION_ROW_INVALID_FOR_LIVE_CAP"):
        functions["falcon_live_positions_count"]({"PID": None})


def test_live_management_blocks_position_with_unverified_execution_mode():
    unknown_position = _unreconciled_paper_management_row(
        execution_mode="",
        registry_mode="",
    )

    namespace, positions, _original, saved, forbidden_calls = (
        _run_live_management_for_unreconciled_position(unknown_position)
    )

    assert forbidden_calls == []
    assert positions["PID-HISTORIC"]["live_management_block_reason"] == (
        "POSITION_EXECUTION_MODE_UNVERIFIED"
    )
    assert saved[0]["PID-HISTORIC"]["live_management_block_reason"] == (
        "POSITION_EXECUTION_MODE_UNVERIFIED"
    )
    assert namespace["HEALTH"]["falcon_live_management_reconciliation_ready"] is False


def test_live_management_does_not_skip_paper_labeled_row_with_live_order_evidence():
    conflicting_position = _unreconciled_paper_management_row(
        live_order_id="UNVERIFIED-LIVE-ORDER",
    )

    namespace, positions, _original, _saved, forbidden_calls = (
        _run_live_management_for_unreconciled_position(conflicting_position)
    )

    assert forbidden_calls == []
    assert positions["PID-HISTORIC"]["live_management_block_reason"] == (
        "LIVE_ORDER_IDENTITY_INSUFFICIENT"
    )
    assert positions["PID-HISTORIC"]["stop_anomaly_detected"] is True
    assert namespace["HEALTH"]["falcon_live_management_reconciliation_ready"] is False


def test_live_management_does_not_skip_paper_execution_with_unrecognized_registry_mode():
    conflicting_position = _unreconciled_paper_management_row(
        registry_mode="VERIFY",
    )

    namespace, positions, _original, _saved, forbidden_calls = (
        _run_live_management_for_unreconciled_position(conflicting_position)
    )

    assert forbidden_calls == []
    assert positions["PID-HISTORIC"]["live_management_block_reason"] == (
        "POSITION_EXECUTION_MODE_UNVERIFIED"
    )
    assert namespace["HEALTH"]["falcon_live_management_reconciliation_ready"] is False


def test_live_management_fails_closed_on_paper_execution_real_registry_mode():
    conflicting_position = _unreconciled_paper_management_row(
        registry_mode="REAL",
    )

    namespace, positions, _original, _saved, forbidden_calls = (
        _run_live_management_for_unreconciled_position(conflicting_position)
    )

    assert forbidden_calls == []
    assert namespace["falcon_position_is_quarantined_paper"](
        positions["PID-HISTORIC"]
    ) is False
    assert positions["PID-HISTORIC"]["live_management_block_reason"] == (
        "LIVE_ORDER_IDENTITY_INSUFFICIENT"
    )
    assert positions["PID-HISTORIC"]["stop_anomaly_detected"] is True
    assert namespace["HEALTH"]["falcon_live_management_reconciliation_ready"] is False


@pytest.mark.parametrize(
    ("evidence_location", "evidence_field", "evidence_value"),
    (
        ("position", "entry_order_id", "UNVERIFIED-ORDER"),
        ("position", "tp50_real_order_id", "UNVERIFIED-CLOSE-ORDER"),
        ("position", "tp50_client_order_id", "UNVERIFIED-CLOSE-CLIENT"),
        ("position", "emergency_close_order_id", "UNVERIFIED-CLOSE-ORDER"),
        ("position", "entry_sent", True),
        ("position", "entry_sent", None),
        ("position", "entry_ack_persistence_degraded", False),
        ("position", "entry_ownership_verified", False),
        ("position", "client_order_id_reservation_status", None),
        ("position", "falcon_client_order_id_generator_version", "v1"),
        ("position", "tp50_real_executed", True),
        ("position", "emergency_close_attempted", True),
        ("position", "tp50_client_order_id_pending", {"client_order_id": "PENDING"}),
        ("position", "stop_client_order_id_pending", {"client_order_id": "PENDING"}),
        ("position", "initial_stop_failure_incident_id", "INCIDENT"),
        ("position", "initial_stop_failure_containment", {"attempted": True}),
        ("position", "live_management_reconciliation_pending", False),
        ("position", "live_management_block_reason", "LIVE_RECONCILIATION_PENDING"),
        ("position", "live_stop_crossed_epoch", 0.0),
        ("position", "live_stop_crossed_at", "02/12/2026 10:00:00"),
        ("position", "live_stop_verification", {"status": "STOP_UNKNOWN"}),
        ("position", "entry_order_snapshot", {"status": "UNKNOWN", "read_only": True}),
        ("position", "stop_anomaly_detected", False),
        ("position", "stop_anomaly_last_reason", None),
        ("position", "stop_verification_signature", "VERIFICATION-DIGEST"),
        ("position", "tp50_partial_pending", False),
        ("position", "terminal_stop_emergency_recovery", {"sent": None}),
        ("position", "terminal_stop_emergency_incident_id", "INCIDENT"),
        ("position", "terminal_stop_emergency_sent", False),
        ("position", "terminal_stop_emergency_confirmed", False),
        ("position", "terminal_stop_emergency_reconcile_required", False),
        ("position", "terminal_stop_emergency_last_decision", {"status": "UNKNOWN"}),
        ("position", "stop_replacement_in_progress", False),
        ("position", "stop_order_active", False),
        ("position", "stop_order_status", "CANCELED"),
        ("position", "stop_order_id", "STOP-ID"),
        ("position", "disaster_stop_active_verified", False),
        ("position", "broker_stop_amount", 0.0),
        ("position", "disaster_stop_order_id_readback_verified", False),
        ("tp50_real_execution", "sent", True),
        ("live_order", "sent", None),
        ("position", "exchange_order_id", "UNVERIFIED-ORDER"),
        ("position", "orderId", "UNVERIFIED-ORDER"),
        ("position", "clientOrderID", "UNVERIFIED-CLIENT"),
        ("position", "broker_stop_order_id", "UNVERIFIED-ORDER"),
        ("position", "broker_stop_client_order_id", "UNVERIFIED-CLIENT"),
        ("position", "disaster_stop_client_order_id", "UNVERIFIED-CLIENT"),
        ("position", "broker_entry_reference", "UNVERIFIED-REFERENCE"),
        ("position", "execution_sent", True),
        ("position", "execution_sent", "true"),
        ("position", "entry_acknowledged", True),
        ("live_order", "client_order_id", "UNVERIFIED-ORDER"),
        ("live_order", "clientOrderID", "UNVERIFIED-ORDER"),
        ("live_order", "orderID", "UNVERIFIED-ORDER"),
        ("live_order", "order", {"id": "UNVERIFIED-ORDER"}),
        ("live_order_info", "orderId", "UNVERIFIED-ORDER"),
        ("live_order_info", "clientOrderID", "UNVERIFIED-CLIENT"),
        ("live_order_disaster_stop", "orderId", "UNVERIFIED-STOP"),
        ("live_order_disaster_stop", "clientOrderID", "UNVERIFIED-CLIENT"),
        ("live_order_disaster_stop", "stop_operationally_armed", True),
    ),
)
def test_live_management_blocks_paper_labeled_rows_with_order_identity_aliases(
    evidence_location, evidence_field, evidence_value
):
    conflicting_position = _unreconciled_paper_management_row(live_order={})
    if evidence_location == "live_order_info":
        conflicting_position["live_order"]["info"] = {
            evidence_field: evidence_value
        }
    elif evidence_location == "live_order_disaster_stop":
        conflicting_position["live_order"]["disaster_stop"] = {
            evidence_field: evidence_value
        }
    elif evidence_location == "tp50_real_execution":
        conflicting_position["tp50_real_execution"] = {
            evidence_field: evidence_value
        }
    elif evidence_location == "live_order":
        conflicting_position["live_order"] = {evidence_field: evidence_value}
    else:
        conflicting_position[evidence_field] = evidence_value

    namespace, positions, _original, _saved, forbidden_calls = (
        _run_live_management_for_unreconciled_position(conflicting_position)
    )

    assert forbidden_calls == []
    assert positions["PID-HISTORIC"]["live_management_block_reason"] == (
        "LIVE_ORDER_IDENTITY_INSUFFICIENT"
    )
    assert namespace["HEALTH"]["falcon_live_management_reconciliation_ready"] is False


@pytest.mark.parametrize(
    "row_updates",
    (
        {"live_order": None},
        {"live_order": []},
        {"live_order": {}},
        {"live_order": {"status": "open"}},
        {"live_order": {"unexpected_snapshot_field": "unknown"}},
        {"live_order": {"info": None}},
        {"live_order": {"info": []}},
        {"live_order": {"info": {}}},
        {"live_order": {"disaster_stop": None}},
        {"live_order": {"disaster_stop": "unknown"}},
        {"live_order": {"disaster_stop": {}}},
        {"live_order": {"order": None}},
        {"live_order": {"order": []}},
        {"live_order": {"order": "unknown"}},
        {"live_order": {"order": {}}},
    ),
)
def test_malformed_nested_order_snapshots_are_not_quarantined_as_paper(row_updates):
    functions = _load_functions(
        (
            "falcon_position_has_live_order_evidence",
            "falcon_position_is_quarantined_paper",
        ),
        {},
    )
    row = _unreconciled_paper_management_row(**row_updates)

    assert functions["falcon_position_has_live_order_evidence"](row) is True
    assert functions["falcon_position_is_quarantined_paper"](row) is False

    namespace, positions, _original, _saved, forbidden_calls = (
        _run_live_management_for_unreconciled_position(row)
    )
    assert forbidden_calls == []
    assert positions["PID-HISTORIC"]["live_management_block_reason"] == (
        "LIVE_ORDER_IDENTITY_INSUFFICIENT"
    )
    assert namespace["HEALTH"]["falcon_live_management_reconciliation_ready"] is False


def test_two_management_cycles_emit_one_central_only_alert_and_never_tp50_spam():
    _TwoCycleClock.sleep_calls = 0
    broker = _ReadOnlyBroker(
        _position_snapshot(amount=0.0, closed=True, matched_count=0),
        _order_snapshot("CANCELED", filled=0.0),
    )
    positions = {"PID-1": _position()}
    redis_store: dict = {}
    telegram: list[tuple[str, dict]] = []
    events: list[str] = []
    forbidden_calls: list[str] = []

    def redis_get_json(key, default=None):
        value = redis_store.get(key, default)
        return dict(value) if isinstance(value, dict) else value

    def redis_set_json(key, value):
        redis_store[key] = dict(value)
        return True

    def forbidden(name):
        def fail(*_args, **_kwargs):
            forbidden_calls.append(name)
            raise AssertionError(f"normal management reached: {name}")

        return fail

    namespace = _load_functions(
        (
            "_falcon_management_norm_symbol",
            "_falcon_management_norm_side",
            "falcon_position_identity",
            "falcon_position_identity_fingerprint",
            "_falcon_prune_timestamped_map",
            "_falcon_management_alert_fingerprint",
            "falcon_management_alert_decision",
            "_falcon_stop_status_flags",
            "_falcon_management_bool",
            "_falcon_stop_creation_evidence",
            "_falcon_protective_stop_evidence",
            "_falcon_stop_not_found_evidence",
            "_falcon_update_stop_health",
            "falcon_verify_live_disaster_stop",
            "management_loop",
        ),
        {
            "safe_float": _safe_float,
            "time": _TwoCycleClock,
            "RUNTIME_DRAIN": RuntimeDrainState(),
            "data_hora_sp_str": lambda: "15/07/2026 10:00:00",
            "central_broker": broker,
            "HEALTH": {},
            "get_positions": lambda: positions,
            "save_positions": lambda _value: True,
            "redis_get_json": redis_get_json,
            "redis_set_json": redis_set_json,
            "management_alert_guard_lock": threading.RLock(),
            "_management_alert_guard_memory": {},
            "FALCON_MANAGEMENT_ALERT_GUARD_KEY": "test:alerts",
            "FALCON_MANAGEMENT_ALERT_COOLDOWN_SECONDS": 3600,
            "falcon_is_live_real_position": lambda _pos: True,
            "falcon_real_remaining_qty": lambda pos: _safe_float(pos.get("remaining_qty")),
            "falcon_update_registry_management": lambda *_args, **_kwargs: {"ok": True},
            "falcon_handle_terminal_stop_emergency": lambda *_args, **_kwargs: {
                "incident_detected": False,
                "status": "NO_TERMINAL_STOP_EMERGENCY",
            },
            "record_event": lambda event_type, *_args, **_kwargs: events.append(event_type),
            "safe_send_telegram": lambda message, **kwargs: telegram.append((message, kwargs)),
            "safe_fetch_price": forbidden("price"),
            "update_mfe_mae": forbidden("mfe_mae"),
            "falcon_handle_live_stop_cross": forbidden("stop_close"),
            "close_position": forbidden("close"),
            "falcon_try_execute_tp50_real_partial": forbidden("tp50"),
            "falcon_apply_live_stop_update": forbidden("break_even_or_trailing"),
            "calc_chandelier_stop": forbidden("trailing"),
            "falcon_refresh_management_safety_health": lambda value: {"count": len(value)},
            "refresh_health_stats": lambda: None,
            "FALCON_STOP_VERIFY_INTERVAL_SECONDS": 15,
            "FALCON_STOP_VERIFY_PERSIST_SECONDS": 60,
            "FALCON_MANAGEMENT_AMOUNT_TOLERANCE": 1e-9,
            "MANAGEMENT_SLEEP_SECONDS": 1,
        },
    )

    with pytest.raises(_StopLoop):
        namespace["management_loop"]()

    assert forbidden_calls == []
    assert events == ["FALCON_CENTRAL_ONLY_RECONCILE_REQUIRED"]
    assert len(telegram) == 1
    assert "FALCON CENTRAL-ONLY RECONCILE REQUIRED" in telegram[0][0]
    assert "TP50 REAL" not in telegram[0][0]
    assert "MANAGED_CLOSE_POSITION_NOT_SAFE" not in telegram[0][0]
    guard = redis_store["test:alerts"]
    assert len(guard) == 1
    assert next(iter(guard.values()))["suppressed_count"] == 1
    assert broker.mutation_calls == []


def test_close_position_registry_failure_latches_and_skips_close_projections():
    health: dict = {}
    latch_calls: list[tuple] = []
    projection_calls: list[str] = []
    namespace = _load_functions(
        ("close_position",),
        {
            "safe_float": _safe_float,
            "pnl_pct_for_side": lambda *_args: -1.0,
            "r_for_side": lambda *_args: -0.5,
            "data_hora_sp_str": lambda: "08/12/2026 12:00:00",
            "close_falcon_trade_registry": lambda *_args, **_kwargs: {
                "ok": False,
                "status": "REGISTRY_WRITE_FAILED",
            },
            "FALCON_MODE": "PAPER",
            "HEALTH": health,
            "falcon_persist_paper_persistence_latch": lambda reason, **kwargs: (
                latch_calls.append((reason, kwargs))
                or {"ok": True, "status": "LATCH_PERSISTED"}
            ),
            "redis_list_append": lambda *_args, **_kwargs: projection_calls.append("trade"),
            "record_event": lambda *_args, **_kwargs: projection_calls.append("event"),
            "safe_send_telegram": lambda *_args, **_kwargs: projection_calls.append("telegram"),
        },
    )
    pos = {
        "symbol": "XRPUSDT",
        "side": "LONG",
        "execution_mode": "PAPER",
        "entry": 2.0,
        "stop": 1.8,
        "mfe_pct": 0.0,
        "mfe_r": 0.0,
    }

    result = namespace["close_position"]("PID-1", pos, 1.8, "STOP")

    assert result["closed"] is False
    assert result["status"] == "FALCON_PAPER_CLOSE_REGISTRY_PERSISTENCE_REQUIRED"
    assert pos["falcon_persistence_failure_components"] == ["REGISTRY_SYNC_FAILED"]
    assert health["falcon_paper_persistence_reconciliation_required"] is True
    assert latch_calls[0][0] == "FALCON_PAPER_CLOSE_REGISTRY_PERSISTENCE_REQUIRED"
    assert latch_calls[0][1]["signal"] is pos
    assert projection_calls == []


def test_epoch_blocks_legacy_position_writers_and_closers_before_side_effects():
    side_effects: list[str] = []
    health: dict = {}
    namespace = _load_functions(
        ("save_positions", "close_position", "falcon_reconcile_remove_position"),
        {
            "FALCON_PAPER_EPOCH_CONFIGURED": True,
            "FALCON_MODE": "PAPER",
            "HEALTH": health,
            "position_mutation_lock": threading.RLock(),
            "redis_set_json": lambda *_args, **_kwargs: side_effects.append("redis"),
            "close_falcon_trade_registry": lambda *_args, **_kwargs: side_effects.append("registry"),
            "redis_get_json": lambda *_args, **_kwargs: side_effects.append("read"),
        },
    )

    assert namespace["save_positions"]({"PID": {"status": "OPEN"}}) is False
    close = namespace["close_position"]("PID", {}, 1.0, "STOP")
    remove = namespace["falcon_reconcile_remove_position"](
        position_id="PID", order_id="ORDER-1"
    )

    assert close["status"] == "FALCON_PAPER_EPOCH_REQUIRES_INTEGRATED_LIFECYCLE"
    assert close["registry_write_attempted"] is False
    assert remove["status"] == "FALCON_PAPER_EPOCH_REQUIRES_INTEGRATED_LIFECYCLE"
    assert remove["position_write_attempted"] is False
    assert side_effects == []
    assert health["falcon_legacy_positions_write_blocked"] is True
    assert health["falcon_legacy_close_blocked"] is True
    assert health["falcon_legacy_reconcile_remove_blocked"] is True


def test_management_loop_retains_paper_position_when_close_registry_is_unconfirmed():
    drain_state = RuntimeDrainState()
    position_lock = threading.RLock()
    positions = {
        "PID-PAPER": {
            "symbol": "XRPUSDT",
            "side": "LONG",
            "execution_mode": "PAPER",
            "registry_mode": "PAPER",
            "entry": 2.0,
            "stop": 1.8,
            "initial_stop": 1.8,
            "tp50": 2.2,
            "mfe_pct": 0.0,
            "mfe_r": 0.0,
            "management_cycles": 0,
        }
    }
    saved: list[dict] = []
    close_calls: list[tuple] = []

    def save_then_begin_drain(value):
        assert position_lock._is_owned()
        saved.append(dict(value))
        drain_state.begin_draining()
        return True

    def fail_close(pid, pos, *_args):
        close_calls.append((pid, pos))
        pos["falcon_persistence_failure_components"] = ["REGISTRY_SYNC_FAILED"]
        return {"closed": False, "status": "REGISTRY_WRITE_FAILED"}

    namespace = _load_functions(
        ("management_loop",),
        {
            "safe_float": _safe_float,
            "time": _SingleCycleClock,
            "RUNTIME_DRAIN": drain_state,
            "position_mutation_lock": position_lock,
            "MANAGEMENT_SLEEP_SECONDS": 1,
            "FALCON_MODE": "PAPER",
            "HEALTH": {},
            "get_positions": lambda: positions,
            "save_positions": save_then_begin_drain,
            "data_hora_sp_str": lambda: "08/12/2026 12:00:00",
            "falcon_is_live_real_position": lambda _pos: False,
            "falcon_position_has_live_order_evidence": lambda _pos: False,
            "falcon_position_is_quarantined_paper": lambda _pos: True,
            "safe_fetch_price": lambda _symbol: 1.7,
            "update_mfe_mae": lambda pos, _price: pos,
            "close_position": fail_close,
            "falcon_refresh_management_safety_health": lambda value: {"count": len(value)},
            "refresh_health_stats": lambda: None,
            "MANAGEMENT_SLEEP_SECONDS": 1,
        },
    )

    namespace["management_loop"]()

    assert len(close_calls) == 1
    assert close_calls[0][0] == "PID-PAPER"
    assert len(saved) == 1
    assert "PID-PAPER" in saved[0]
    assert saved[0]["PID-PAPER"]["falcon_persistence_failure_components"] == [
        "REGISTRY_SYNC_FAILED"
    ]
    assert drain_state.active_management_cycles() == 0
    assert position_lock.acquire(blocking=False)
    position_lock.release()


def test_epoch_record_event_reports_failed_redis_projection():
    health = {}
    namespace = _load_functions(
        ("record_event",),
        {
            "safe_float": _safe_float,
            "data_hora_sp_str": lambda: "14/12/2026 12:00:00",
            "FALCON_MODE": "PAPER",
            "FALCON_PAPER_EPOCH_CONFIGURED": True,
            "FALCON_PAPER_EPOCH_CONTEXT": SimpleNamespace(epoch_id="epoch-test"),
            "EVENTS_KEY": "falcon:paper:events",
            "HEALTH": health,
            "cq_framework": None,
            "redis_list_append": lambda *_args, **_kwargs: False,
        },
    )

    result = namespace["record_event"](
        "SIGNAL",
        {"symbol": "BTCUSDT", "execution_mode": "PAPER", "paper_epoch_id": "epoch-test"},
    )

    assert result is None
    assert (
        health["falcon_paper_epoch_event_projection_status"]
        == "FALCON_PAPER_EPOCH_EVENT_PROJECTION_FAILED"
    )


def test_epoch_daily_trade_guard_uses_full_durable_ledger_not_redis_projection():
    epoch_id = "epoch-daily-guard"
    redis_reads = []
    state = {
        "ok": True,
        "falcon_paper_epoch_id": epoch_id,
        "positions": [
            {
                "trade_id": "closed-today",
                "bot": "FALCON",
                "mode": "PAPER",
                "paper_epoch_id": epoch_id,
                "status": "CLOSED",
                "symbol": "BTCUSDT",
                "ny_date": "2026-12-08",
            }
        ],
    }
    namespace = _load_functions(
        ("had_trade_today",),
        {
            "ONE_TRADE_PER_SYMBOL_PER_DAY": True,
            "FALCON_PAPER_EPOCH_CONFIGURED": True,
            "FALCON_MODE": "PAPER",
            "FALCON_PAPER_EPOCH_CONTEXT": SimpleNamespace(epoch_id=epoch_id),
            "datetime": datetime,
            "get_falcon_paper_epoch_state": lambda: state,
            "get_signals": lambda: redis_reads.append("signals") or [],
            "get_trades": lambda: redis_reads.append("trades") or [],
        },
    )

    assert namespace["had_trade_today"]("BTCUSDT", "2026-12-08") is True
    assert namespace["had_trade_today"]("BTCUSDT", "2026-12-09") is False
    assert namespace["had_trade_today"]("ETHUSDT", "2026-12-08") is False
    assert redis_reads == []


def test_epoch_daily_trade_guard_fails_closed_on_incomplete_ledger_identity():
    epoch_id = "epoch-daily-guard"
    namespace = _load_functions(
        ("had_trade_today",),
        {
            "ONE_TRADE_PER_SYMBOL_PER_DAY": True,
            "FALCON_PAPER_EPOCH_CONFIGURED": True,
            "FALCON_MODE": "PAPER",
            "FALCON_PAPER_EPOCH_CONTEXT": SimpleNamespace(epoch_id=epoch_id),
            "datetime": datetime,
            "get_falcon_paper_epoch_state": lambda: {
                "ok": True,
                "falcon_paper_epoch_id": epoch_id,
                "positions": [
                    {
                        "trade_id": "missing-date",
                        "bot": "FALCON",
                        "mode": "PAPER",
                        "paper_epoch_id": epoch_id,
                        "status": "CLOSED",
                        "symbol": "BTCUSDT",
                    }
                ],
            },
            "get_signals": lambda: pytest.fail("legacy/Redis signal fallback"),
            "get_trades": lambda: pytest.fail("legacy/Redis trade fallback"),
        },
    )

    with pytest.raises(RuntimeError, match="FALCON_PAPER_EPOCH_POSITION_IDENTITY_INVALID"):
        namespace["had_trade_today"]("BTCUSDT", "2026-12-08")


def test_confirmed_live_stop_keeps_reconciliation_open_when_registry_close_fails():
    health: dict = {}
    close_calls: list[tuple] = []
    namespace = _load_functions(
        ("falcon_handle_live_stop_cross",),
        {
            "safe_float": _safe_float,
            "HEALTH": health,
            "falcon_real_remaining_qty": lambda _pos: 2.0,
            "_falcon_confirmed_stop_fill_evidence": lambda *_args: {
                "confirmed": True,
                "average": 1.8,
            },
            "close_position": lambda *args: (
                close_calls.append(args)
                or {
                    "closed": False,
                    "status": "FALCON_LIVE_CLOSE_REGISTRY_PERSISTENCE_REQUIRED",
                }
            ),
        },
    )
    position = {
        "symbol": "XRPUSDT",
        "side": "LONG",
        "remaining_qty": 2.0,
        "broker_stop_order_id": "STOP-1",
    }

    result = namespace["falcon_handle_live_stop_cross"](
        "PID-LIVE",
        position,
        1.7,
        verified_position_snapshot={"ok": True, "position_closed": True},
        verified_order_snapshot={"status": "FILLED"},
    )

    assert len(close_calls) == 1
    assert result["closed"] is False
    assert result["broker_position_closed"] is True
    assert result["reconciliation_required"] is True
    assert result["status"] == "FALCON_LIVE_CLOSE_REGISTRY_PERSISTENCE_REQUIRED"
    assert health["falcon_live_management_reconciliation_ready"] is False


@pytest.mark.parametrize(
    "side,stop,price,proposal",
    [
        ("LONG", 100., 120., 115.),
        ("SHORT", 100., 80., 85.),
        ("LONG", 125., 125., None),
        ("SHORT", 75., 75., None),
        ("LONG", 125., 121., None),
        ("SHORT", 75., 79., None),
    ],
)
def test_epoch_manager_uses_only_integrated_ledger_and_passes_management_rules(side, stop, price, proposal):
    epoch_id = "falcon-paper-epoch-test"
    position = {
        "trade_id": "PAPER-TRADE-1",
        "symbol": "XRPUSDT",
        "side": side,
        "bot": "FALCON",
        "mode": "PAPER",
        "paper_epoch_id": epoch_id,
        "status": "OPEN",
        "entry": 100.0,
        "sl_initial": 90. if side == "LONG" else 110.,
        "sl_current": stop,
        "tp50": 110. if side == "LONG" else 90.,
        "tp50_hit": True,
        "trailing_active": stop != 100.,
        "breakeven": True,
    }
    health = {
        "data_mount_verified": True,
        "state_files_valid": True,
        "state_files_status": "PAPER_STATE_FILES_PRESENT",
        "falcon_paper_epoch_persistence_state_ready": True,
        "falcon_paper_epoch_persistence_state_status": "FALCON_PAPER_EPOCH_STATE_READY",
        "falcon_paper_epoch_lifecycle_log_ready": True,
        "falcon_paper_epoch_lifecycle_log_status": "FALCON_PAPER_EPOCH_LIFECYCLE_STORAGE_READY",
        "falcon_paper_epoch_lifecycle_outbox_pending": 0,
        "falcon_paper_epoch_id": epoch_id,
        "pending_outcome": 0,
    }
    lifecycle_calls: list[tuple] = []
    chandelier_calls: list[dict] = []

    def chandelier(pos):
        chandelier_calls.append(dict(pos))
        if proposal is None:
            raise ValueError("simulated bad OHLCV after crossing the existing stop")
        return proposal

    def lifecycle_update(**kwargs):
        lifecycle_calls.append(kwargs)
        return {"ok": True, "status": "PAPER_LIFECYCLE_UPDATED"}

    namespace = _load_functions(
        ("_falcon_manage_paper_epoch_cycle",),
        {
            "FALCON_PAPER_EPOCH_CONFIGURED": True,
            "FALCON_PAPER_EPOCH_CONTEXT": SimpleNamespace(epoch_id=epoch_id),
            "HEALTH": {},
            "get_falcon_paper_epoch_management_state": lambda: {
                **health,
                "ok": True,
                "falcon_paper_epoch_management_only": False,
                "positions": [position],
            },
            "outcome_evaluator_health": lambda: {
                "falcon_paper_epoch_routing_ready": True,
                "falcon_paper_epoch_routing_status": "FALCON_PAPER_EPOCH_STATE_READY",
                "falcon_paper_epoch_id": epoch_id,
                "falcon_paper_epoch_identity_blocked": 0,
            },
            "update_paper_position_price": lifecycle_update,
            "flush_falcon_paper_epoch_lifecycle_events": lambda: {
                "ok": True,
                "status": "FALCON_PAPER_EPOCH_LIFECYCLE_OUTBOX_EMPTY",
            },
            "safe_float": _safe_float,
            "safe_fetch_price": lambda _symbol, *, epoch_position: (price, 1234) if epoch_position == position else None,
            "r_for_side": lambda side, entry, stop, price: (
                (price - entry) / abs(entry - stop)
                if side == "LONG"
                else (entry - price) / abs(entry - stop)
            ),
            "calc_chandelier_stop": chandelier,
            "BE_TRIGGER_R": 1.5,
            "TRAIL_TRIGGER_R": 2.0,
            "math": math,
            "data_hora_sp_str": lambda: "08/12/2026 12:00:00",
        },
    )

    result = namespace["_falcon_manage_paper_epoch_cycle"]()

    assert result["ok"] is True
    assert result["managed_count"] == 1
    assert lifecycle_calls == [
        {
            "trade_id": "PAPER-TRADE-1",
            "price": price,
            "_falcon_manager_cycle": True,
            "_ticker_ms": 1234,
            "_be_trigger_r": 1.5,
            "_trailing_stop": proposal,
        }
    ]
    if proposal is None:
        assert not chandelier_calls
    else:
        assert len(chandelier_calls) == 1
        assert chandelier_calls[0]["stop"] == stop
        assert chandelier_calls[0]["initial_stop"] == position["sl_initial"]
    assert namespace["HEALTH"]["falcon_paper_epoch_manager_ready"] is True
    assert namespace["HEALTH"]["falcon_paper_epoch_runtime_integration_ready"] is True
    assert namespace["HEALTH"]["falcon_paper_epoch_runtime_integration_status"] == (
        "FALCON_PAPER_EPOCH_RUNTIME_INTEGRATED"
    )


def test_epoch_manager_keeps_projection_latch_blocked_but_allows_existing_position_management():
    epoch_id = "falcon-paper-epoch-management-only"
    lifecycle_calls = []
    position = {
        "trade_id": "PAPER-MANAGEMENT-ONLY-1",
        "symbol": "BTCUSDT",
        "side": "LONG",
        "bot": "FALCON",
        "mode": "PAPER",
        "paper_epoch_id": epoch_id,
        "status": "OPEN",
        "entry": 100.0,
        "sl_initial": 90.0,
        "sl_current": 100.0,
        "tp50": 120.0,
        "breakeven": True,
    }
    management_state = {
        "ok": True,
        "data_mount_verified": True,
        "falcon_paper_epoch_persistence_state_ready": True,
        "falcon_paper_epoch_persistence_state_status": (
            "FALCON_PAPER_EPOCH_MANAGEMENT_ONLY_RECONCILIATION_REQUIRED"
        ),
        "falcon_paper_epoch_management_only": True,
        "falcon_paper_epoch_admission_ready": False,
        "falcon_paper_epoch_lifecycle_log_ready": True,
        "falcon_paper_epoch_lifecycle_log_status": "FALCON_PAPER_EPOCH_LIFECYCLE_STORAGE_READY",
        "falcon_paper_epoch_lifecycle_outbox_pending": 0,
        "falcon_paper_epoch_id": epoch_id,
        "positions": [position],
        "pending_outcome": 0,
    }
    namespace = _load_functions(
        ("_falcon_manage_paper_epoch_cycle",),
        {
            "FALCON_PAPER_EPOCH_CONFIGURED": True,
            "FALCON_PAPER_EPOCH_CONTEXT": SimpleNamespace(epoch_id=epoch_id),
            "HEALTH": {},
            "get_falcon_paper_epoch_management_state": lambda: dict(management_state),
            "update_paper_position_price": lambda **kwargs: (
                lifecycle_calls.append(kwargs)
                or {"ok": True, "status": "PAPER_LIFECYCLE_UPDATED"}
            ),
            "safe_fetch_price": lambda _symbol, *, epoch_position: (105.0, 2345) if epoch_position == position else None,
            "flush_falcon_paper_epoch_lifecycle_events": lambda: {
                "ok": True,
                "status": "FALCON_PAPER_EPOCH_LIFECYCLE_OUTBOX_EMPTY",
            },
            "safe_float": _safe_float,
            "r_for_side": lambda side, entry, stop, price: (
                (price - entry) / abs(entry - stop)
                if side == "LONG"
                else (entry - price) / abs(entry - stop)
            ),
            "BE_TRIGGER_R": 10.0,
            "TRAIL_TRIGGER_R": 20.0,
            "math": math,
            "data_hora_sp_str": lambda: "14/12/2026 12:00:00",
        },
    )

    result = namespace["_falcon_manage_paper_epoch_cycle"]()

    assert result["ok"] is True
    assert result["status"] == "MANAGED_WITH_RECONCILIATION_REQUIRED"
    assert result["managed_count"] == 1
    assert lifecycle_calls == [
        {
            "trade_id": "PAPER-MANAGEMENT-ONLY-1",
            "price": 105.0,
            "_falcon_manager_cycle": True,
            "_ticker_ms": 2345,
            "_be_trigger_r": 10.0,
            "_trailing_stop": None,
        }
    ]
    assert namespace["HEALTH"]["falcon_paper_epoch_manager_ready"] is True
    assert namespace["HEALTH"]["falcon_paper_epoch_runtime_integration_ready"] is False
    assert namespace["HEALTH"]["falcon_paper_epoch_runtime_integration_status"] == (
        "FALCON_PAPER_EPOCH_RECONCILIATION_REQUIRED_MANAGEMENT_ONLY"
    )


def test_epoch_manager_fails_closed_when_lifecycle_outbox_replay_fails():
    epoch_id = "falcon-paper-epoch-outbox-failure-test"
    health = {
        "data_mount_verified": True,
        "falcon_paper_epoch_persistence_state_ready": True,
        "falcon_paper_epoch_persistence_state_status": "FALCON_PAPER_EPOCH_STATE_READY",
        "falcon_paper_epoch_lifecycle_log_ready": True,
        "falcon_paper_epoch_lifecycle_log_status": "FALCON_PAPER_EPOCH_LIFECYCLE_STORAGE_READY",
        "falcon_paper_epoch_lifecycle_outbox_pending": 0,
        "falcon_paper_epoch_id": epoch_id,
        "pending_outcome": 0,
    }
    namespace = _load_functions(
        ("_falcon_manage_paper_epoch_cycle",),
        {
            "FALCON_PAPER_EPOCH_CONFIGURED": True,
            "FALCON_PAPER_EPOCH_CONTEXT": SimpleNamespace(epoch_id=epoch_id),
            "HEALTH": {},
            "get_falcon_paper_epoch_management_state": lambda: {
                **health,
                "ok": True,
                "positions": [],
                "falcon_paper_epoch_management_only": False,
            },
            "outcome_evaluator_health": lambda: {
                "falcon_paper_epoch_routing_ready": True,
                "falcon_paper_epoch_routing_status": "FALCON_PAPER_EPOCH_STATE_READY",
                "falcon_paper_epoch_id": epoch_id,
                "falcon_paper_epoch_identity_blocked": 0,
            },
            "update_paper_position_price": lambda **_kwargs: {
                "ok": True,
                "status": "PAPER_LIFECYCLE_UPDATED",
            },
            "flush_falcon_paper_epoch_lifecycle_events": lambda: {
                "ok": False,
                "status": "FALCON_PAPER_EPOCH_LIFECYCLE_LOG_WRITE_FAILED",
            },
            "safe_float": _safe_float,
            "math": math,
        },
    )

    result = namespace["_falcon_manage_paper_epoch_cycle"]()

    assert result["ok"] is False
    assert result["status"].startswith(
        "FALCON_PAPER_EPOCH_MANAGER_CYCLE_INCOMPLETE:"
    )
    assert "FALCON_PAPER_EPOCH_LIFECYCLE_LOG_WRITE_FAILED" in result["status"]
    assert namespace["HEALTH"]["falcon_paper_epoch_manager_ready"] is False
    assert namespace["HEALTH"]["falcon_paper_epoch_runtime_integration_ready"] is False


def test_epoch_manager_fails_closed_when_outcome_records_do_not_reconcile():
    epoch_id = "falcon-paper-epoch-outcome-reconcile-failure"
    health = {
        "data_mount_verified": True,
        "falcon_paper_epoch_persistence_state_ready": True,
        "falcon_paper_epoch_persistence_state_status": "FALCON_PAPER_EPOCH_STATE_READY",
        "falcon_paper_epoch_lifecycle_log_ready": True,
        "falcon_paper_epoch_lifecycle_log_status": "FALCON_PAPER_EPOCH_LIFECYCLE_STORAGE_READY",
        "falcon_paper_epoch_lifecycle_outbox_pending": 0,
        "falcon_paper_epoch_id": epoch_id,
        "pending_outcome": 0,
    }
    namespace = _load_functions(
        ("_falcon_manage_paper_epoch_cycle",),
        {
            "FALCON_PAPER_EPOCH_CONFIGURED": True,
            "FALCON_PAPER_EPOCH_CONTEXT": SimpleNamespace(epoch_id=epoch_id),
            "HEALTH": {},
            "get_falcon_paper_epoch_management_state": lambda: {
                **health,
                "ok": True,
                "positions": [],
                "falcon_paper_epoch_management_only": False,
            },
            "outcome_evaluator_health": lambda: {
                "falcon_paper_epoch_routing_ready": False,
                "falcon_paper_epoch_routing_status": (
                    "FALCON_PAPER_EPOCH_OUTCOME_RECONCILIATION_INVALID"
                ),
                "falcon_paper_epoch_id": epoch_id,
                "falcon_paper_epoch_identity_blocked": 0,
            },
            "update_paper_position_price": lambda **_kwargs: {
                "ok": True,
                "status": "PAPER_LIFECYCLE_UPDATED",
            },
            "flush_falcon_paper_epoch_lifecycle_events": lambda: {
                "ok": True,
                "status": "FALCON_PAPER_EPOCH_LIFECYCLE_OUTBOX_EMPTY",
            },
            "safe_float": _safe_float,
            "math": math,
        },
    )

    result = namespace["_falcon_manage_paper_epoch_cycle"]()

    assert result["ok"] is False
    assert result["status"] == "FALCON_PAPER_EPOCH_OUTCOME_RECONCILIATION_INVALID"
    assert namespace["HEALTH"]["falcon_paper_epoch_manager_ready"] is False
    assert namespace["HEALTH"]["falcon_paper_epoch_runtime_integration_ready"] is False


def test_epoch_manager_fails_closed_on_invalid_owner_or_epoch_before_price_or_write():
    epoch_id = "falcon-paper-epoch-test"
    bad_position = {
        "trade_id": "PAPER-TRADE-1",
        "symbol": "XRPUSDT",
        "side": "LONG",
        "bot": "FALCON",
        "mode": "PAPER",
        "paper_epoch_id": "unexpected-epoch",
        "status": "OPEN",
        "entry": 100.0,
        "sl_initial": 90.0,
        "sl_current": 90.0,
        "tp50": 110.0,
    }
    calls: list[str] = []
    namespace = _load_functions(
        ("_falcon_manage_paper_epoch_cycle",),
        {
            "FALCON_PAPER_EPOCH_CONFIGURED": True,
            "FALCON_PAPER_EPOCH_CONTEXT": SimpleNamespace(epoch_id=epoch_id),
            "HEALTH": {},
            "get_falcon_paper_epoch_management_state": lambda: {
                "ok": True,
                "data_mount_verified": True,
                "state_files_valid": True,
                "state_files_status": "PAPER_STATE_FILES_PRESENT",
                "falcon_paper_epoch_persistence_state_ready": True,
                "falcon_paper_epoch_persistence_state_status": "FALCON_PAPER_EPOCH_STATE_READY",
                "falcon_paper_epoch_management_only": False,
                "positions": [bad_position],
                "pending_outcome": 0,
                "falcon_paper_epoch_lifecycle_log_ready": True,
                "falcon_paper_epoch_lifecycle_log_status": "FALCON_PAPER_EPOCH_LIFECYCLE_STORAGE_READY",
                "falcon_paper_epoch_lifecycle_outbox_pending": 0,
                "falcon_paper_epoch_id": epoch_id,
            },
            "safe_fetch_price": lambda _symbol, **_kwargs: calls.append("price"),
            "update_paper_position_price": lambda **_kwargs: calls.append("write"),
            "safe_float": _safe_float,
            "math": math,
        },
    )

    result = namespace["_falcon_manage_paper_epoch_cycle"]()

    assert result["ok"] is False
    assert result["status"] == "FALCON_PAPER_EPOCH_POSITION_OWNERSHIP_OR_SHAPE_INVALID"
    assert calls == []
    assert namespace["HEALTH"]["falcon_paper_epoch_manager_ready"] is False
    assert namespace["HEALTH"]["falcon_paper_epoch_runtime_integration_ready"] is False


def test_management_loop_routes_epoch_cycles_without_legacy_redis_reads_or_writes():
    drain_state = RuntimeDrainState()
    position_lock = threading.RLock()
    health: dict = {}
    epoch_cycles: list[str] = []
    legacy_calls: list[str] = []

    def forbidden(name):
        def fail(*_args, **_kwargs):
            legacy_calls.append(name)
            raise AssertionError(f"unrouted epoch manager accessed {name}")

        return fail

    namespace = _load_functions(
        ("management_loop",),
        {
            "safe_float": _safe_float,
            "time": _SingleCycleClock,
            "RUNTIME_DRAIN": drain_state,
            "position_mutation_lock": position_lock,
            "MANAGEMENT_SLEEP_SECONDS": 1,
            "FALCON_MODE": "PAPER",
            "FALCON_PAPER_EPOCH_CONFIGURED": True,
            "HEALTH": health,
            "get_positions": forbidden("get_positions"),
            "save_positions": forbidden("save_positions"),
        },
    )
    namespace["_falcon_manage_paper_epoch_cycle"] = lambda: (
        epoch_cycles.append("integrated")
        or health.update(
            {
                "falcon_paper_epoch_manager_ready": True,
                "falcon_paper_epoch_runtime_integration_ready": True,
                "falcon_paper_epoch_runtime_integration_status": (
                    "FALCON_PAPER_EPOCH_RUNTIME_INTEGRATED"
                ),
            }
        )
        or {"ok": True}
    )

    with pytest.raises(_StopLoop):
        namespace["management_loop"]()

    assert epoch_cycles == ["integrated"]
    assert legacy_calls == []
    assert health["falcon_paper_epoch_runtime_integration_ready"] is True
    assert health["falcon_paper_epoch_runtime_integration_status"] == (
        "FALCON_PAPER_EPOCH_RUNTIME_INTEGRATED"
    )
    assert health["falcon_paper_epoch_manager_ready"] is True
    assert drain_state.active_management_cycles() == 0
    assert position_lock.acquire(blocking=False)
    position_lock.release()
