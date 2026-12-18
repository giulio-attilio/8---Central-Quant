from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import pytest

import paper_state_storage
from falcon_signal_identity import (
    FALCON_SIGNAL_IDENTITY_VERSION,
    attach_falcon_signal_identity,
    falcon_signal_identity_receipt,
)


ROOT = Path(__file__).resolve().parents[1]
FALCON_SOURCE = ROOT / "bots" / "falcon.py"


def _function(name: str, globals_dict: dict, definition_index: int = -1):
    """Load one function without importing Falcon or starting its runtime."""
    tree = ast.parse(FALCON_SOURCE.read_text(encoding="utf-8"))
    definitions = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == name]
    assert definitions, name
    module = ast.Module(body=[definitions[definition_index]], type_ignores=[])
    namespace = dict(globals_dict)
    exec(compile(module, str(FALCON_SOURCE), "exec"), namespace)
    return namespace[name]


def _safe_float(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


class _RegistryProbe:
    def __init__(self):
        self.updates = []
        self.opens = []

    def load_registry_read_only(self):
        return {
            "open_trades": {
                str(index): dict(row) for index, row in enumerate(self.opens)
            }
        }

    def register_open_trade(self, **payload):
        self.opens.append(payload)
        return {"ok": True, "action": "OPEN_REGISTERED", "trade_id": "FALCON:FALCON15:SOLUSDT:SHORT"}

    def update_trade(self, trade_id, **updates):
        self.updates.append((trade_id, updates))
        return {"ok": True, "action": "TRADE_UPDATED", "trade_id": trade_id}

    def close_trade(self, **updates):
        self.updates.append((updates.get("trade_id"), updates))
        return {"ok": True, "action": "TRADE_CLOSED", "trade_id": updates.get("trade_id")}

    @staticmethod
    def make_trade_id(*_args):
        return "FALCON:FALCON15:SOLUSDT:SHORT"


def test_live_order_projection_preserves_complete_factual_stop_without_importing_runtime():
    health = {}
    project = _function(
        "falcon_sync_live_order_state",
        {
            "safe_float": _safe_float,
            "FALCON_REAL_POSITION_MANAGEMENT_HARDENING_VERSION": "TEST",
            "FALCON_CLIENT_ORDER_ID_GENERATOR_VERSION": "TEST-CID-V1",
            "HEALTH": health,
        },
    )
    signal = {"symbol": "SOLUSDT", "side": "SHORT", "stop": 77.5585142857143}
    order = {
        "sent": True,
        "order_id": "2077030442691940352",
        "client_order_id": "FALCON-LIVE-FALCON15-1784037618",
        "amount": 0.12,
        "price_ref": 76.93,
        "ts": "14/07/2026 11:00:22",
        "disaster_stop": {
            "ok": True,
            "created": True,
            "status": "DISASTER_STOP_CREATED",
            "order_id": "2077030444402577408",
            "client_order_id": "FDS1-0123456789ABCDEF01234567",
            "stop_created": True,
            "client_order_id_reserved": True,
            "client_order_id_unique": True,
            "client_order_id_reservation_status": "RESERVED_UNIQUE",
            "stop_operationally_armed": True,
            "symbol": "SOL/USDT:USDT",
            "side": "buy",
            "amount": 0.12,
            "stop_price": 77.5585142857143,
            "working_type": "MARK_PRICE",
        },
    }

    projected = project(signal, order)

    assert projected["broker_stop_order_id"] == "2077030444402577408"
    assert projected["broker_stop_client_order_id"] == "FDS1-0123456789ABCDEF01234567"
    assert projected["disaster_stop_client_order_id"] == "FDS1-0123456789ABCDEF01234567"
    assert projected["disaster_stop_client_order_id_unique"] is True
    assert projected["lifecycle_id"] == "CENTRAL-FALCON-LIFECYCLE:FALCON-LIVE-FALCON15-1784037618"
    assert projected["broker_stop_status"] == "DISASTER_STOP_CREATED"
    assert projected["broker_stop_trigger_type"] == "MARK_PRICE"
    assert projected["broker_stop_side"] == "buy"
    assert projected["broker_stop_symbol"] == "SOL/USDT:USDT"
    assert projected["broker_stop_confirmed_at"] == "14/07/2026 11:00:22"
    assert projected["broker_ack_at"] == "14/07/2026 11:00:22"
    assert projected["disaster_stop_confirmed"] is True
    assert health["falcon_disaster_stop_client_order_id"] == "FDS1-0123456789ABCDEF01234567"
    assert health["falcon_disaster_stop_client_order_id_unique"] is True


def test_protected_entry_with_ack_persistence_failure_is_consumed_and_registered_once():
    health = {"falcon_live_management_reconciliation_ready": True}
    sync = _function(
        "falcon_sync_live_order_state",
        {
            "safe_float": _safe_float,
            "FALCON_REAL_POSITION_MANAGEMENT_HARDENING_VERSION": "TEST",
            "FALCON_CLIENT_ORDER_ID_GENERATOR_VERSION": "TEST-CID-V1",
            "HEALTH": health,
        },
    )
    broker_result = {
        "ok": False,
        "status": "LIVE_SENT_PROTECTED_ENTRY_ACK_PERSISTENCE_ERROR",
        "sent": True,
        "entry_acknowledged": True,
        "entry_ack_persistence_degraded": True,
        "order_id": "ENTRY-ACK-DEGRADED-1",
        "client_order_id": "FALCON-LIVE-FALCON15-ACK-1",
        "amount": 0.13,
        "price_ref": 76.212,
        "ts": "21/07/2026 12:00:00",
        "disaster_stop": {
            "ok": True,
            "stop_created": True,
            "stop_operationally_armed": True,
            "order_id": "STOP-ACK-DEGRADED-1",
            "client_order_id": "FDS1-ACK-DEGRADED-000000001",
            "client_order_id_reserved": True,
            "client_order_id_unique": True,
            "client_order_id_reservation_status": "RESERVED_UNIQUE",
            "status": "DISASTER_STOP_CREATED",
            "stop_price": 75.924,
            "amount": 0.13,
            "symbol": "SOL/USDT:USDT",
            "side": "sell",
            "position_side": "LONG",
        },
    }

    class BrokerProbe:
        def __init__(self):
            self.place_calls = []

        @staticmethod
        def issue_execution_auth_token(context):
            assert context["client_tag"] == "FALCON-LIVE-FALCON15-ACK-1"
            return {"ok": True, "token": "TEST-ONLY-TOKEN"}

        def place_market_order(self, **payload):
            self.place_calls.append(payload)
            return broker_result

    broker = BrokerProbe()
    engine_calls = []

    def canonical_engine(sig, decision, notional, ownership_check=None):
        engine_calls.append(
            {
                "signal": sig,
                "decision": decision,
                "notional": notional,
                "ownership_check": ownership_check,
            }
        )
        return broker_result

    original_consumer = _function(
        "execute_signal_if_allowed",
        {
            "FALCON_MODE": "LIVE",
            "FALCON_REAL_NOTIONAL_USDT": 10.0,
            "FALCON_REQUIRE_REAL_TP50_CAPABLE": False,
            "FALCON_REAL_MAX_POSITIONS": 1,
            "ENABLE_REAL_TRADING": True,
            "BROKER_IMPORT_ERROR": None,
            "ROLE_ENTRY": "ENTRY",
            "HEALTH": health,
            "central_broker": broker,
            "safe_float": _safe_float,
            "falcon_resolve_partial_capable_notional": lambda _sig: {
                "allowed": True,
                "notional_usdt": 10.0,
            },
            "falcon_live_positions_count": lambda _positions: 0,
            "central_can_open_trade": lambda _sig, positions=None: {
                "allowed": True,
                "decision": "ALLOW",
                "reasons": [],
                "warnings": [],
            },
            "falcon_validate_position_ownership_limit_evidence": (
                lambda _decision, sig=None: {"ok": True, "evidence": {}}
            ),
            "falcon_execute_live_via_canonical_engine": canonical_engine,
            "falcon_prepare_canonical_client_order_id": lambda _identity: {
                "ok": True,
                "send_allowed": True,
                "client_order_id": "FALCON-LIVE-FALCON15-ACK-1",
            },
            "falcon_prepare_initial_disaster_stop_client_order_id": (
                lambda **_identity: {
                    "ok": True,
                    "send_allowed": True,
                    "client_order_id_unique": True,
                    "client_order_id": "FDS1-ACK-DEGRADED-000000001",
                }
            ),
        },
        definition_index=0,
    )

    consume = _function(
        "execute_signal_if_allowed",
        {
            "_ORIGINAL_EXECUTE_SIGNAL_IF_ALLOWED_BEFORE_RPM_V1": original_consumer,
            "falcon_sync_live_order_state": sync,
            "HEALTH": health,
            # The AST helper loads this function without Falcon's module imports;
            # keep this projection test focused on the wrapper body.
            "guard_live_flow": lambda *_args, **_kwargs: (lambda function: function),
            "RUNTIME_DRAIN": object(),
            "_falcon_live_entry_flow_enabled": lambda *_args, **_kwargs: False,
            "_falcon_runtime_drain_denial": lambda *_args, **_kwargs: {},
        },
    )
    signal = {
        "id": "FALCON15:SOLUSDT:LONG",
        "signal_id": "FALCON15:SOLUSDT:LONG",
        "symbol": "SOLUSDT",
        "side": "LONG",
        "setup": "FALCON15",
        "entry": 76.212,
        "stop": 75.924,
        "tp50": 76.50,
        "execution_mode": "LIVE",
        "lifecycle_id": "CENTRAL-FALCON-LIFECYCLE:ACK-DEGRADED-1",
    }

    accepted_for_persistence, decision = consume(signal, positions={})

    assert accepted_for_persistence is True
    assert len(engine_calls) == 1
    assert engine_calls[0]["notional"] == 10.0
    assert broker.place_calls == []
    assert decision["decision"] == "LIVE_POSITION_RECOGNIZED_RECONCILIATION_REQUIRED"
    assert decision["management_allowed"] is False
    assert signal["live_order"] is broker_result
    assert signal["live_order_id"] == "ENTRY-ACK-DEGRADED-1"
    assert signal["live_client_order_id"] == "FALCON-LIVE-FALCON15-ACK-1"
    assert signal["lifecycle_id"] == "CENTRAL-FALCON-LIFECYCLE:ACK-DEGRADED-1"
    assert signal["initial_qty"] == 0.13
    assert signal["remaining_qty"] == 0.13
    assert signal["broker_stop_order_id"] == "STOP-ACK-DEGRADED-1"
    assert signal["disaster_stop_operationally_armed"] is True
    assert signal["reconciliation_required"] is True
    assert signal["live_management_reconciliation_pending"] is True

    registry = _RegistryProbe()
    initial_register = _function(
        "register_falcon_trade_registry_open",
        {
            "central_trade_registry": registry,
            "normalize_symbol_for_central": lambda value: value,
            "TRADE_REGISTRY_IMPORT_ERROR": None,
            "HEALTH": health,
            "TIMEFRAME": "15m",
            "FALCON_MODE": "LIVE",
            "data_hora_sp_str": lambda: "21/07/2026 12:00:00",
        },
        definition_index=0,
    )
    register = _function(
        "register_falcon_trade_registry_open",
        {
            "_ORIGINAL_REGISTER_FALCON_TRADE_REGISTRY_OPEN_BEFORE_RPM_V1": initial_register,
            "falcon_is_live_real_position": lambda _pos: True,
            "central_trade_registry": registry,
            "falcon_real_remaining_qty": lambda pos: pos["remaining_qty"],
            "FALCON_REAL_POSITION_MANAGEMENT_HARDENING_VERSION": "TEST",
            "HEALTH": health,
        },
    )

    memory_writes = []
    persist = _function(
        "falcon_persist_accepted_signal",
        {
            "central_trade_registry": registry,
            "register_falcon_trade_registry_open": register,
            "save_positions": lambda positions: memory_writes.append(
                dict(positions)
            )
            or True,
            "HEALTH": health,
        },
    )
    positions = {}

    first_sync = persist(signal, positions)
    second_sync = persist(signal, positions)

    assert first_sync["ok"] is True
    assert first_sync["status"] == "FALCON_ACCEPTED_SIGNAL_SYNCHRONIZED"
    assert second_sync["status"] == "FALCON_ACCEPTED_SIGNAL_ALREADY_SYNCHRONIZED"
    assert second_sync["idempotent"] is True
    assert len(registry.opens) == 1
    assert len(registry.updates) == 0
    assert len(memory_writes) == 1
    assert memory_writes[0][signal["id"]]["live_order_id"] == "ENTRY-ACK-DEGRADED-1"
    open_metadata = registry.opens[0]["metadata"]
    open_payload = registry.opens[0]
    assert open_metadata["reconciliation_required"] is True
    assert open_metadata["entry_acknowledged"] is True
    assert open_payload["reconciliation_required"] is True
    assert open_payload["lifecycle_id"] == signal["lifecycle_id"]
    assert open_payload["broker_order_id"] == "ENTRY-ACK-DEGRADED-1"
    assert open_payload["client_order_id"] == "FALCON-LIVE-FALCON15-ACK-1"
    assert open_metadata["broker_stop_order_id"] == "STOP-ACK-DEGRADED-1"
    assert open_metadata["disaster_stop_operationally_armed"] is True


def test_paper_entry_stops_when_accepted_signal_persistence_requires_reconciliation():
    events = []
    health = {}
    process = _function(
        "_falcon_process_entry_signal",
        {
            "guard_live_flow": lambda *_args, **_kwargs: lambda fn: fn,
            "RUNTIME_DRAIN": object(),
            "_falcon_live_entry_flow_enabled": lambda: False,
            "_falcon_runtime_drain_denial": lambda *_args, **_kwargs: (False, {}),
            "execute_signal_if_allowed": lambda _sig, positions=None: (
                True,
                {"allowed": True, "decision": "PAPER", "sent": False},
            ),
            "falcon_persist_accepted_signal": lambda _sig, _positions: {
                "ok": False,
                "status": "FALCON_ACCEPTED_SIGNAL_RECONCILIATION_REQUIRED",
                "reconciliation_required": True,
            },
            "HEALTH": health,
            "redis_list_append": lambda *_args: events.append("redis"),
            "SIGNALS_KEY": "signals",
            "record_event": lambda *_args: events.append("event"),
            "signal_message": lambda _sig: "signal",
            "execution_decision_text": lambda _decision: "decision",
            "safe_send_telegram": lambda *_args, **_kwargs: events.append("telegram"),
            "FALCON_MODE": "PAPER",
            "funnel_inc": lambda *_args: events.append("funnel"),
        },
    )
    signal = {"id": "PAPER-1", "execution_mode": "PAPER"}

    allowed, decision = process(signal, {})

    assert allowed is False
    assert decision["status"] == "FALCON_PAPER_PERSISTENCE_RECONCILIATION_REQUIRED"
    assert decision["reconciliation_required"] is True
    assert signal["execution_decision"] is decision
    assert health["falcon_paper_persistence_reconciliation_required"] is True
    assert events == []


@pytest.mark.parametrize(
    ("registry_ok", "memory_ok", "expected_failures"),
    [
        (False, True, ["REGISTRY_SYNC_FAILED"]),
        (True, False, ["FALCON_MEMORY_SYNC_FAILED"]),
        (
            False,
            False,
            ["REGISTRY_SYNC_FAILED", "FALCON_MEMORY_SYNC_FAILED"],
        ),
    ],
)
def test_accepted_signal_persistence_classifies_each_failed_writer(
    registry_ok, memory_ok, expected_failures
):
    class RegistryReader:
        @staticmethod
        def load_registry_read_only():
            return {"open_trades": {}}

    persist = _function(
        "falcon_persist_accepted_signal",
        {
            "central_trade_registry": RegistryReader(),
            "register_falcon_trade_registry_open": lambda _signal: {
                "ok": registry_ok
            },
            "save_positions": lambda _positions: memory_ok,
            "HEALTH": {},
        },
    )

    result = persist({"id": "PAPER-TEST"}, {})

    assert result["failure_components"] == expected_failures
    assert result["registry_write_succeeded"] is registry_ok
    assert result["memory_write_succeeded"] is memory_ok
    assert result["ok"] is False


def test_accepted_signal_registry_read_failure_never_attempts_registry_open():
    class RegistryReader:
        @staticmethod
        def load_registry_read_only():
            raise OSError("synthetic registry read failure")

    saved = []
    persist = _function(
        "falcon_persist_accepted_signal",
        {
            "central_trade_registry": RegistryReader(),
            "register_falcon_trade_registry_open": lambda _signal: pytest.fail(
                "must not write after an unreadable Registry snapshot"
            ),
            "save_positions": lambda positions: saved.append(dict(positions)) or True,
            "HEALTH": {},
        },
    )

    positions = {}
    result = persist({"id": "FALCON-PAPER-READ-FAIL"}, positions)

    assert result["ok"] is False
    assert result["status"] == "FALCON_REGISTRY_READ_FAILED_RECONCILIATION_REQUIRED"
    assert result["registry_write_attempted"] is False
    assert result["memory_write_succeeded"] is True
    assert result["failure_components"] == ["REGISTRY_SYNC_FAILED"]
    assert result["reconciliation_required"] is True
    assert len(saved) == 1
    assert saved[0]["FALCON-PAPER-READ-FAIL"][
        "falcon_persistence_failure_components"
    ] == ["REGISTRY_SYNC_FAILED"]
    assert positions["FALCON-PAPER-READ-FAIL"]["id"] == "FALCON-PAPER-READ-FAIL"


def test_accepted_signal_memory_write_exception_is_classified_and_rolled_back():
    class RegistryReader:
        @staticmethod
        def load_registry_read_only():
            return {"open_trades": {}}

    registry_writes = []

    def fail_memory_write(_positions):
        raise OSError("synthetic redis failure")

    persist = _function(
        "falcon_persist_accepted_signal",
        {
            "central_trade_registry": RegistryReader(),
            "register_falcon_trade_registry_open": lambda signal: (
                registry_writes.append(signal) or {"ok": True}
            ),
            "save_positions": fail_memory_write,
            "HEALTH": {},
        },
    )

    positions = {}
    result = persist({"id": "FALCON-PAPER-REDIS-FAIL"}, positions)

    assert result["ok"] is False
    assert result["failure_components"] == ["FALCON_MEMORY_SYNC_FAILED"]
    assert result["registry_write_succeeded"] is True
    assert result["memory_write_succeeded"] is False
    assert result["reconciliation_required"] is True
    assert len(registry_writes) == 1
    assert positions["FALCON-PAPER-REDIS-FAIL"][
        "falcon_persistence_failure_components"
    ] == ["FALCON_MEMORY_SYNC_FAILED"]


def test_idempotent_registry_match_classifies_memory_write_failure():
    class RegistryReader:
        @staticmethod
        def load_registry_read_only():
            return {
                "open_trades": {
                    "existing": {
                        "lifecycle_id": "LIFE-1",
                        "client_order_id": "CLIENT-1",
                        "broker_order_id": "ORDER-1",
                    }
                }
            }

    persist = _function(
        "falcon_persist_accepted_signal",
        {
            "central_trade_registry": RegistryReader(),
            "register_falcon_trade_registry_open": lambda _signal: pytest.fail(
                "exact existing lifecycle must not register twice"
            ),
            "save_positions": lambda _positions: False,
            "_falcon_terminal_registry_field": lambda row, *fields: next(
                (row.get(field) for field in fields if row.get(field) not in (None, "")),
                None,
            ),
            "HEALTH": {},
        },
    )

    result = persist(
        {
            "id": "FALCON-PAPER-MEMORY-FAIL",
            "lifecycle_id": "LIFE-1",
            "live_client_order_id": "CLIENT-1",
            "live_order_id": "ORDER-1",
        },
        {},
    )

    assert result["ok"] is False
    assert result["failure_components"] == ["FALCON_MEMORY_SYNC_FAILED"]
    assert result["registry_write_attempted"] is False
    assert result["status"] == "FALCON_ACCEPTED_SIGNAL_RECONCILIATION_REQUIRED"
    assert result["reconciliation_required"] is True


def test_in_memory_pending_persistence_marker_cannot_be_treated_as_synchronized():
    persist = _function(
        "falcon_persist_accepted_signal",
        {"HEALTH": {}},
    )

    result = persist(
        {
            "id": "FALCON-PAPER-PENDING",
            "falcon_persistence_failure_components": ["REGISTRY_SYNC_FAILED"],
        },
        {
            "FALCON-PAPER-PENDING": {
                "id": "FALCON-PAPER-PENDING",
                "falcon_persistence_failure_components": [
                    "REGISTRY_SYNC_FAILED"
                ],
            }
        },
    )

    assert result["ok"] is False
    assert result["status"] == "FALCON_ACCEPTED_SIGNAL_RECONCILIATION_REQUIRED"
    assert result["registry_write_attempted"] is False
    assert result["failure_components"] == ["REGISTRY_SYNC_FAILED"]
    assert result["reconciliation_required"] is True


@pytest.mark.parametrize(
    (
        "persistence_status",
        "failure_components",
        "status_category",
        "expected_components",
    ),
    [
        (
            "FALCON_ACCEPTED_SIGNAL_RECONCILIATION_REQUIRED",
            [
                "FALCON_MEMORY_SYNC_FAILED",
                "UNTRUSTED_EXCEPTION_TEXT_WITH_SECRET",
                "REGISTRY_SYNC_FAILED",
            ],
            "SYNC_UNCONFIRMED",
            ["FALCON_MEMORY_SYNC_FAILED", "REGISTRY_SYNC_FAILED"],
        ),
        ("FALCON_ACCEPTED_SIGNAL_ID_REQUIRED", [], "ID_MISSING", []),
        (
            "FALCON_ACCEPTED_SIGNAL_IDENTITY_COLLISION",
            [],
            "IDENTITY_COLLISION",
            [],
        ),
        (
            "FALCON_PERSISTENCE_STATE_INVALID",
            [],
            "STATE_INVALID",
            [],
        ),
        (
            "UNTRUSTED_STATUS_WITH_SECRET",
            [],
            "UNCLASSIFIED",
            [],
        ),
    ],
)
def test_paper_persistence_latch_records_only_allowlisted_failure_components(
    persistence_status, failure_components, status_category, expected_components
):
    health = {}
    latch_reasons = []
    process = _function(
        "_falcon_process_entry_signal",
        {
            "guard_live_flow": lambda *_args, **_kwargs: lambda fn: fn,
            "RUNTIME_DRAIN": object(),
            "_falcon_live_entry_flow_enabled": lambda: False,
            "_falcon_runtime_drain_denial": lambda *_args, **_kwargs: (False, {}),
            "execute_signal_if_allowed": lambda _sig, positions=None: (
                True,
                {"allowed": True, "decision": "PAPER", "sent": False},
            ),
            "falcon_persist_accepted_signal": lambda _sig, _positions: {
                "ok": False,
                "status": persistence_status,
                "failure_components": failure_components,
                "reconciliation_required": True,
            },
            "falcon_persist_paper_persistence_latch": lambda reason, **_kwargs: (
                latch_reasons.append(reason)
                or {"ok": True, "status": "PAPER_PERSISTENCE_LATCH_PERSISTED"}
            ),
            "HEALTH": health,
            "redis_list_append": lambda *_args: pytest.fail("must not append signal"),
            "SIGNALS_KEY": "signals",
            "record_event": lambda *_args: pytest.fail("must not record event"),
            "signal_message": lambda _sig: "signal",
            "execution_decision_text": lambda _decision: "decision",
            "safe_send_telegram": lambda *_args, **_kwargs: pytest.fail(
                "must not send notification"
            ),
            "FALCON_MODE": "PAPER",
            "funnel_inc": lambda *_args: pytest.fail("must stop before funnel"),
        },
    )

    allowed, decision = process(
        {"id": "PAPER-SECRET-IDENTIFIER", "execution_mode": "PAPER"}, {}
    )

    assert allowed is False
    if expected_components:
        assert decision["persistence_failure_components"] == expected_components
    else:
        assert "persistence_failure_components" not in decision
    expected_reason = (
        "FALCON_ACCEPTED_SIGNAL_RECONCILIATION_REQUIRED:STATUS_"
        + status_category
    )
    if expected_components:
        expected_reason += ":" + "+".join(expected_components)
    assert latch_reasons == [expected_reason]
    assert "PAPER-SECRET-IDENTIFIER" not in latch_reasons[0]
    assert "UNTRUSTED_EXCEPTION_TEXT_WITH_SECRET" not in latch_reasons[0]
    assert "UNTRUSTED_STATUS_WITH_SECRET" not in latch_reasons[0]
    assert len(latch_reasons[0]) <= 120
    assert health["falcon_paper_persistence_reconciliation_required"] is True


def test_paper_entry_stays_latched_if_latch_writer_raises_or_returns_invalid_result():
    expected_statuses = (
        "PAPER_PERSISTENCE_LATCH_WRITE_FAILED:OSError",
        "PAPER_PERSISTENCE_LATCH_RESULT_INVALID",
    )
    for behavior, expected_status in (("raise", expected_statuses[0]), ("invalid", expected_statuses[1])):
        events = []
        health = {}
        latch_signals = []
        signal = attach_falcon_signal_identity(
            {
                "setup": "FALCON15",
                "symbol": "SOLUSDT",
                "side": "SHORT",
                "timeframe": "15m",
                "ny_date": "2026-11-15",
            },
            birth_facts={
                "closed_candle_ts": 1794768000000,
                "closed_candle_high": 72.0,
                "closed_candle_low": 70.0,
                "closed_candle_close": 71.0,
                "orb_range_high": 71.5,
                "orb_range_low": 69.5,
                "orb_range_minutes": 15,
                "orb_range_start_ny": "09:30",
                "orb_range_end_ny": "09:45",
            },
        )

        def latch_writer(_reason, *, signal=None):
            latch_signals.append(signal)
            if behavior == "raise":
                raise OSError("simulated disk write failure")
            return None

        process = _function(
            "_falcon_process_entry_signal",
            {
                "guard_live_flow": lambda *_args, **_kwargs: lambda fn: fn,
                "RUNTIME_DRAIN": object(),
                "_falcon_live_entry_flow_enabled": lambda: False,
                "_falcon_runtime_drain_denial": lambda *_args, **_kwargs: (False, {}),
                "execute_signal_if_allowed": lambda _sig, positions=None: (
                    True,
                    {"allowed": True, "decision": "PAPER", "sent": False},
                ),
                "falcon_persist_accepted_signal": lambda _sig, _positions: {
                    "ok": False,
                    "status": "FALCON_ACCEPTED_SIGNAL_RECONCILIATION_REQUIRED",
                    "reconciliation_required": True,
                },
                "falcon_persist_paper_persistence_latch": latch_writer,
                "HEALTH": health,
                "redis_list_append": lambda *_args: events.append("redis"),
                "SIGNALS_KEY": "signals",
                "record_event": lambda *_args: events.append("event"),
                "signal_message": lambda _sig: "signal",
                "execution_decision_text": lambda _decision: "decision",
                "safe_send_telegram": lambda *_args, **_kwargs: events.append("telegram"),
                "FALCON_MODE": "PAPER",
                "funnel_inc": lambda *_args: events.append("funnel"),
            },
        )

        accepted_signal = {
            **signal,
            "id": f"PAPER-{behavior}",
            "execution_mode": "PAPER",
        }
        allowed, decision = process(accepted_signal, {})

        assert allowed is False
        assert len(latch_signals) == 1
        assert latch_signals[0] is accepted_signal
        assert falcon_signal_identity_receipt(latch_signals[0]) == (
            falcon_signal_identity_receipt(accepted_signal)
        )
        assert decision["status"] == "FALCON_PAPER_PERSISTENCE_RECONCILIATION_REQUIRED"
        assert decision["persistence_latch_status"] == expected_status
        assert health["falcon_paper_persistence_reconciliation_required"] is True
        assert health["falcon_paper_persistence_latch_status"] == expected_status
        assert events == []


def test_paper_reconciliation_latch_blocks_followup_entries_in_same_process():
    health = {"falcon_paper_persistence_reconciliation_required": True}
    execute = _function(
        "execute_signal_if_allowed",
        {"FALCON_MODE": "PAPER", "HEALTH": health},
        definition_index=0,
    )
    signal = {"id": "PAPER-2"}

    allowed, decision = execute(signal, positions={})

    assert allowed is False
    assert decision["status"] == "FALCON_PAPER_PERSISTENCE_RECONCILIATION_REQUIRED"
    assert decision["reconciliation_required"] is True
    assert signal["execution_mode"] == "PAPER"
    assert signal["execution_decision"] is decision
    assert health["last_execution_decision"] is decision


def test_persisted_position_failure_marker_blocks_paper_after_runtime_restart():
    health = {}
    execute = _function(
        "execute_signal_if_allowed",
        {
            "FALCON_MODE": "PAPER",
            "HEALTH": health,
            "falcon_paper_persistence_reconciliation_required": lambda: False,
        },
        definition_index=0,
    )
    signal = {"id": "PAPER-AFTER-RESTART"}
    positions = {
        "accepted-but-not-reconciled": {
            "falcon_persistence_failure_components": ["REGISTRY_SYNC_FAILED"]
        }
    }

    allowed, decision = execute(signal, positions=positions)

    assert allowed is False
    assert decision["status"] == "FALCON_PAPER_PERSISTENCE_RECONCILIATION_REQUIRED"
    assert decision["reconciliation_required"] is True
    assert health["falcon_paper_persistence_reconciliation_required"] is True
    assert health["falcon_paper_persistence_latch_status"] == (
        "POSITION_PERSISTENCE_RECONCILIATION_REQUIRED"
    )


def test_paper_persistence_marker_does_not_change_live_mode_gate():
    health = {"falcon_live_management_reconciliation_ready": False}
    execute = _function(
        "execute_signal_if_allowed",
        {"FALCON_MODE": "LIVE", "HEALTH": health},
        definition_index=0,
    )

    allowed, decision = execute(
        {"id": "SYNTHETIC-LIVE"},
        positions={
            "paper": {
                "falcon_persistence_failure_components": [
                    "REGISTRY_SYNC_FAILED"
                ]
            }
        },
    )

    assert allowed is False
    assert decision["status"] == "FALCON_LIVE_MANAGEMENT_RECONCILIATION_NOT_READY"
    assert health.get("falcon_paper_persistence_reconciliation_required") is None


def test_unresolved_paper_latch_does_not_bypass_live_disabled_control():
    health = {"falcon_live_management_reconciliation_ready": True}
    latch_reads = []

    def paper_latch_reader():
        latch_reads.append(True)
        return True

    execute = _function(
        "execute_signal_if_allowed",
        {
            "FALCON_MODE": "LIVE",
            "HEALTH": health,
            "falcon_paper_persistence_reconciliation_required": paper_latch_reader,
            "FALCON_REAL_NOTIONAL_USDT": 50.0,
            "FALCON_REQUIRE_REAL_TP50_CAPABLE": False,
            "FALCON_REAL_MAX_POSITIONS": 3,
            "ENABLE_REAL_TRADING": False,
            "safe_float": _safe_float,
            "falcon_resolve_partial_capable_notional": lambda _sig: {
                "allowed": True,
                "notional_usdt": 50.0,
            },
            "falcon_live_positions_count": lambda _positions: 0,
            "central_can_open_trade": lambda _sig, positions=None: {
                "allowed": True,
                "decision": "ALLOW",
            },
        },
        definition_index=0,
    )

    allowed, decision = execute(
        {"id": "SYNTHETIC-LIVE", "symbol": "BTCUSDT", "side": "LONG"},
        positions={
            "paper": {
                "falcon_persistence_failure_components": [
                    "REGISTRY_SYNC_FAILED"
                ]
            }
        },
    )

    assert allowed is False
    assert decision["decision"] == "DENY"
    assert "ENABLE_REAL_TRADING=false" in decision["reasons"]
    assert latch_reads == []
    assert health.get("falcon_paper_persistence_reconciliation_required") is None
    assert "last_execution_order" not in health


def test_live_entry_denies_invalid_position_snapshot_before_central_gate():
    health = {"falcon_live_management_reconciliation_ready": True}
    central_calls = []

    def invalid_position_count(_positions):
        raise ValueError("FALCON_POSITION_ROW_INVALID_FOR_LIVE_CAP")

    execute = _function(
        "execute_signal_if_allowed",
        {
            "FALCON_MODE": "LIVE",
            "HEALTH": health,
            "ENABLE_REAL_TRADING": True,
            "FALCON_REAL_NOTIONAL_USDT": 50.0,
            "FALCON_REQUIRE_REAL_TP50_CAPABLE": False,
            "FALCON_REAL_MAX_POSITIONS": 3,
            "safe_float": _safe_float,
            "falcon_resolve_partial_capable_notional": lambda _sig: {
                "allowed": True,
                "notional_usdt": 50.0,
            },
            "falcon_live_positions_count": invalid_position_count,
            "central_can_open_trade": lambda *_args, **_kwargs: central_calls.append(
                True
            ) or {"allowed": True, "decision": "ALLOW"},
        },
        definition_index=0,
    )

    allowed, decision = execute(
        {"id": "SYNTHETIC-LIVE", "symbol": "BTCUSDT", "side": "LONG"},
        positions={"corrupt-row": None},
    )

    assert allowed is False
    assert decision["status"] == "FALCON_OPEN_POSITION_STATE_INVALID"
    assert central_calls == []
    assert "last_execution_order" not in health


def test_paper_persistence_latch_survives_fresh_runtime_and_fails_closed_on_corruption(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("CENTRAL_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("DATA_DIR", raising=False)

    def runtime(health):
        namespace = {
            "HEALTH": health,
            "PAPER_STATE_LOCK": paper_state_storage.PAPER_STATE_LOCK,
            "FALCON_PAPER_PERSISTENCE_LATCH_VERSION": (
                "FALCON_PAPER_PERSISTENCE_LATCH_V1"
            ),
            "os": os,
            "json": json,
            "paper_data_mount_verified": paper_state_storage.paper_data_mount_verified,
            "read_paper_text": paper_state_storage.read_paper_text,
            "write_json_atomically": paper_state_storage.write_json_atomically,
            "data_hora_sp_str": lambda: "2026-11-15 12:00:00",
            "falcon_signal_identity_receipt": falcon_signal_identity_receipt,
        }
        namespace["falcon_paper_persistence_latch_path"] = _function(
            "falcon_paper_persistence_latch_path", {"os": os}
        )
        return (
            _function("falcon_paper_persistence_reconciliation_required", namespace),
            _function("falcon_persist_paper_persistence_latch", namespace),
        )

    health_before = {}
    required_before, persist = runtime(health_before)
    assert required_before() is False

    signal = attach_falcon_signal_identity(
        {
            "setup": "FALCON15",
            "symbol": "SOLUSDT",
            "side": "SHORT",
            "timeframe": "15m",
            "ny_date": "2026-11-15",
        },
        birth_facts={
            "closed_candle_ts": 1794768000000,
            "closed_candle_high": 72.0,
            "closed_candle_low": 70.0,
            "closed_candle_close": 71.0,
            "orb_range_high": 71.5,
            "orb_range_low": 69.5,
            "orb_range_minutes": 15,
            "orb_range_start_ny": "09:30",
            "orb_range_end_ny": "09:45",
        },
    )
    persisted = persist(
        "FALCON_ACCEPTED_SIGNAL_RECONCILIATION_REQUIRED", signal=signal
    )
    assert persisted == {
        "ok": True,
        "status": "PAPER_PERSISTENCE_LATCH_PERSISTED",
    }

    health_after_restart = {}
    required_after_restart, _persist_after_restart = runtime(health_after_restart)
    assert required_after_restart() is True
    assert health_after_restart[
        "falcon_paper_persistence_reconciliation_required"
    ] is True
    payload = json.loads(
        (tmp_path / "falcon_paper_persistence_reconciliation.json").read_text(
            encoding="utf-8"
        )
    )
    assert payload["reconciliation_required"] is True
    assert "signal_id" not in payload
    assert "id" not in payload
    assert "symbol" not in payload
    assert payload["signal_identity_receipt"] == {
        "version": FALCON_SIGNAL_IDENTITY_VERSION,
        "sha256": signal["signal_identity_provenance"]["canonical_material_sha256"],
    }

    health_gate = {}
    required_from_disk, _persist_from_disk = runtime(health_gate)
    execute = _function(
        "execute_signal_if_allowed",
        {
            "FALCON_MODE": "PAPER",
            "HEALTH": health_gate,
            "falcon_paper_persistence_reconciliation_required": required_from_disk,
        },
        definition_index=0,
    )
    allowed_after_restart, decision_after_restart = execute(
        {"id": "PAPER-AFTER-RESTART"}, positions={}
    )
    assert allowed_after_restart is False
    assert decision_after_restart[
        "status"
    ] == "FALCON_PAPER_PERSISTENCE_RECONCILIATION_REQUIRED"

    (tmp_path / "falcon_paper_persistence_reconciliation.json").write_text(
        "not-json", encoding="utf-8"
    )
    health_corrupt = {}
    required_corrupt, _persist_corrupt = runtime(health_corrupt)
    assert required_corrupt() is True
    assert health_corrupt[
        "falcon_paper_persistence_reconciliation_required"
    ] is True


def test_paper_persistence_latch_fails_closed_without_configured_data_dir(
    monkeypatch,
):
    monkeypatch.delenv("CENTRAL_DATA_DIR", raising=False)
    monkeypatch.delenv("DATA_DIR", raising=False)
    health = {}
    path_reader = _function("falcon_paper_persistence_latch_path", {"os": os})
    namespace = {
        "HEALTH": health,
        "FALCON_PAPER_PERSISTENCE_LATCH_VERSION": "FALCON_PAPER_PERSISTENCE_LATCH_V1",
        "falcon_paper_persistence_latch_path": path_reader,
        "paper_data_mount_verified": lambda _path: True,
        "read_paper_text": lambda *_args, **_kwargs: pytest.fail("must not read"),
    }

    required = _function(
        "falcon_paper_persistence_reconciliation_required", namespace
    )
    writer = _function("falcon_persist_paper_persistence_latch", {
        **namespace,
        "write_json_atomically": lambda *_args, **_kwargs: pytest.fail("must not write"),
        "data_hora_sp_str": lambda: "2026-11-17 12:00:00",
    })

    assert required() is True
    assert health["falcon_paper_persistence_latch_status"] == "DATA_DIR_UNSET_FAIL_CLOSED"
    assert writer("test") == {
        "ok": False,
        "status": "PAPER_PERSISTENCE_LATCH_DATA_DIR_UNSET",
    }


def test_paper_persistence_latch_fails_closed_when_mount_is_unverified(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("CENTRAL_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("DATA_DIR", raising=False)
    health = {}
    path_reader = _function("falcon_paper_persistence_latch_path", {"os": os})
    calls = []
    namespace = {
        "HEALTH": health,
        "FALCON_PAPER_PERSISTENCE_LATCH_VERSION": "FALCON_PAPER_PERSISTENCE_LATCH_V1",
        "falcon_paper_persistence_latch_path": path_reader,
        "paper_data_mount_verified": lambda _path: False,
        "read_paper_text": lambda *_args, **_kwargs: calls.append("read"),
        "write_json_atomically": lambda *_args, **_kwargs: calls.append("write"),
        "data_hora_sp_str": lambda: "2026-11-17 12:00:00",
    }

    required = _function(
        "falcon_paper_persistence_reconciliation_required", namespace
    )
    writer = _function("falcon_persist_paper_persistence_latch", namespace)

    assert required() is True
    assert health["falcon_paper_persistence_latch_status"] == "DATA_MOUNT_UNVERIFIED_FAIL_CLOSED"
    assert writer("test") == {
        "ok": False,
        "status": "PAPER_PERSISTENCE_LATCH_MOUNT_UNVERIFIED",
    }
    assert calls == []


def test_paper_persistence_latch_is_exposed_in_falcon_health_payload():
    health = {"falcon_paper_persistence_latch_status": "PERSISTED"}
    latch_reads = []
    payload = _function(
        "health_payload",
        {
            "_ORIGINAL_HEALTH_PAYLOAD_BEFORE_RPM_V1": lambda: {"ok": True},
            "HEALTH": health,
            "FALCON_MODE": "PAPER",
            "falcon_paper_persistence_reconciliation_required": lambda: (
                latch_reads.append(True) or True
            ),
            "falcon_paper_persistence_latch_path": lambda: "/tmp/latch.json",
            "FALCON_REAL_POSITION_MANAGEMENT_HARDENING_VERSION": "TEST",
            "FALCON_MANAGEMENT_FAILSAFE_ENABLED": True,
            "FALCON_MANAGEMENT_STOP_GRACE_SECONDS": 1,
            "FALCON_TP50_RETRY_SECONDS": 1,
            "FALCON_STOP_VERIFY_INTERVAL_SECONDS": 1,
            "FALCON_STOP_VERIFY_PERSIST_SECONDS": 1,
            "FALCON_MANAGEMENT_ALERT_COOLDOWN_SECONDS": 1,
            "central_broker": object(),
        },
    )

    result = payload()

    assert result["falcon_paper_persistence_reconciliation_required"] is True
    assert result["falcon_paper_persistence_latch_status"] == "PERSISTED"
    assert result["falcon_paper_persistence_latch_storage_configured"] is True
    assert latch_reads == [True]


def test_registry_open_projects_stop_evidence_in_single_official_write():
    registry = _RegistryProbe()
    health = {}
    project = _function(
        "register_falcon_trade_registry_open",
        {
            "central_trade_registry": registry,
            "normalize_symbol_for_central": lambda value: value,
            "TRADE_REGISTRY_IMPORT_ERROR": None,
            "HEALTH": health,
            "TIMEFRAME": "15m",
            "FALCON_MODE": "LIVE",
            "data_hora_sp_str": lambda: "14/07/2026 11:00:22",
        },
        definition_index=0,
    )
    position = {
        "id": "FALCON15:SOLUSDT:SHORT",
        "symbol": "SOLUSDT",
        "side": "SHORT",
        "setup": "FALCON15",
        "entry": 76.93,
        "stop": 77.5585142857143,
        "tp50": 76.30,
        "execution_mode": "LIVE",
        "registry_mode": "REAL",
        "reconciliation_required": True,
        "entry_acknowledged": True,
        "live_order": {"sent": True},
        "live_order_id": "2077030442691940352",
        "live_client_order_id": "FALCON-LIVE-FALCON15-1784037618",
        "lifecycle_id": "CENTRAL-FALCON-LIFECYCLE:FALCON-LIVE-FALCON15-1784037618",
        "broker_entry_reference": 76.93,
        "broker_ack_at": "14/07/2026 11:00:22",
        "broker_stop_order_id": "2077030444402577408",
        "broker_stop_client_order_id": "FDS1-0123456789ABCDEF01234567",
        "disaster_stop_client_order_id": "FDS1-0123456789ABCDEF01234567",
        "disaster_stop_client_order_id_unique": True,
        "client_order_id_reservation_status": "CLIENT_ORDER_ID_RESERVED",
        "falcon_client_order_id_generator_version": "TEST-CID-V1",
        "broker_stop_price": 77.5585142857143,
        "broker_stop_amount": 0.12,
        "broker_stop_status": "DISASTER_STOP_CREATED",
        "broker_stop_side": "buy",
        "broker_stop_symbol": "SOL/USDT:USDT",
        "broker_stop_confirmed_at": "14/07/2026 11:00:22",
        "disaster_stop_confirmed": True,
        "initial_qty": 0.12,
        "remaining_qty": 0.12,
    }

    result = project(position)

    assert result["ok"] is True
    assert len(registry.opens) == 1
    assert len(registry.updates) == 0
    opened = registry.opens[0]
    metadata = opened["metadata"]
    assert metadata["execution_sent"] is True
    assert opened["lifecycle_id"] == "CENTRAL-FALCON-LIFECYCLE:FALCON-LIVE-FALCON15-1784037618"
    assert opened["broker_order_id"] == "2077030442691940352"
    assert opened["client_order_id"] == "FALCON-LIVE-FALCON15-1784037618"
    assert opened["reconciliation_required"] is True
    assert metadata["broker_entry_reference"] == 76.93
    assert metadata["broker_ack_at"] == "14/07/2026 11:00:22"
    assert metadata["broker_stop_status"] == "DISASTER_STOP_CREATED"
    assert metadata["broker_stop_client_order_id"] == "FDS1-0123456789ABCDEF01234567"
    assert metadata["disaster_stop_client_order_id"] == "FDS1-0123456789ABCDEF01234567"
    assert metadata["disaster_stop_client_order_id_unique"] is True
    assert metadata["broker_stop_side"] == "buy"
    assert metadata["broker_stop_symbol"] == "SOL/USDT:USDT"
    assert metadata["broker_stop_confirmed_at"] == "14/07/2026 11:00:22"
    assert metadata["disaster_stop_confirmed"] is True


def test_initial_registry_open_persists_explicit_lifecycle_before_first_shadow_hook():
    registry = _RegistryProbe()
    project = _function(
        "register_falcon_trade_registry_open",
        {
            "central_trade_registry": registry,
            "normalize_symbol_for_central": lambda value: value,
            "TRADE_REGISTRY_IMPORT_ERROR": None,
            "HEALTH": {},
            "TIMEFRAME": "15m",
            "FALCON_MODE": "LIVE",
            "data_hora_sp_str": lambda: "14/07/2026 11:00:22",
        },
        definition_index=0,
    )
    position = {
        "id": "POS-1",
        "symbol": "SOLUSDT",
        "side": "SHORT",
        "setup": "FALCON15",
        "entry": 76.912,
        "stop": 77.5585,
        "tp50": 76.2655,
        "qty": 0.12,
        "execution_mode": "LIVE",
        "execution_decision": {"allowed": True, "decision": "ALLOW", "mode": "LIVE"},
        "lifecycle_id": "CENTRAL-FALCON-LIFECYCLE:FALCON-LIVE-FALCON15-1784037618",
    }

    result = project(position)

    assert result["ok"] is True
    assert registry.opens[0]["lifecycle_id"] == position["lifecycle_id"]
    assert registry.opens[0]["metadata"]["lifecycle_id"] == position["lifecycle_id"]


def test_management_projection_preserves_tp50_and_replacement_facts_without_broker_call():
    registry = _RegistryProbe()
    project = _function(
        "falcon_update_registry_management",
        {
            "central_trade_registry": registry,
            "safe_float": _safe_float,
            "normalize_symbol_for_central": lambda value: value,
            "falcon_real_remaining_qty": lambda _pos: 0.06,
            "FALCON_REAL_POSITION_MANAGEMENT_HARDENING_VERSION": "TEST",
            "HEALTH": {},
        },
    )
    position = {
        "trade_registry_id": "FALCON:FALCON15:SOLUSDT:SHORT",
        "initial_qty": 0.12,
        "remaining_qty": 0.06,
        "runner_qty": 0.06,
        "stop": 76.912,
        "broker_stop_order_id": "STOP-RUNNER-1",
        "broker_stop_client_order_id": "FBE1-0123456789ABCDEF01234567",
        "disaster_stop_client_order_id": "FBE1-0123456789ABCDEF01234567",
        "disaster_stop_client_order_id_unique": True,
        "client_order_id_reservation_status": "CLIENT_ORDER_ID_RESERVED",
        "falcon_client_order_id_generator_version": "TEST-CID-V1",
        "broker_stop_price": 76.912,
        "broker_stop_amount": 0.06,
        "broker_stop_status": "STOP_REPLACED_CANCEL_CREATE",
        "broker_stop_side": "buy",
        "broker_stop_symbol": "SOL/USDT:USDT",
        "broker_stop_confirmed_at": "14/07/2026 11:30:00",
        "disaster_stop_confirmed": True,
        "tp50_real_executed": True,
        "tp50_real_order_id": "TP50-ORDER-1",
        "tp50_amount": 0.06,
        "tp50_fill_price": 75.50,
    }

    result = project(position, tp50_status="REAL_EXECUTED")

    assert result["ok"] is True
    metadata = registry.updates[0][1]["metadata"]
    assert metadata["remaining_qty"] == 0.06
    assert metadata["tp50_real_order_id"] == "TP50-ORDER-1"
    assert metadata["tp50_amount"] == 0.06
    assert metadata["tp50_fill_price"] == 75.50
    assert metadata["broker_stop_order_id"] == "STOP-RUNNER-1"
    assert metadata["broker_stop_client_order_id"] == "FBE1-0123456789ABCDEF01234567"
    assert metadata["disaster_stop_client_order_id_unique"] is True
    assert metadata["disaster_stop_confirmed"] is True


def test_failed_stop_update_is_projected_after_broker_result_without_changing_result():
    registry = _RegistryProbe()
    project = _function(
        "falcon_apply_live_stop_update",
        {
            "falcon_real_remaining_qty": lambda _pos: 0.12,
            "FALCON_MANAGEMENT_AMOUNT_TOLERANCE": 1e-9,
            "_falcon_resize_runner_stop": lambda *_args: {
                "ok": False,
                "status": "STOP_REPLACE_CRITICAL_UNPROTECTED",
            },
            "falcon_update_registry_management": lambda pos, **metadata: registry.update_trade(
                pos["trade_registry_id"], metadata=metadata
            ),
            "HEALTH": {},
            "data_hora_sp_str": lambda: "14/07/2026 12:31:59",
        },
    )
    position = {
        "trade_registry_id": "FALCON:FALCON15:SOLUSDT:SHORT",
        "symbol": "SOLUSDT",
        "side": "SHORT",
        "broker_stop_order_id": "OLD-STOP-1",
        "broker_stop_price": 77.5585,
        "broker_stop_amount": 0.12,
        "broker_stop_status": "ACTIVE",
        "broker_stop_confirmed_at": "14/07/2026 11:00:22",
        "disaster_stop_confirmed": True,
    }
    before = dict(position)

    result = project(position, 77.0, "TRAILING")

    assert result["ok"] is False
    assert result["status"] == "STOP_REPLACE_CRITICAL_UNPROTECTED"
    metadata = registry.updates[0][1]["metadata"]
    assert metadata["stop_update_failed"] is True
    assert metadata["stop_update_reason"] == "TRAILING"
    assert metadata["stop_update"]["status"] == "STOP_REPLACE_CRITICAL_UNPROTECTED"
    assert metadata["stop_update_confirmed"] is False
    assert metadata["stop_update_confirmed_at"] == "14/07/2026 12:31:59"
    assert metadata["stop_update_final_protection_confirmed"] is False
    assert metadata["broker_stop_order_id"] is None
    assert metadata["broker_stop_price"] is None
    assert metadata["broker_stop_amount"] is None
    assert metadata["broker_stop_status"] == "STOP_REPLACE_CRITICAL_UNPROTECTED"
    assert metadata["disaster_stop_confirmed"] is False
    assert position == before


def test_close_projection_preserves_tp50_without_republishing_stale_stop_facts():
    registry = _RegistryProbe()
    project = _function(
        "close_falcon_trade_registry",
        {
            "central_trade_registry": registry,
            "normalize_symbol_for_central": lambda value: value,
            "HEALTH": {},
            "data_hora_sp_str": lambda: "14/07/2026 12:32:04",
        },
    )
    position = {
        "trade_registry_id": "FALCON:FALCON15:SOLUSDT:SHORT",
        "id": "POS-1",
        "symbol": "SOLUSDT",
        "setup": "FALCON15",
        "side": "SHORT",
        "initial_qty": 0.12,
        "remaining_qty": 0.0,
        "tp50_real_executed": True,
        "tp50_real_order_id": "TP50-1",
        "tp50_amount": 0.12,
        "tp50_fill_price": 77.621,
        "tp50_real_execution": {
            "status": "TP50_REAL_EXECUTED_RUNNER_FAILSAFE_CLOSED",
            "stop_resize": {
                "ok": False,
                "status": "STOP_REPLACE_CRITICAL_UNPROTECTED",
                "rollback": {"ok": False},
            },
        },
    }

    result = project(
        position,
        exit_price=77.621,
        result_pct=-0.9218,
        result_r=-1.0966,
        reason="TP50_FAILSAFE_FULL_CLOSE",
    )

    assert result["ok"] is True
    metadata = registry.updates[0][1]["metadata"]
    assert metadata["tp50_real_order_id"] == "TP50-1"
    assert metadata["tp50_amount"] == 0.12
    assert "broker_stop_order_id" not in metadata
    assert "broker_stop_price" not in metadata
    assert "broker_stop_amount" not in metadata
    assert "broker_stop_status" not in metadata
    assert "disaster_stop_confirmed" not in metadata
    assert "stop_update_failed" not in metadata


def test_failed_stop_replacement_projects_confirmed_rollback_as_latest_protection():
    registry = _RegistryProbe()
    project = _function(
        "falcon_apply_live_stop_update",
        {
            "falcon_real_remaining_qty": lambda _pos: 0.12,
            "FALCON_MANAGEMENT_AMOUNT_TOLERANCE": 1e-9,
            "_falcon_resize_runner_stop": lambda *_args: {
                "ok": False,
                "status": "STOP_REPLACE_FAILED_ROLLED_BACK",
                "rollback": {
                    "ok": True,
                    "order_id": "ROLLBACK-STOP-2",
                    "stop_price": 77.5585,
                    "amount": 0.12,
                },
            },
            "falcon_update_registry_management": lambda pos, **metadata: registry.update_trade(
                pos["trade_registry_id"], metadata=metadata
            ),
            "HEALTH": {},
            "data_hora_sp_str": lambda: "14/07/2026 12:31:59",
        },
    )
    position = {
        "trade_registry_id": "FALCON:FALCON15:SOLUSDT:SHORT",
        "symbol": "SOLUSDT",
        "side": "SHORT",
        "broker_stop_order_id": "OLD-STOP-1",
    }
    before = dict(position)

    result = project(position, 77.0, "TRAILING")

    assert result["ok"] is False
    metadata = registry.updates[0][1]["metadata"]
    assert metadata["stop_update_failed"] is True
    assert metadata["stop_update_recovered"] is True
    assert metadata["stop_update_confirmed"] is False
    assert metadata["stop_update_confirmed_at"] == "14/07/2026 12:31:59"
    assert metadata["stop_update_final_protection_confirmed"] is True
    assert metadata["broker_stop_order_id"] == "ROLLBACK-STOP-2"
    assert metadata["broker_stop_status"] == "ROLLBACK_PROTECTED"
    assert metadata["disaster_stop_confirmed"] is True
    assert position == before


def test_successful_stop_replacement_refreshes_factual_confirmation_timestamp():
    registry = _RegistryProbe()
    project = _function(
        "falcon_apply_live_stop_update",
        {
            "falcon_real_remaining_qty": lambda _pos: 0.12,
            "FALCON_MANAGEMENT_AMOUNT_TOLERANCE": 1e-9,
            "_falcon_resize_runner_stop": lambda *_args: {
                "ok": True,
                "status": "STOP_REPLACED_EDIT",
                "new_order_id": "NEW-STOP-2",
            },
            "falcon_update_registry_management": lambda pos, **metadata: registry.update_trade(
                pos["trade_registry_id"], metadata={**pos, **metadata}
            ),
            "HEALTH": {},
            "data_hora_sp_str": lambda: "14/07/2026 12:45:00",
        },
    )
    position = {
        "trade_registry_id": "FALCON:FALCON15:SOLUSDT:SHORT",
        "symbol": "SOLUSDT",
        "side": "SHORT",
        "broker_stop_order_id": "OLD-STOP-1",
        "broker_stop_confirmed_at": "14/07/2026 11:00:22",
    }

    result = project(position, 77.0, "TRAILING")

    assert result["ok"] is True
    assert position["broker_stop_order_id"] == "NEW-STOP-2"
    assert position["broker_stop_confirmed_at"] == "14/07/2026 12:45:00"
    metadata = registry.updates[0][1]["metadata"]
    assert metadata["stop_update_failed"] is False
    assert metadata["stop_update_recovered"] is False
    assert metadata["stop_update_confirmed"] is True
    assert metadata["stop_update_confirmed_at"] == "14/07/2026 12:45:00"
    assert metadata["stop_update_final_protection_confirmed"] is True
    assert metadata["disaster_stop_confirmed"] is True


def test_tp50_stop_resize_success_clears_stale_failure_flags():
    registry = _RegistryProbe()
    project = _function(
        "_falcon_finalize_tp50_after_partial",
        {
            "_falcon_resize_runner_stop": lambda *_args: {
                "ok": True,
                "status": "STOP_REPLACED_CANCEL_CREATE",
                "new_order_id": "RUNNER-STOP-2",
            },
            "falcon_update_registry_management": lambda pos, **metadata: registry.update_trade(
                pos["trade_registry_id"], metadata=metadata
            ),
            "safe_float": _safe_float,
            "data_hora_sp_str": lambda: "14/07/2026 11:30:00",
            "FALCON_MANAGEMENT_AMOUNT_TOLERANCE": 1e-9,
            "FALCON_TP50_REAL_EXECUTION_AUDIT_VERSION": "TEST",
            "FALCON_MANAGEMENT_FAILSAFE_ENABLED": False,
        },
    )
    position = {
        "trade_registry_id": "FALCON:FALCON15:SOLUSDT:SHORT",
        "stop": 76.912,
        "broker_stop_order_id": "OLD-STOP-1",
    }

    result = project(
        position,
        0.06,
        75.50,
        {"order_id": "TP50-1", "filled_amount": 0.06, "average": 75.50},
    )

    assert result["ok"] is True
    metadata = registry.updates[0][1]["metadata"]
    assert metadata["stop_update_failed"] is False
    assert metadata["stop_update_confirmed"] is True
    assert metadata["stop_update_final_protection_confirmed"] is True
    assert metadata["stop_update_confirmed_at"] == "14/07/2026 11:30:00"


def test_tp50_unprotected_resize_failure_is_projected_before_failsafe():
    registry = _RegistryProbe()
    project = _function(
        "_falcon_finalize_tp50_after_partial",
        {
            "_falcon_resize_runner_stop": lambda *_args: {
                "ok": False,
                "status": "STOP_REPLACE_CRITICAL_UNPROTECTED",
                "rollback": {"ok": False},
            },
            "falcon_update_registry_management": lambda pos, **metadata: registry.update_trade(
                pos["trade_registry_id"], metadata=metadata
            ),
            "safe_float": _safe_float,
            "data_hora_sp_str": lambda: "14/07/2026 11:30:01",
            "FALCON_MANAGEMENT_AMOUNT_TOLERANCE": 1e-9,
            "FALCON_TP50_REAL_EXECUTION_AUDIT_VERSION": "TEST",
            "FALCON_MANAGEMENT_FAILSAFE_ENABLED": False,
        },
    )
    position = {
        "trade_registry_id": "FALCON:FALCON15:SOLUSDT:SHORT",
        "stop": 76.912,
        "broker_stop_order_id": "OLD-STOP-1",
        "disaster_stop_confirmed": True,
    }
    before_stop = position["broker_stop_order_id"]

    result = project(
        position,
        0.06,
        75.50,
        {"order_id": "TP50-1", "filled_amount": 0.06, "average": 75.50},
    )

    assert result["ok"] is False
    metadata = registry.updates[0][1]["metadata"]
    assert metadata["stop_update_failed"] is True
    assert metadata["stop_update_final_protection_confirmed"] is False
    assert metadata["broker_stop_order_id"] is None
    assert metadata["disaster_stop_confirmed"] is False
    assert position["broker_stop_order_id"] == before_stop
