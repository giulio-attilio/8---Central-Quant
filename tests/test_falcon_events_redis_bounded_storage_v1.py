from __future__ import annotations

import ast
import copy
import json
import threading
from datetime import datetime
from types import SimpleNamespace
from pathlib import Path

from redis_bandwidth import build_bounded_event_history_payload
from falcon_paper_epoch_registry import (
    falcon_paper_epoch_isolation_required,
    falcon_paper_epoch_modes_are_paper,
)


ROOT = Path(__file__).resolve().parents[1]
FALCON_PATH = ROOT / "bots" / "falcon.py"
FALCON_SOURCE = FALCON_PATH.read_text(encoding="utf-8")
FALCON_TREE = ast.parse(FALCON_SOURCE, filename=str(FALCON_PATH))

EVENT_FUNCTIONS = (
    "_is_falcon_paper_legacy_state_key",
    "_is_falcon_paper_global_summary_dedup_key",
    "redis_get_json",
    "redis_set_json",
    "_set_falcon_events_persist_health",
    "_falcon_events_exception_code",
    "_fail_falcon_events_persist",
    "_decode_falcon_events_value",
    "_build_falcon_events_payload",
    "_append_falcon_event_bounded",
    "_falcon_event_mode",
    "_falcon_event_declared_modes",
    "redis_list_append",
    "get_events",
    "read_falcon_paper_epoch_events",
    "get_signals",
    "get_trades",
    "_falcon_paper_epoch_history_rows",
    "falcon_project_manual_close_outcome",
    "record_event",
)


def _function(name: str) -> ast.FunctionDef:
    return next(
        node
        for node in FALCON_TREE.body
        if isinstance(node, ast.FunctionDef) and node.name == name
    )


def _load_functions(namespace: dict) -> None:
    module = ast.Module(
        body=[copy.deepcopy(_function(name)) for name in EVENT_FUNCTIONS],
        type_ignores=[],
    )
    ast.fix_missing_locations(module)
    exec(compile(module, str(FALCON_PATH), "exec"), namespace)


class FakeRedisBandwidth:
    def __init__(self, raw=None, *, get_error=None, set_error=None, set_result=True):
        self.raw = raw
        self.get_error = get_error
        self.set_error = set_error
        self.set_result = set_result
        self.get_calls = []
        self.set_calls = []

    def get(self, client, key, *, caller, no_cache=False):
        self.get_calls.append((client, key, caller))
        if self.get_error is not None:
            raise self.get_error
        return self.raw

    def set(self, client, key, value, *, caller, skip_unchanged=True, cache_ttl_seconds=None):
        self.set_calls.append((client, key, value, caller))
        if self.set_error is not None:
            raise self.set_error
        if self.set_result not in (None, False):
            self.raw = value
        return self.set_result


class FakeKeyedRedisBandwidth:
    """Offline key/value store that exercises namespaced GET/SET round-trips."""

    def __init__(self, values=None):
        self.values = dict(values or {})
        self.get_calls = []
        self.set_calls = []

    def get(self, client, key, *, caller, no_cache=False):
        self.get_calls.append((client, key, caller))
        return self.values.get(key)

    def set(self, client, key, value, *, caller, skip_unchanged=True, cache_ttl_seconds=None):
        self.set_calls.append((client, key, value, caller))
        self.values[key] = value
        return True


def _runtime(
    raw=None,
    *,
    max_count=5000,
    max_bytes=4 * 1024 * 1024,
    get_error=None,
    set_error=None,
    set_result=True,
):
    fake = FakeRedisBandwidth(
        raw, get_error=get_error, set_error=set_error, set_result=set_result
    )
    health = {
        "last_warning": None,
        "events_persist_status": "NOT_ATTEMPTED",
        "events_persist_last_at": None,
        "events_persist_count": 0,
        "events_persist_bytes": 0,
        "events_persist_trimmed_count": 0,
        "events_persist_last_error": None,
    }
    namespace = {
        "__name__": "central_bots.falcon_isolated_test",
        "datetime": datetime,
        "json": json,
        "redis": object(),
        "redis_lock": threading.Lock(),
        "events_redis_lock": threading.Lock(),
        "manual_close_outcome_projection_lock": threading.RLock(),
        "EVENTS_KEY": "falcon:events",
        "SIGNALS_KEY": "falcon:signals",
        "TRADES_KEY": "falcon:trades",
        "FALCON_PAPER_GLOBAL_EVENTS_KEY": "falcon:events",
        "FALCON_PAPER_EPOCH_CONFIGURED": False,
        "falcon_paper_epoch_isolation_required": falcon_paper_epoch_isolation_required,
        "FALCON_PAPER_EPOCH_CONTEXT": None,
        "FALCON_PAPER_EPOCH_EVENTS_KEY": None,
        "BOT_NAME": "Falcon",
        "cq_framework": None,
        "safe_float": lambda value, default=None: default if value is None else value,
        "falcon_log_super_history": lambda *args, **kwargs: None,
        "_FALCON_PAPER_EPOCH_LEGACY_STATE_KEYS": frozenset(
            {
                "falcon:positions",
                "falcon:signals",
                "falcon:trades",
                "falcon:events",
                "falcon:funnel",
                "falcon:last_scanned_candles_by_symbol",
                "falcon:cooldowns",
                "falcon:daily_summary_sent",
                "falcon:monthly_summary_sent",
                "falcon:management_alert_guard:v1",
                "falcon:central_only_reconcile:tombstones:v1",
            }
        ),
        "DAILY_SUMMARY_KEY": "falcon:daily_summary_sent",
        "MONTHLY_SUMMARY_KEY": "falcon:monthly_summary_sent",
        "FALCON_MODE": "PAPER",
        "falcon_paper_epoch_modes_are_paper": falcon_paper_epoch_modes_are_paper,
        "FALCON_EVENTS_MAX_COUNT": max_count,
        "FALCON_EVENTS_MAX_SERIALIZED_BYTES": max_bytes,
        "HEALTH": health,
        "json": json,
        "data_hora_sp_str": lambda: "20/08/2026 12:34",
        "bandwidth_build_bounded_event_history_payload": build_bounded_event_history_payload,
        "bandwidth_redis_get": fake.get,
        "bandwidth_redis_set": fake.set,
        "redis_lock": threading.Lock(),
        "redis_get_json": lambda _key, default, *, strict=False: list(default) if isinstance(default, list) else default,
        "redis_set_json": lambda _key, _value: True,
    }
    namespace["load_configured_active_falcon_paper_epoch_context"] = (
        lambda: namespace["FALCON_PAPER_EPOCH_CONTEXT"]
    )
    _load_functions(namespace)
    return namespace, fake


def _decoded(fake: FakeRedisBandwidth):
    return json.loads(fake.raw)


def test_four_mib_budget_fits_worst_case_upstash_json_command_envelope():
    budget = 4 * 1024 * 1024
    request_body = json.dumps(
        ["SET", "falcon:events", "\\" * budget],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    assert "FALCON_EVENTS_MAX_SERIALIZED_BYTES = 4 * 1024 * 1024" in FALCON_SOURCE
    assert len(request_body) < 10_485_760


def test_byte_limit_removes_oldest_and_always_keeps_new_fitting_event():
    events = [
        {"id": "oldest", "blob": "a" * 60},
        {"id": "middle", "blob": "b" * 60},
        {"id": "newest", "blob": "c" * 60},
    ]
    expected = events[1:]
    budget = len(json.dumps(expected, ensure_ascii=False).encode("utf-8"))
    namespace, fake = _runtime(json.dumps(events[:2]), max_bytes=budget)

    assert namespace["redis_list_append"]("falcon:events", events[2]) is True
    assert _decoded(fake) == expected
    assert len(fake.raw.encode("utf-8")) <= budget
    assert namespace["HEALTH"]["events_persist_status"] == "TRIMMED_BY_BYTES"


def test_count_limit_keeps_new_event_and_newest_contiguous_tail():
    original = [{"id": index} for index in range(3)]
    namespace, fake = _runtime(json.dumps(original), max_count=3, max_bytes=4096)

    assert namespace["redis_list_append"]("falcon:events", {"id": 3}) is True
    assert _decoded(fake) == [{"id": 1}, {"id": 2}, {"id": 3}]
    assert namespace["HEALTH"]["events_persist_status"] == "TRIMMED_BY_COUNT"


def test_single_event_over_budget_is_fail_open_and_preserves_remote_history():
    raw = json.dumps([{"id": "preserved"}])
    namespace, fake = _runtime(raw, max_bytes=128)

    assert namespace["redis_list_append"](
        "falcon:events",
        {"id": "huge", "blob": "x" * 300},
    ) is False
    assert fake.raw == raw
    assert fake.set_calls == []
    assert namespace["HEALTH"]["events_persist_status"] == "EVENT_TOO_LARGE"


def test_corrupt_or_wrong_type_remote_history_is_never_replaced():
    for raw in ("{not-json", '{"id":"object"}', '"string"'):
        namespace, fake = _runtime(raw)
        assert namespace["redis_list_append"]("falcon:events", {"id": "new"}) is False
        assert fake.raw == raw
        assert fake.set_calls == []
        assert namespace["HEALTH"]["events_persist_status"] == "PARSE_FAILED"


def test_get_and_set_failures_preserve_remote_history():
    namespace, fake = _runtime("[]", get_error=RuntimeError("offline"))
    assert namespace["redis_list_append"]("falcon:events", {"id": "new"}) is False
    assert fake.set_calls == []
    assert namespace["HEALTH"]["events_persist_status"] == "GET_FAILED"

    raw = json.dumps([{"id": "preserved"}])
    namespace, fake = _runtime(
        raw,
        set_error=RuntimeError("ERR max request size exceeded; payload omitted"),
    )
    assert namespace["redis_list_append"]("falcon:events", {"id": "new"}) is False
    assert fake.raw == raw
    assert namespace["HEALTH"]["events_persist_status"] == "SET_FAILED"
    assert namespace["HEALTH"]["events_persist_last_error"] == "RuntimeError:MAX_REQUEST_SIZE_EXCEEDED"


def test_unacknowledged_set_result_fails_closed_and_preserves_remote_history():
    for set_result in (None, False):
        raw = json.dumps([{"id": "preserved"}])
        namespace, fake = _runtime(raw, set_result=set_result)

        assert namespace["redis_list_append"](
            "falcon:events", {"id": "new"}
        ) is False
        assert fake.raw == raw
        assert len(fake.set_calls) == 1
        assert namespace["HEALTH"]["events_persist_status"] == "SET_FAILED"
        assert namespace["HEALTH"]["events_persist_last_error"] == (
            "SET_NOT_ACKNOWLEDGED"
        )


def test_other_falcon_histories_keep_generic_count_bounded_path():
    persisted = []
    namespace, fake = _runtime("[]")
    namespace["redis_get_json"] = lambda _key, _default: [{"id": 1}, {"id": 2}]
    namespace["redis_set_json"] = lambda key, value: persisted.append((key, value)) or True

    assert namespace["redis_list_append"]("falcon:signals", {"id": 3}, max_len=2) is True
    assert fake.get_calls == []
    assert fake.set_calls == []
    assert persisted == [("falcon:signals", [{"id": 2}, {"id": 3}])]


def test_staging_after_startup_blocks_legacy_redis_and_paper_events(tmp_path, monkeypatch):
    monkeypatch.setenv("CENTRAL_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("CENTRAL_FALCON_PAPER_EPOCH_ID", raising=False)
    monkeypatch.delenv("CENTRAL_FALCON_PAPER_EPOCH_SOURCE_COMMIT", raising=False)
    namespace, fake = _runtime("[]")
    assert not falcon_paper_epoch_isolation_required()
    (tmp_path / "paper_epochs").mkdir()
    assert namespace["redis_get_json"]("falcon:positions", None) is None
    assert namespace["redis_set_json"]("falcon:trades", []) is False
    assert namespace["_append_falcon_event_bounded"]({"execution_mode": "PAPER"}) is False
    assert namespace["record_event"]("SIGNAL", {"execution_mode": "PAPER"}) is None
    assert fake.get_calls == []
    assert fake.set_calls == []


def test_epoch_config_routes_paper_events_to_epoch_and_live_events_global():
    namespace, fake = _runtime("[]")
    appended = []
    namespace.update(
        {
            "FALCON_PAPER_EPOCH_CONFIGURED": True,
            "FALCON_PAPER_EPOCH_CONTEXT": SimpleNamespace(epoch_id="e1"),
            "FALCON_PAPER_EPOCH_EVENTS_KEY": "falcon:paper_epochs:e1:events",
            # The live module keeps EVENTS_KEY pointed at the shared legacy
            # key; PAPER epoch routing must use the explicit epoch key.
            "EVENTS_KEY": "falcon:events",
            "_append_falcon_event_bounded": lambda item, *, key=None: appended.append((key, item)) or True,
        }
    )

    assert namespace["redis_list_append"](
        "falcon:events",
        {"id": "paper", "execution_mode": "PAPER", "paper_epoch_id": "e1"},
    ) is True
    assert namespace["redis_list_append"](
        "falcon:events", {"id": "live", "execution_mode": "LIVE"}
    ) is True
    assert appended == [
        (
            "falcon:paper_epochs:e1:events",
            {"id": "paper", "execution_mode": "PAPER", "paper_epoch_id": "e1"},
        ),
        ("falcon:events", {"id": "live", "execution_mode": "LIVE"}),
    ]
    assert fake.get_calls == []
    assert fake.set_calls == []


def test_epoch_pair_is_readable_but_cannot_be_appended_independently():
    legacy_events = [
        {"id": "legacy-paper", "execution_mode": "PAPER", "paper_epoch_id": "old"},
        {"id": "legacy-live", "execution_mode": "LIVE"},
    ]
    namespace, _unused = _runtime("[]")
    store = FakeKeyedRedisBandwidth(
        {"falcon:events": json.dumps(legacy_events, separators=(",", ":"))}
    )
    epoch_id = "epoch-roundtrip"
    signal_key = f"falcon:paper_epochs:{epoch_id}:signals"
    event_key = f"falcon:paper_epochs:{epoch_id}:events"
    namespace.update(
        {
            "FALCON_PAPER_EPOCH_CONFIGURED": True,
            "FALCON_PAPER_EPOCH_CONTEXT": SimpleNamespace(epoch_id=epoch_id),
            "FALCON_PAPER_GLOBAL_EVENTS_KEY": "falcon:events",
            "EVENTS_KEY": "falcon:events",
            "SIGNALS_KEY": signal_key,
            "TRADES_KEY": f"falcon:paper_epochs:{epoch_id}:trades",
            "FALCON_PAPER_EPOCH_EVENTS_KEY": event_key,
            "bandwidth_redis_get": store.get,
            "bandwidth_redis_set": store.set,
        }
    )

    signal = {
        "signal_id": "signal-roundtrip",
        "execution_mode": "PAPER",
        "paper_epoch_id": epoch_id,
    }
    assert namespace["redis_list_append"](signal_key, signal) is False
    assert namespace["redis_set_json"](signal_key, [signal]) is False
    store.values[signal_key] = json.dumps([signal], ensure_ascii=False)
    assert namespace["get_signals"]() == [signal]

    event = {
        "id": "event-roundtrip",
        "execution_mode": "PAPER",
        "paper_epoch_id": epoch_id,
    }
    assert namespace["redis_list_append"]("falcon:events", event) is False
    assert namespace["redis_list_append"](event_key, event) is False
    assert namespace["redis_set_json"](event_key, [event]) is False
    store.values[event_key] = json.dumps([event], ensure_ascii=False)
    assert namespace["get_events"]() == [legacy_events[1], event]

    writes = [call[1] for call in store.set_calls]
    assert not writes
    assert store.values[signal_key] == json.dumps([signal], ensure_ascii=False)
    assert store.values[event_key] == json.dumps([event], ensure_ascii=False)
    assert store.values["falcon:events"] == json.dumps(
        legacy_events, separators=(",", ":")
    )


def test_epoch_config_blocks_paper_events_when_authority_is_invalid():
    namespace, fake = _runtime("[]")
    appended = []
    namespace.update(
        {
            "FALCON_PAPER_EPOCH_CONFIGURED": True,
            "FALCON_PAPER_EPOCH_CONTEXT": None,
            "FALCON_PAPER_EPOCH_EVENTS_KEY": None,
            "_append_falcon_event_bounded": lambda item, *, key=None: appended.append((key, item)) or True,
        }
    )

    assert namespace["redis_list_append"](
        "falcon:events", {"id": "paper", "execution_mode": "PAPER"}
    ) is False
    assert namespace["HEALTH"]["falcon_paper_epoch_routing_status"] == (
        "FALCON_PAPER_EPOCH_CONFIGURATION_INVALID"
    )
    assert appended == []
    assert fake.get_calls == []
    assert fake.set_calls == []


def test_invalid_epoch_blocks_suffixed_daily_and_monthly_legacy_keys():
    namespace, fake = _runtime("false")
    namespace.update(
        {
            "FALCON_PAPER_EPOCH_CONFIGURED": True,
            "FALCON_PAPER_EPOCH_CONTEXT": None,
        }
    )

    for key in (
        "falcon:daily_summary_sent:2026-12-08",
        "falcon:monthly_summary_sent:12/2026",
    ):
        assert namespace["redis_get_json"](key, False) is False
        assert namespace["redis_set_json"](key, True) is False

    assert namespace["HEALTH"]["falcon_paper_epoch_routing_status"] == (
        "FALCON_PAPER_EPOCH_CONFIGURATION_INVALID"
    )
    assert fake.get_calls == []
    assert fake.set_calls == []


def test_invalid_epoch_still_allows_read_only_global_event_quarantine():
    namespace, fake = _runtime(
        json.dumps(
            [
                {"id": "legacy-paper", "execution_mode": "PAPER"},
                {"id": "legacy-live", "execution_mode": "LIVE"},
                {"id": "legacy-unknown-mode"},
            ]
        )
    )
    namespace.update(
        {
            "FALCON_PAPER_EPOCH_CONFIGURED": True,
            "FALCON_PAPER_EPOCH_CONTEXT": None,
        }
    )

    assert namespace["redis_get_json"]("falcon:events", []) == [
        {"id": "legacy-live", "execution_mode": "LIVE"}
    ]
    assert len(fake.get_calls) == 1
    assert fake.set_calls == []


def test_epoch_config_blocks_paper_events_when_epoch_event_key_is_missing_or_global():
    for epoch_key in (None, "falcon:events", "falcon:paper_epochs:e1:signals"):
        namespace, fake = _runtime("[]")
        appended = []
        namespace.update(
            {
                "FALCON_PAPER_EPOCH_CONFIGURED": True,
                "FALCON_PAPER_EPOCH_CONTEXT": SimpleNamespace(epoch_id="e1"),
                "FALCON_PAPER_EPOCH_EVENTS_KEY": epoch_key,
                "_append_falcon_event_bounded": lambda item, *, key=None: appended.append((key, item)) or True,
            }
        )

        assert namespace["redis_list_append"](
            "falcon:events",
            {"id": "paper", "execution_mode": "PAPER", "paper_epoch_id": "e1"},
        ) is False
        assert namespace["HEALTH"]["falcon_paper_epoch_routing_status"] == (
            "FALCON_PAPER_EPOCH_CONFIGURATION_INVALID"
        )
        assert appended == []
        assert fake.get_calls == []
        assert fake.set_calls == []


def test_get_events_quarantines_legacy_paper_and_unknown_mode_rows():
    namespace, _fake = _runtime("[]")
    namespace.update(
        {
            "FALCON_PAPER_EPOCH_CONFIGURED": True,
            "FALCON_PAPER_EPOCH_CONTEXT": SimpleNamespace(epoch_id="e1"),
            "FALCON_PAPER_EPOCH_EVENTS_KEY": "falcon:paper_epochs:e1:events",
        }
    )
    history = {
        "falcon:events": [
            {"id": "old-paper", "execution_mode": "PAPER"},
            {"id": "live", "execution_mode": "LIVE"},
            {"id": "unknown-mode"},
        ],
        "falcon:paper_epochs:e1:events": [
            {"id": "epoch-paper", "execution_mode": "PAPER", "paper_epoch_id": "e1"},
            {"id": "wrong-epoch", "execution_mode": "PAPER", "paper_epoch_id": "e2"},
            {"id": "missing-epoch", "execution_mode": "PAPER"},
        ],
    }
    namespace["redis_get_json"] = lambda key, default, **_kwargs: history.get(key, default)

    assert namespace["get_events"]() == [
        {"id": "live", "execution_mode": "LIVE"}
    ]
    assert namespace["HEALTH"]["falcon_paper_epoch_routing_status"] == (
        "FALCON_PAPER_EPOCH_EVENT_IDENTITY_INVALID"
    )


def test_epoch_event_read_needs_current_authority_before_and_after_redis():
    namespace, fake = _runtime("[]")
    original = SimpleNamespace(epoch_id="epoch-1", signal_candle_cutoff_ms=100)
    namespace.update(
        FALCON_PAPER_EPOCH_CONFIGURED=True,
        FALCON_PAPER_EPOCH_CONTEXT=original,
        FALCON_PAPER_EPOCH_EVENTS_KEY="falcon:paper_epochs:epoch-1:events",
    )
    read = namespace["read_falcon_paper_epoch_events"]
    invalid = ("FALCON_PAPER_EPOCH_CONFIGURATION_INVALID", None)

    def conflict():
        raise ValueError("FALCON_PAPER_EPOCH_OTHER_ACTIVE_EPOCH_EXISTS")

    namespace["load_configured_active_falcon_paper_epoch_context"] = conflict
    assert read() == invalid
    namespace["load_configured_active_falcon_paper_epoch_context"] = lambda: None
    assert read() == invalid
    assert not fake.get_calls
    changed = SimpleNamespace(epoch_id="epoch-1", signal_candle_cutoff_ms=101)
    contexts = iter((original, changed))
    namespace["load_configured_active_falcon_paper_epoch_context"] = lambda: next(contexts)
    assert read() == invalid
    assert len(fake.get_calls) == 1 and not fake.set_calls


def test_epoch_event_read_failure_is_not_reported_as_empty_history():
    namespace, _fake = _runtime("[]")
    namespace.update(
        {
            "FALCON_PAPER_EPOCH_CONFIGURED": True,
            "FALCON_PAPER_EPOCH_CONTEXT": SimpleNamespace(epoch_id="e1"),
            "FALCON_PAPER_EPOCH_EVENTS_KEY": "falcon:paper_epochs:e1:events",
        }
    )

    def read_event_key(key, default, *, strict=False):
        if key == "falcon:paper_epochs:e1:events":
            assert strict is True
            raise RuntimeError("synthetic redis outage")
        return list(default) if isinstance(default, list) else default

    namespace["redis_get_json"] = read_event_key

    assert namespace["get_events"]() == []
    assert namespace["HEALTH"]["falcon_paper_epoch_routing_status"] == (
        "FALCON_PAPER_EPOCH_EVENT_READ_FAILED"
    )

def test_epoch_event_writer_rejects_wrong_or_missing_epoch_identity():
    namespace, fake = _runtime("[]")
    appended = []
    namespace.update(
        {
            "FALCON_PAPER_EPOCH_CONFIGURED": True,
            "FALCON_PAPER_EPOCH_CONTEXT": SimpleNamespace(epoch_id="e1"),
            "FALCON_PAPER_EPOCH_EVENTS_KEY": "falcon:paper_epochs:e1:events",
            "_append_falcon_event_bounded": lambda item, *, key=None: appended.append((key, item)) or True,
        }
    )

    for epoch_id in (None, "e2"):
        event = {"id": "invalid", "execution_mode": "PAPER"}
        if epoch_id is not None:
            event["paper_epoch_id"] = epoch_id
        assert namespace["redis_list_append"]("falcon:events", event) is False

    assert appended == []
    assert fake.get_calls == []
    assert namespace["HEALTH"]["falcon_paper_epoch_routing_status"] == (
        "FALCON_PAPER_EPOCH_EVENT_IDENTITY_INVALID"
    )

def test_record_event_stamps_active_epoch_and_blocks_conflicting_epoch_id():
    namespace, _fake = _runtime("[]")
    captured = []
    namespace.update(
        {
            "FALCON_PAPER_EPOCH_CONFIGURED": True,
            "FALCON_PAPER_EPOCH_CONTEXT": SimpleNamespace(epoch_id="e1"),
            "FALCON_PAPER_EPOCH_EVENTS_KEY": "falcon:paper_epochs:e1:events",
            "redis_list_append": lambda key, event: captured.append((key, event)) or True,
        }
    )

    event = namespace["record_event"](
        "SIGNAL",
        {"execution_mode": "PAPER"},
        {"execution_mode": "LIVE"},
    )
    assert event["paper_epoch_id"] == "e1"
    assert event["execution_mode"] == "PAPER"
    assert captured == [("falcon:events", event)]

    mismatched = namespace["record_event"](
        "SIGNAL",
        {"execution_mode": "PAPER"},
        {"paper_epoch_id": "e2"},
    )
    assert mismatched is None
    assert len(captured) == 1
    assert namespace["HEALTH"]["falcon_paper_epoch_routing_status"] == (
        "FALCON_PAPER_EPOCH_EVENT_IDENTITY_INVALID"
    )


def test_record_event_rejects_missing_epoch_context_fail_closed():
    namespace, _fake = _runtime("[]")
    captured = []
    namespace.update(
        {
            "FALCON_PAPER_EPOCH_CONFIGURED": True,
            "FALCON_PAPER_EPOCH_CONTEXT": None,
            "FALCON_PAPER_EPOCH_EVENTS_KEY": None,
            "redis_list_append": lambda key, event: captured.append((key, event)) or True,
        }
    )

    result = namespace["record_event"](
        "SIGNAL",
        {"execution_mode": "PAPER"},
    )

    assert result is None
    assert captured == []
    assert namespace["HEALTH"]["falcon_paper_epoch_routing_status"] == (
        "FALCON_PAPER_EPOCH_CONFIGURATION_INVALID"
    )


def test_epoch_history_readers_quarantine_rows_without_exact_identity():
    namespace, _fake = _runtime("[]")
    namespace.update(
        {
            "FALCON_PAPER_EPOCH_CONFIGURED": True,
            "FALCON_PAPER_EPOCH_CONTEXT": SimpleNamespace(epoch_id="e1"),
            "SIGNALS_KEY": "falcon:paper_epochs:e1:signals",
            "TRADES_KEY": "falcon:paper_epochs:e1:trades",
        }
    )
    history = {
        "falcon:paper_epochs:e1:signals": [
            {"id": "valid", "execution_mode": "PAPER", "paper_epoch_id": "e1"},
            {"id": "wrong", "execution_mode": "PAPER", "paper_epoch_id": "e2"},
        ],
        "falcon:paper_epochs:e1:trades": [
            {"id": "valid", "mode": "PAPER", "paper_epoch_id": "e1"},
            {"id": "legacy", "status": "CLOSED"},
        ],
    }
    namespace["redis_get_json"] = lambda key, default: history.get(key, default)

    assert namespace["get_signals"]() == []
    assert namespace["HEALTH"]["falcon_paper_epoch_routing_status"] == (
        "FALCON_PAPER_EPOCH_EVENT_IDENTITY_INVALID"
    )
    assert namespace["get_trades"]() == []


def test_epoch_event_and_history_readers_reject_conflicting_declared_modes():
    namespace, _fake = _runtime("[]")
    namespace.update(
        {
            "FALCON_PAPER_EPOCH_CONFIGURED": True,
            "FALCON_PAPER_EPOCH_CONTEXT": SimpleNamespace(epoch_id="e1"),
            "FALCON_PAPER_EPOCH_EVENTS_KEY": "falcon:paper_epochs:e1:events",
            "SIGNALS_KEY": "falcon:paper_epochs:e1:signals",
            "TRADES_KEY": "falcon:paper_epochs:e1:trades",
        }
    )
    conflicting = {
        "id": "conflict",
        "execution_mode": "PAPER",
        "registry_mode": "REAL",
        "paper_epoch_id": "e1",
    }
    namespace["redis_get_json"] = lambda key, default, **_kwargs: {
        "falcon:paper_epochs:e1:events": [conflicting],
        "falcon:paper_epochs:e1:signals": [conflicting],
        "falcon:paper_epochs:e1:trades": [conflicting],
    }.get(key, list(default) if isinstance(default, list) else default)

    assert namespace["get_events"]() == []
    assert namespace["get_signals"]() == []
    assert namespace["get_trades"]() == []
    assert namespace["HEALTH"]["falcon_paper_epoch_routing_status"] == (
        "FALCON_PAPER_EPOCH_EVENT_IDENTITY_INVALID"
    )


def test_epoch_event_writer_rejects_conflicting_mode_before_routing():
    namespace, _fake = _runtime("[]")
    appended = []
    namespace.update(
        {
            "FALCON_PAPER_EPOCH_CONFIGURED": True,
            "FALCON_PAPER_EPOCH_CONTEXT": SimpleNamespace(epoch_id="e1"),
            "FALCON_PAPER_EPOCH_EVENTS_KEY": "falcon:paper_epochs:e1:events",
            "_append_falcon_event_bounded": lambda item, *, key=None: appended.append((key, item)) or True,
        }
    )

    event = {
        "id": "conflicting-write",
        "execution_mode": "LIVE",
        "mode": "PAPER",
        "paper_epoch_id": "e1",
    }
    assert namespace["redis_list_append"]("falcon:events", event) is False
    assert appended == []
    assert namespace["HEALTH"]["falcon_paper_epoch_routing_status"] == (
        "FALCON_PAPER_EPOCH_EVENT_IDENTITY_INVALID"
    )


def test_epoch_history_writer_rejects_missing_or_mismatched_identity():
    namespace, fake = _runtime("[]")
    namespace.update(
        {
            "FALCON_PAPER_EPOCH_CONFIGURED": True,
            "FALCON_PAPER_EPOCH_CONTEXT": SimpleNamespace(epoch_id="e1"),
            "SIGNALS_KEY": "falcon:paper_epochs:e1:signals",
            "TRADES_KEY": "falcon:paper_epochs:e1:trades",
            "redis_get_json": lambda _key, default, **_kwargs: list(default),
        }
    )

    assert namespace["redis_list_append"](
        namespace["SIGNALS_KEY"],
        {"execution_mode": "PAPER", "paper_epoch_id": "e2"},
    ) is False
    assert namespace["redis_list_append"](
        namespace["TRADES_KEY"],
        {"execution_mode": "PAPER"},
    ) is False
    assert namespace["redis_set_json"](
        namespace["TRADES_KEY"],
        [{"execution_mode": "PAPER", "paper_epoch_id": "e2"}],
    ) is False
    assert fake.set_calls == []


def test_epoch_history_writer_accepts_only_current_paper_epoch():
    namespace, fake = _runtime("[]")
    namespace.update(
        {
            "FALCON_PAPER_EPOCH_CONFIGURED": True,
            "FALCON_PAPER_EPOCH_CONTEXT": SimpleNamespace(epoch_id="e1"),
            "SIGNALS_KEY": "falcon:paper_epochs:e1:signals",
            "TRADES_KEY": "falcon:paper_epochs:e1:trades",
            "redis_get_json": lambda _key, default, **_kwargs: list(default),
        }
    )
    signal = {"execution_mode": "PAPER", "paper_epoch_id": "e1"}

    assert namespace["redis_list_append"](namespace["SIGNALS_KEY"], signal) is False
    assert not fake.set_calls
    assert namespace["redis_list_append"](namespace["TRADES_KEY"], signal) is True
    assert json.loads(fake.raw) == [signal]


def test_epoch_history_append_does_not_overwrite_after_read_failure():
    namespace, fake = _runtime("[]")
    namespace.update(
        {
            "FALCON_PAPER_EPOCH_CONFIGURED": True,
            "FALCON_PAPER_EPOCH_CONTEXT": SimpleNamespace(epoch_id="e1"),
            "SIGNALS_KEY": "falcon:paper_epochs:e1:signals",
            "TRADES_KEY": "falcon:paper_epochs:e1:trades",
            "redis_get_json": lambda _key, _default, *, strict=False: (
                (_ for _ in ()).throw(RuntimeError("read failed"))
                if strict
                else []
            ),
        }
    )

    assert namespace["redis_list_append"](
        namespace["TRADES_KEY"],
        {"execution_mode": "PAPER", "paper_epoch_id": "e1"},
    ) is False
    assert fake.set_calls == []
    assert namespace["HEALTH"]["falcon_paper_epoch_routing_status"] == (
        "FALCON_PAPER_EPOCH_HISTORY_READ_FAILED"
    )


def _history_runtime(raw, **kwargs):
    namespace, store = _runtime(raw, **kwargs)
    namespace.update(
        FALCON_PAPER_EPOCH_CONFIGURED=True,
        FALCON_PAPER_EPOCH_CONTEXT=SimpleNamespace(epoch_id="e1"),
        SIGNALS_KEY="falcon:paper_epochs:e1:signals",
        TRADES_KEY="falcon:paper_epochs:e1:trades",
        FALCON_PAPER_EPOCH_EVENTS_KEY="falcon:paper_epochs:e1:events",
    )
    return namespace, store


def test_epoch_audit_reads_only_its_key_and_keeps_request_scoped_failure():
    row = {"execution_mode": "PAPER", "paper_epoch_id": "e1"}
    ns, store = _history_runtime(json.dumps([row]))
    reader = ns["read_falcon_paper_epoch_events"]
    assert reader() == ("CONFIGURED", [row])
    assert [call[1] for call in store.get_calls] == ["falcon:paper_epochs:e1:events"]
    store.get_error = RuntimeError("synthetic read failure")
    failure = reader()
    ns["HEALTH"]["falcon_paper_epoch_routing_status"] = "CONFIGURED"
    assert failure == ("FALCON_PAPER_EPOCH_EVENT_READ_FAILED", None)
    ns["FALCON_PAPER_EPOCH_EVENTS_KEY"] = ns["SIGNALS_KEY"]
    assert reader() == ("FALCON_PAPER_EPOCH_CONFIGURATION_INVALID", None)
    assert len(store.get_calls) == 2 and not store.set_calls


def test_epoch_events_reject_foreign_history_instead_of_trimming_it_away():
    for foreign in (
        {"paper_epoch_id": "e2", "execution_mode": "PAPER"},
        {"paper_epoch_id": "e1", "execution_mode": "LIVE"},
        {"paper_epoch_id": "e1", "execution_mode": "PAPER", "mode": "LIVE"},
    ):
        raw = json.dumps([foreign])
        ns, store = _history_runtime(raw, max_count=1)
        row = {"execution_mode": "PAPER", "paper_epoch_id": "e1"}
        assert ns["redis_list_append"]("falcon:events", row) is False
        assert store.raw == raw and not store.set_calls


def test_epoch_history_never_replaces_non_list_payload():
    for raw in ('{}', 'null', 'false', '"string"'):
        ns, store = _history_runtime(raw)
        for key in ("SIGNALS_KEY", "TRADES_KEY"):
            assert ns["redis_list_append"](
                ns[key], {"execution_mode": "PAPER", "paper_epoch_id": "e1"}
            ) is False
        assert store.raw == raw and not store.set_calls


def test_epoch_history_requires_acknowledged_fresh_write():
    for result in (False, None):
        ns, store = _history_runtime("[]", set_result=result)
        row = {"execution_mode": "PAPER", "paper_epoch_id": "e1"}
        assert ns["redis_list_append"](ns["TRADES_KEY"], row) is False
        assert len(store.set_calls) == 1 and store.raw == "[]"
        assert ns["HEALTH"]["falcon_paper_epoch_routing_status"] == (
            "FALCON_PAPER_EPOCH_HISTORY_WRITE_UNCONFIRMED"
        )


def test_epoch_history_append_bypasses_cached_reads_and_skipped_writes_under_lock():
    ns, _store = _history_runtime("[]")
    observed = []

    def _get(client, key, *, caller, no_cache=False):
        observed.append(("GET", no_cache, lock.locked()))
        return "[]"

    def _set(client, key, value, *, caller, skip_unchanged=True, cache_ttl_seconds=None):
        assert cache_ttl_seconds == 0
        observed.append(("SET", skip_unchanged, lock.locked()))
        return True

    lock = threading.Lock()
    ns.update(
        manual_close_outcome_projection_lock=lock,
        bandwidth_redis_get=_get,
        bandwidth_redis_set=_set,
    )
    row = {"execution_mode": "PAPER", "paper_epoch_id": "e1"}
    assert ns["redis_list_append"](ns["TRADES_KEY"], row) is True
    assert observed == [("GET", True, True), ("SET", False, True)]
    assert not lock.locked()


def test_epoch_projection_rejects_foreign_duplicate_and_failed_read():
    outcome = {
        "bot": "FALCON", "outcome_id": "o1", "lifecycle_id": "l1",
        "close_event_id": "c1", "execution_mode": "PAPER", "paper_epoch_id": "e1",
    }
    foreign = dict(outcome, paper_epoch_id="old")
    for raw in (json.dumps([foreign]), "null", "not-json"):
        ns, store = _history_runtime(raw)
        for _ in range(2):
            result = ns["falcon_project_manual_close_outcome"](outcome)
            assert result["ok"] is False and result["projection_pending"] is True
        assert not store.set_calls and store.raw == raw
    ns, store = _history_runtime("[]")
    assert ns["falcon_project_manual_close_outcome"](dict(outcome, mode="LIVE"))["ok"] is False
    assert not store.set_calls
    assert ns["falcon_project_manual_close_outcome"](outcome)["status"] == "PROJECTED"
    assert ns["falcon_project_manual_close_outcome"](outcome)["status"] == "ALREADY_PROJECTED"
    assert len(store.set_calls) == 1


def test_valid_epoch_blocks_direct_legacy_state_reads_and_writes():
    namespace, fake = _runtime(
        json.dumps(
            [
                {"id": "legacy-paper", "execution_mode": "PAPER"},
                {"id": "legacy-live", "execution_mode": "LIVE"},
                {"id": "legacy-unknown-mode"},
            ]
        )
    )
    namespace.update(
        {
            "FALCON_PAPER_EPOCH_CONFIGURED": True,
            "FALCON_PAPER_EPOCH_CONTEXT": SimpleNamespace(epoch_id="e1"),
        }
    )

    try:
        namespace["redis_get_json"]("falcon:positions", {}, strict=True)
    except RuntimeError as exc:
        assert str(exc) == "FALCON_PAPER_EPOCH_LEGACY_STATE_READ_BLOCKED"
    else:
        raise AssertionError("legacy positions read must fail closed")

    events_raw = fake.raw
    fake.raw = None
    assert namespace["redis_get_json"]("falcon:daily_summary_sent:2026-12-10", False) is False
    fake.raw = events_raw
    assert namespace["redis_get_json"]("falcon:events", []) == [
        {"id": "legacy-live", "execution_mode": "LIVE"}
    ]
    assert namespace["redis_set_json"]("falcon:positions", []) is False
    assert namespace["redis_set_json"]("falcon:monthly_summary_sent:12/2026", True) is True
    assert namespace["redis_set_json"]("falcon:monthly_summary_sent:12/2026:invalid", True) is False
    assert namespace["redis_set_json"]("falcon:events", []) is False
    assert namespace["redis_list_append"](
        "falcon:signals",
        {"execution_mode": "PAPER", "paper_epoch_id": "e1"},
    ) is False
    assert namespace["_append_falcon_event_bounded"](
        {"execution_mode": "PAPER", "paper_epoch_id": "e1"},
        key="falcon:events",
    ) is False

    assert [call[1] for call in fake.get_calls] == [
        "falcon:daily_summary_sent:2026-12-10",
        "falcon:events",
    ]
    assert [call[1] for call in fake.set_calls] == ["falcon:monthly_summary_sent:12/2026"]
    assert namespace["HEALTH"]["falcon_paper_epoch_routing_status"] == (
        "FALCON_PAPER_EPOCH_GLOBAL_PAPER_EVENT_WRITE_BLOCKED"
    )


def test_manual_close_projection_requires_active_epoch_identity():
    namespace, _fake = _runtime("[]")
    namespace.update(
        {
            "FALCON_PAPER_EPOCH_CONFIGURED": True,
            "FALCON_PAPER_EPOCH_CONTEXT": SimpleNamespace(epoch_id="e1"),
        }
    )
    outcome = {
        "bot": "FALCON",
        "outcome_id": "outcome-1",
        "lifecycle_id": "lifecycle-1",
        "close_event_id": "close-1",
        "execution_mode": "PAPER",
    }

    assert namespace["falcon_project_manual_close_outcome"](outcome)["status"] == (
        "FALCON_PAPER_EPOCH_OUTCOME_IDENTITY_REQUIRED"
    )
    outcome["paper_epoch_id"] = "e2"
    assert namespace["falcon_project_manual_close_outcome"](outcome)["status"] == (
        "FALCON_PAPER_EPOCH_OUTCOME_IDENTITY_REQUIRED"
    )
    assert namespace["HEALTH"]["falcon_paper_epoch_routing_status"] == (
        "FALCON_PAPER_EPOCH_EVENT_IDENTITY_INVALID"
    )


def test_lock_order_has_no_redis_to_events_inversion():
    event_lock_callers = {
        "_append_falcon_event_bounded",
        "_append_epoch_denial",
        "_recover_epoch_redis_suffix",
        "redis_list_append",
        "record_event",
    }
    for node in ast.walk(FALCON_TREE):
        if not isinstance(node, ast.With):
            continue
        lock_names = {
            child.id
            for item in node.items
            for child in ast.walk(item.context_expr)
            if isinstance(child, ast.Name)
        }
        if "redis_lock" not in lock_names:
            continue
        nested_names = {
            child.id
            for child in ast.walk(node)
            if isinstance(child, ast.Name)
        }
        nested_calls = {
            child.func.id
            for child in ast.walk(node)
            if isinstance(child, ast.Call) and isinstance(child.func, ast.Name)
        }
        assert "events_redis_lock" not in nested_names
        assert event_lock_callers.isdisjoint(nested_calls)
