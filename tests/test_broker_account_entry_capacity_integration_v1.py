import json
import os

import pytest

import broker
from account_entry_capacity import ACCOUNT_ENTRY_CAPACITY_STATE_NAME
import account_entry_capacity as capacity_module


CLIENT_ORDER_ID = "ENT1-0123456789ABCDEF01234567"


@pytest.fixture(autouse=True)
def _windows_temp_storage_adapter(monkeypatch):
    """Keep Windows integration tests isolated; POSIX tests exercise real guards."""
    if os.name != "nt":
        return

    def open_temp(path, mode, **_kwargs):
        path.parent.mkdir(parents=True, exist_ok=True)
        return path.open(mode)

    def exists_temp(path, **_kwargs):
        return path.is_file()

    def write_temp(path, content, **_kwargs):
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.test-tmp")
        temporary.write_bytes(content)
        os.replace(temporary, path)

    monkeypatch.setattr(capacity_module, "open_paper_binary", open_temp)
    monkeypatch.setattr(capacity_module, "paper_file_exists", exists_temp)
    monkeypatch.setattr(
        capacity_module, "write_paper_bytes_atomically", write_temp
    )


class _Exchange:
    def __init__(
        self,
        *,
        open_orders=None,
        twap_open_orders=None,
        create_error=None,
        before_create=None,
    ):
        self.open_orders = list(open_orders or [])
        self.twap_open_orders = list(twap_open_orders or [])
        self.create_error = create_error
        self.before_create = before_create
        self.returned_client_order_id = CLIENT_ORDER_ID
        self.create_calls = []

    def fetch_open_orders(self, *, params=None):
        if isinstance(params, dict) and params.get("twap") is True:
            return list(self.twap_open_orders)
        return list(self.open_orders)

    def fetch_order(self, order_id, symbol):
        return {
            "id": order_id,
            "clientOrderId": CLIENT_ORDER_ID,
            "symbol": symbol,
            "side": "buy",
            "status": "closed",
        }

    def create_order(self, *args):
        self.create_calls.append(args)
        if self.before_create is not None:
            self.before_create()
        if self.create_error is not None:
            raise self.create_error
        return {
            "id": "EXCHANGE-ORDER-1",
            "status": "open",
            "clientOrderId": self.returned_client_order_id,
        }


def _install_authorities(monkeypatch, tmp_path, *, positions=None):
    monkeypatch.setattr(broker, "_broker_factual_writes_enabled", lambda: True)
    monkeypatch.setattr(broker, "CENTRAL_DATA_DIR", tmp_path)
    monkeypatch.setattr(broker, "BROKER_REAL_PILOT_MAX_OPEN_POSITIONS", 1)
    monkeypatch.setattr(
        broker,
        "_broker_rpg_v1_open_positions_count",
        lambda _exchange=None: positions
        or {"ok": True, "count": 0, "open_items": []},
    )
    real_capacity = broker.AccountEntryCapacityAttempt

    def temporary_capacity(attempt, **kwargs):
        kwargs.update(data_dir=tmp_path, data_root=tmp_path, require_mount=False)
        return real_capacity(attempt, **kwargs)

    monkeypatch.setattr(broker, "AccountEntryCapacityAttempt", temporary_capacity)

    monkeypatch.setattr(
        broker,
        "_broker_account_order_context",
        lambda *args: {"ok": True, "status": "CONTEXT_OK"},
    )
    monkeypatch.setattr(
        broker,
        "claim_account_client_order_send_authorization",
        lambda *_args, **_kwargs: {
            "ok": True,
            "send_allowed": True,
            "send_claimed": True,
            "status": "SEND_CLAIMED",
            "persistent": True,
            "client_order_id": CLIENT_ORDER_ID,
            "canonical_operation_id": "OP-1",
            "attempt_id": "signal:legacy/id",
            "attempt_sequence": 0,
            "attempt_identity_hash": "HASH-1",
            "attempt_disposition": "SEND_CLAIMED",
        },
    )
    monkeypatch.setattr(
        broker,
        "record_account_client_order_attempt_outcome",
        lambda *_args, **_kwargs: {
            "ok": True,
            "persistent": True,
            "id_released": False,
        },
    )


def _send(exchange, *, role=None):
    return broker._create_order_with_reserved_attempt(
        exchange,
        "BTC/USDT:USDT",
        "market",
        "buy",
        1,
        None,
        {"clientOrderId": CLIENT_ORDER_ID},
        client_order_id_reservation={"attempt_id": "ATTEMPT-1"},
        expected_reservation_roles={role or broker.ROLE_ENTRY},
        client_order_id_reservation_verifier=lambda *_args, **_kwargs: {
            "ok": True,
            "send_allowed": True,
            "status": "RESERVED_UNIQUE",
            "persistent": True,
            "client_order_id": CLIENT_ORDER_ID,
            "client_order_id_reserved": True,
            "client_order_id_unique": True,
            "canonical_operation_id": "OP-1",
            "attempt_id": "signal:legacy/id",
            "attempt_sequence": 0,
            "attempt_identity_hash": "HASH-1",
            "role": role or broker.ROLE_ENTRY,
            "symbol": "BTCUSDT",
            "side": "LONG",
        },
    )


def test_entry_send_persists_capacity_before_and_after_exchange_ack(
    monkeypatch, tmp_path
):
    _install_authorities(monkeypatch, tmp_path)

    def assert_reservation_was_durable_before_send():
        state = json.loads(
            (tmp_path / ACCOUNT_ENTRY_CAPACITY_STATE_NAME).read_text(
                encoding="utf-8"
            )
        )
        assert state["active"][0]["status"] == "SEND_STARTED"

    exchange = _Exchange(before_create=assert_reservation_was_durable_before_send)

    result = _send(exchange)

    assert result["sent"] is True
    assert result["entry_capacity_acknowledged"] is True
    assert result["entry_capacity"]["status"] == "ACCOUNT_ENTRY_CAPACITY_ACKNOWLEDGED"
    assert len(exchange.create_calls) == 1
    state = json.loads(
        (tmp_path / ACCOUNT_ENTRY_CAPACITY_STATE_NAME).read_text(encoding="utf-8")
    )
    assert state["active"][0]["status"] == "ACKNOWLEDGED"
    assert state["active"][0]["order_id"] == "EXCHANGE-ORDER-1"
    assert len(state["active"][0]["attempt_id"]) == 64
    assert ":" not in state["active"][0]["attempt_id"]


def test_entry_capacity_snapshot_failure_blocks_before_create_order(
    monkeypatch, tmp_path
):
    _install_authorities(
        monkeypatch,
        tmp_path,
        positions={"ok": False, "count": None},
    )
    exchange = _Exchange()

    result = _send(exchange)

    assert result["sent"] is False
    assert result["send_attempted"] is False
    assert result["status"] == "ACCOUNT_ENTRY_CAPACITY_AUTHORITY_ERROR"
    assert exchange.create_calls == []


def test_existing_account_position_exhausts_capacity_before_entry_send(
    monkeypatch, tmp_path
):
    _install_authorities(
        monkeypatch,
        tmp_path,
        positions={
            "ok": True,
            "count": 1,
            "open_items": [{"symbol": "BTCUSDT", "side": "LONG"}],
        },
    )
    exchange = _Exchange()

    result = _send(exchange)

    assert result["sent"] is False
    assert result["status"] == "ACCOUNT_ENTRY_CAPACITY_EXHAUSTED"
    assert result["entry_capacity"]["open_positions"] == 1
    assert exchange.create_calls == []


def test_open_twap_order_exhausts_capacity_before_entry_send(
    monkeypatch, tmp_path
):
    _install_authorities(monkeypatch, tmp_path)
    exchange = _Exchange(
        twap_open_orders=[
            {
                "id": "TWAP-1",
                "clientOrderId": "MANUAL-TWAP",
                "symbol": "ETH/USDT:USDT",
                "side": "buy",
            }
        ]
    )

    result = _send(exchange)

    assert result["sent"] is False
    assert result["status"] == "ACCOUNT_ENTRY_CAPACITY_EXHAUSTED"
    assert result["entry_capacity"]["risk_increasing_open_orders"] == 1
    assert exchange.create_calls == []


def test_conflicting_reduce_only_aliases_block_entry_send(monkeypatch, tmp_path):
    _install_authorities(monkeypatch, tmp_path)
    exchange = _Exchange(
        open_orders=[
            {
                "id": "ORDER-CONFLICT",
                "clientOrderId": "MANUAL-ORDER",
                "symbol": "ETH/USDT:USDT",
                "side": "buy",
                "reduceOnly": True,
                "info": {"reduceOnly": False},
            }
        ]
    )

    result = _send(exchange)

    assert result["sent"] is False
    assert result["status"] == "ACCOUNT_ENTRY_CAPACITY_EXHAUSTED"
    assert result["entry_capacity"]["risk_increasing_open_orders"] == 1
    assert exchange.create_calls == []


def test_capacity_state_write_failure_blocks_exchange_send(monkeypatch, tmp_path):
    _install_authorities(monkeypatch, tmp_path)
    exchange = _Exchange()
    monkeypatch.setattr(
        capacity_module,
        "write_paper_bytes_atomically",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("simulated")),
    )

    result = _send(exchange)

    assert result["sent"] is False
    assert result["status"] == "ACCOUNT_ENTRY_CAPACITY_AUTHORITY_ERROR"
    assert exchange.create_calls == []


def test_capacity_ack_write_failure_is_reported_as_reconciliation_required(
    monkeypatch, tmp_path
):
    _install_authorities(monkeypatch, tmp_path)
    exchange = _Exchange()
    original_write = capacity_module.write_paper_bytes_atomically
    calls = {"count": 0}

    def fail_ack_once(*args, **kwargs):
        calls["count"] += 1
        if calls["count"] == 2:
            raise OSError("simulated ack persistence failure")
        return original_write(*args, **kwargs)

    monkeypatch.setattr(capacity_module, "write_paper_bytes_atomically", fail_ack_once)

    result = _send(exchange)

    assert result["sent"] is True
    assert result["entry_capacity_acknowledged"] is False
    assert result["reconciliation_required"] is True
    assert result["entry_capacity_persistence_degraded"] is True
    state = json.loads(
        (tmp_path / ACCOUNT_ENTRY_CAPACITY_STATE_NAME).read_text(encoding="utf-8")
    )
    assert state["active"][0]["status"] == "UNKNOWN"


def test_entry_send_exception_keeps_unknown_capacity_reserved(
    monkeypatch, tmp_path
):
    _install_authorities(monkeypatch, tmp_path)
    exchange = _Exchange(create_error=TimeoutError("simulated timeout"))

    with pytest.raises(TimeoutError):
        _send(exchange)

    state = json.loads(
        (tmp_path / ACCOUNT_ENTRY_CAPACITY_STATE_NAME).read_text(encoding="utf-8")
    )
    assert state["active"][0]["status"] == "UNKNOWN"


def test_ack_identity_mismatch_keeps_entry_capacity_unknown(
    monkeypatch, tmp_path
):
    _install_authorities(monkeypatch, tmp_path)
    exchange = _Exchange()
    exchange.returned_client_order_id = "ENT1-DIFFERENT"

    result = _send(exchange)

    assert result["sent"] is True
    assert result["entry_capacity_acknowledged"] is False
    assert result["entry_capacity"]["status"] == "ACCOUNT_ENTRY_CAPACITY_UNKNOWN"
    state = json.loads(
        (tmp_path / ACCOUNT_ENTRY_CAPACITY_STATE_NAME).read_text(encoding="utf-8")
    )
    assert state["active"][0]["status"] == "UNKNOWN"


def test_non_entry_order_does_not_open_capacity_ledger(monkeypatch, tmp_path):
    _install_authorities(monkeypatch, tmp_path)
    exchange = _Exchange()

    result = _send(exchange, role=broker.ROLE_INITIAL_DISASTER_STOP)

    assert result["sent"] is True
    assert result["entry_capacity"] is None
    assert not (tmp_path / ACCOUNT_ENTRY_CAPACITY_STATE_NAME).exists()
