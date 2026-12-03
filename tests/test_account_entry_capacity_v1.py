import json
import os
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from account_entry_capacity import (
    ACCOUNT_ENTRY_CAPACITY_STATE_NAME,
    AccountEntryCapacityAttempt,
)
import account_entry_capacity as capacity_module


@pytest.fixture(autouse=True)
def _windows_temp_storage_adapter(monkeypatch):
    """Exercise msvcrt locking with isolated Windows temp-file I/O."""
    if os.name != "nt":
        return

    def exists_temp(path, **_kwargs):
        if path.is_symlink():
            raise OSError("PAPER_SYMLINK_REJECTED")
        return path.is_file()

    def write_temp(path, content, **_kwargs):
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=str(path.parent), prefix=f".{path.name}.",
            suffix=".tmp", delete=False
        ) as handle:
            temporary = Path(handle.name)
            handle.write(content)
            handle.flush()
        try:
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)

    monkeypatch.setattr(capacity_module, "paper_file_exists", exists_temp)
    monkeypatch.setattr(
        capacity_module, "write_paper_bytes_atomically", write_temp
    )


def _attempt(name):
    return {
        "client_order_id": f"ENT1_{name}",
        "attempt_id": f"ATTEMPT_{name}",
        "symbol": "BTCUSDT",
        "side": "LONG",
    }


def _factory(
    tmp_path,
    name,
    *,
    positions=None,
    position_reader=None,
    orders=None,
    order_reader=None,
    capacity=1,
):
    positions = positions or {"ok": True, "count": 0, "open_items": []}
    orders = orders if orders is not None else []
    order_reader = order_reader or (
        lambda order_id, symbol: {"ok": False, "status": "ORDER_READ_UNAVAILABLE"}
    )
    return AccountEntryCapacityAttempt(
        _attempt(name),
        max_open_positions=capacity,
        position_snapshot_reader=position_reader or (lambda: positions),
        open_orders_snapshot_reader=lambda: {"ok": True, "orders": list(orders)},
        order_snapshot_reader=order_reader,
        data_dir=tmp_path,
        data_root=tmp_path,
        require_mount=False,
    )


def test_pre_send_release_clears_only_its_reserved_slot(tmp_path):
    with _factory(tmp_path, "ONE") as reservation:
        assert reservation.allowed is True
        assert reservation.result["status"] == "ACCOUNT_ENTRY_CAPACITY_RESERVED"
        assert reservation.release_pre_send() is True

    state = json.loads((tmp_path / ACCOUNT_ENTRY_CAPACITY_STATE_NAME).read_text())
    assert state == {"active": [], "version": "ACCOUNT_ENTRY_CAPACITY_V1"}


def test_unknown_send_survives_restart_and_blocks_new_identity(tmp_path):
    with _factory(tmp_path, "ONE") as reservation:
        assert reservation.allowed is True
        assert reservation.mark_unknown() is True
        assert reservation.result["status"] == "ACCOUNT_ENTRY_CAPACITY_UNKNOWN"

    with _factory(tmp_path, "TWO") as next_reservation:
        assert next_reservation.allowed is False
        assert next_reservation.result["status"] == "ACCOUNT_ENTRY_CAPACITY_EXHAUSTED"
        assert next_reservation.result["unresolved_entry_reservations"] == 1


def test_exact_terminal_order_and_flat_snapshots_release_capacity(tmp_path):
    positions = {"ok": True, "count": 0, "open_items": []}
    orders = []

    def read_order(order_id, symbol):
        return {
            "ok": True,
            "order": {
                "id": order_id,
                "clientOrderId": "ENT1_ONE",
                "symbol": "BTC/USDT:USDT",
                "side": "buy",
                "status": "closed",
                "filled": 0,
            },
        }

    with _factory(
        tmp_path,
        "ONE",
        positions=positions,
        orders=orders,
        order_reader=read_order,
    ) as reservation:
        assert reservation.allowed is True
        assert reservation.acknowledge(
            order_id="12345", returned_identity_matches=True
        ) is True

    with _factory(
        tmp_path,
        "TWO",
        positions=positions,
        orders=orders,
        order_reader=read_order,
    ) as next_reservation:
        assert next_reservation.allowed is True
        assert next_reservation.result["status"] == "ACCOUNT_ENTRY_CAPACITY_RESERVED"
        assert next_reservation.release_pre_send() is True


def test_filled_terminal_order_releases_after_post_terminal_flat_snapshot(
    tmp_path,
):
    def read_filled_order(order_id, _symbol):
        return {
            "ok": True,
            "order": {
                "id": order_id,
                "clientOrderId": "ENT1_ONE",
                "symbol": "BTC/USDT:USDT",
                "side": "buy",
                "status": "closed",
                "filled": 0.5,
            },
        }

    with _factory(tmp_path, "ONE") as first:
        assert first.allowed is True
        assert first.acknowledge(
            order_id="ORDER_ONE", returned_identity_matches=True
        ) is True

    empty = {"ok": True, "count": 0, "open_items": []}
    snapshots = iter((empty, empty))
    calls = []

    def read_positions():
        calls.append(True)
        return next(snapshots)

    with _factory(
        tmp_path,
        "TWO",
        positions=empty,
        position_reader=read_positions,
        order_reader=read_filled_order,
    ) as next_reservation:
        assert next_reservation.allowed is True
        assert next_reservation.result["status"] == "ACCOUNT_ENTRY_CAPACITY_RESERVED"
        assert next_reservation.result["unresolved_entry_reservations"] == 0
        assert len(calls) == 2
        assert next_reservation.release_pre_send() is True


def test_filled_terminal_order_remains_reserved_if_post_terminal_position_exists(
    tmp_path,
):
    def read_filled_order(order_id, _symbol):
        return {
            "ok": True,
            "order": {
                "id": order_id,
                "clientOrderId": "ENT1_ONE",
                "symbol": "BTC/USDT:USDT",
                "side": "buy",
                "status": "closed",
                "filled": 0.5,
            },
        }

    with _factory(tmp_path, "ONE") as first:
        assert first.allowed is True
        assert first.acknowledge(
            order_id="ORDER_ONE", returned_identity_matches=True
        ) is True

    empty = {"ok": True, "count": 0, "open_items": []}
    still_open = {
        "ok": True,
        "count": 1,
        "open_items": [{"symbol": "BTC/USDT:USDT", "side": "long"}],
    }
    snapshots = iter((empty, still_open))
    with _factory(
        tmp_path,
        "TWO",
        positions=empty,
        position_reader=lambda: next(snapshots),
        order_reader=read_filled_order,
    ) as next_reservation:
        assert next_reservation.allowed is False
        assert next_reservation.result["status"] == "ACCOUNT_ENTRY_CAPACITY_EXHAUSTED"
        assert next_reservation.result["open_positions"] == 1
        assert next_reservation.result["unresolved_entry_reservations"] == 1


def test_filled_terminal_order_post_snapshot_failure_fails_closed(tmp_path):
    def read_filled_order(order_id, _symbol):
        return {
            "ok": True,
            "order": {
                "id": order_id,
                "clientOrderId": "ENT1_ONE",
                "symbol": "BTC/USDT:USDT",
                "side": "buy",
                "status": "closed",
                "filled": 0.5,
            },
        }

    with _factory(tmp_path, "ONE") as first:
        assert first.allowed is True
        assert first.acknowledge(
            order_id="ORDER_ONE", returned_identity_matches=True
        ) is True

    empty = {"ok": True, "count": 0, "open_items": []}
    snapshots = iter((empty, {"ok": False, "count": None}))
    with _factory(
        tmp_path,
        "TWO",
        positions=empty,
        position_reader=lambda: next(snapshots),
        order_reader=read_filled_order,
    ) as next_reservation:
        assert next_reservation.allowed is False
        assert next_reservation.result["status"] == "ACCOUNT_ENTRY_CAPACITY_AUTHORITY_ERROR"

    state = json.loads((tmp_path / ACCOUNT_ENTRY_CAPACITY_STATE_NAME).read_text())
    assert len(state["active"]) == 1
    assert state["active"][0]["status"] == "ACKNOWLEDGED"


def test_filled_order_is_released_only_after_position_seen_then_flat(
    tmp_path,
):
    def read_filled_order(order_id, _symbol):
        return {
            "ok": True,
            "order": {
                "id": order_id,
                "clientOrderId": "ENT1_ONE",
                "symbol": "BTC/USDT:USDT",
                "side": "buy",
                "status": "closed",
                "filled": 0.5,
            },
        }

    with _factory(tmp_path, "ONE") as first:
        assert first.allowed is True
        assert first.acknowledge(
            order_id="ORDER_ONE", returned_identity_matches=True
        ) is True

    open_position = {
        "ok": True,
        "count": 1,
        "open_items": [{"symbol": "BTC/USDT:USDT", "side": "long"}],
    }
    with _factory(tmp_path, "TWO", positions=open_position) as occupied:
        assert occupied.allowed is False
        assert occupied.result["status"] == "ACCOUNT_ENTRY_CAPACITY_EXHAUSTED"

    with _factory(
        tmp_path, "THREE", order_reader=read_filled_order
    ) as after_close:
        assert after_close.allowed is True
        assert after_close.result["status"] == "ACCOUNT_ENTRY_CAPACITY_RESERVED"
        assert after_close.result["unresolved_entry_reservations"] == 0
        assert after_close.release_pre_send() is True


def test_open_position_or_non_reduce_open_order_consumes_capacity(tmp_path):
    open_position = {
        "ok": True,
        "count": 1,
        "open_items": [{"symbol": "BTC/USDT:USDT", "side": "long"}],
    }
    with _factory(tmp_path, "ONE", positions=open_position) as reservation:
        assert reservation.allowed is False
        assert reservation.result["status"] == "ACCOUNT_ENTRY_CAPACITY_EXHAUSTED"

    open_order = {
        "id": "789",
        "clientOrderId": "MANUAL_ENTRY",
        "symbol": "ETH/USDT:USDT",
        "side": "buy",
        "reduceOnly": False,
    }
    with _factory(tmp_path, "TWO", orders=[open_order]) as reservation:
        assert reservation.allowed is False
        assert reservation.result["risk_increasing_open_orders"] == 1


@pytest.mark.parametrize(
    ("positions", "capacity"),
    [
        ({"ok": True, "count": 0, "open_items": []}, 1),
        (
            {
                "ok": True,
                "count": 1,
                "open_items": [{"symbol": "BTC/USDT:USDT", "side": "long"}],
            },
            2,
        ),
    ],
)
def test_matching_entry_reservation_consumes_capacity_despite_reduce_only_label(
    tmp_path, positions, capacity
):
    with _factory(tmp_path, "ONE", capacity=capacity) as first:
        assert first.allowed is True
        assert first.acknowledge(
            order_id="ORDER_ONE", returned_identity_matches=True
        ) is True

    matching_entry_order = {
        "id": "ORDER_ONE",
        "clientOrderId": "ENT1_ONE",
        "symbol": "BTC/USDT:USDT",
        "side": "buy",
        "status": "open",
        "reduceOnly": True,
    }
    with _factory(
        tmp_path,
        "TWO",
        positions=positions,
        orders=[matching_entry_order],
        capacity=capacity,
    ) as next_attempt:
        assert next_attempt.allowed is False
        assert next_attempt.result["status"] == "ACCOUNT_ENTRY_CAPACITY_EXHAUSTED"
        assert next_attempt.result["unresolved_entry_reservations"] == 1


@pytest.mark.parametrize(
    ("direct", "nested", "expected_risk"),
    [
        (True, True, False),
        (True, False, True),
        (False, True, True),
        ("true", True, True),
    ],
)
def test_conflicting_or_malformed_reduce_only_aliases_consume_capacity(
    tmp_path, direct, nested, expected_risk
):
    order = {
        "id": "789",
        "clientOrderId": "MANUAL-ORDER",
        "symbol": "ETH/USDT:USDT",
        "side": "buy",
        "reduceOnly": direct,
        "info": {"reduceOnly": nested},
    }
    with _factory(tmp_path, "ONE", orders=[order]) as reservation:
        assert reservation.result["risk_increasing_open_orders"] == int(
            expected_risk
        )
        assert reservation.allowed is (not expected_risk)


def test_malformed_order_info_cannot_override_reduce_only_evidence(tmp_path):
    order = {
        "id": "789",
        "clientOrderId": "MANUAL-ORDER",
        "symbol": "ETH/USDT:USDT",
        "side": "buy",
        "reduceOnly": True,
        "info": "malformed",
    }
    with _factory(tmp_path, "ONE", orders=[order]) as reservation:
        assert reservation.result["risk_increasing_open_orders"] == 1
        assert reservation.allowed is False


def test_incomplete_snapshots_fail_closed_without_creating_state(tmp_path):
    with _factory(tmp_path, "ONE", positions={"ok": False, "count": None}) as reservation:
        assert reservation.allowed is False
        assert reservation.result["status"] == "ACCOUNT_ENTRY_CAPACITY_AUTHORITY_ERROR"

    assert not (tmp_path / ACCOUNT_ENTRY_CAPACITY_STATE_NAME).exists()


@pytest.mark.skipif(
    os.name == "nt", reason="persistent mount verification is POSIX-specific"
)
def test_required_data_mount_rejects_ephemeral_temp_directory(tmp_path):
    reservation = AccountEntryCapacityAttempt(
        _attempt("ONE"),
        max_open_positions=1,
        position_snapshot_reader=lambda: {
            "ok": True,
            "count": 0,
            "open_items": [],
        },
        open_orders_snapshot_reader=lambda: {"ok": True, "orders": []},
        order_snapshot_reader=lambda *_args: {"ok": False},
        data_dir=tmp_path,
        data_root=tmp_path,
        require_mount=True,
    )

    with reservation:
        assert reservation.allowed is False
        assert reservation.result["status"] == "ACCOUNT_ENTRY_CAPACITY_AUTHORITY_ERROR"

    assert not (tmp_path / ACCOUNT_ENTRY_CAPACITY_STATE_NAME).exists()


def test_malformed_capacity_state_fails_closed(tmp_path):
    (tmp_path / ACCOUNT_ENTRY_CAPACITY_STATE_NAME).write_text("{}", encoding="utf-8")
    with _factory(tmp_path, "ONE") as reservation:
        assert reservation.allowed is False
        assert reservation.result["status"] == "ACCOUNT_ENTRY_CAPACITY_AUTHORITY_ERROR"


def test_malformed_position_observed_flag_fails_closed(tmp_path):
    (tmp_path / ACCOUNT_ENTRY_CAPACITY_STATE_NAME).write_text(
        json.dumps(
            {
                "version": "ACCOUNT_ENTRY_CAPACITY_V1",
                "active": [
                    {
                        **_attempt("ONE"),
                        "status": "UNKNOWN",
                        "order_id": "ORDER_ONE",
                        "position_observed": "yes",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    with _factory(tmp_path, "TWO") as reservation:
        assert reservation.allowed is False
        assert reservation.result["status"] == "ACCOUNT_ENTRY_CAPACITY_AUTHORITY_ERROR"


def test_concurrent_distinct_entries_can_reserve_only_one_slot(tmp_path):
    orders = []
    start = threading.Barrier(3)
    orders_lock = threading.Lock()

    def worker(name):
        start.wait(timeout=3)
        with _factory(tmp_path, name, orders=orders) as reservation:
            if not reservation.allowed:
                return reservation.result["status"]
            time.sleep(0.05)
            assert reservation.acknowledge(
                order_id=f"ORDER_{name}", returned_identity_matches=True
            ) is True
            with orders_lock:
                orders.append(
                    {
                        "id": f"ORDER_{name}",
                        "clientOrderId": f"ENT1_{name}",
                        "symbol": "BTC/USDT:USDT",
                        "side": "buy",
                        "reduceOnly": False,
                    }
                )
            return reservation.result["status"]

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(worker, "ONE")
        second = executor.submit(worker, "TWO")
        start.wait(timeout=3)
        results = [first.result(timeout=5), second.result(timeout=5)]

    assert sum(value == "ACCOUNT_ENTRY_CAPACITY_ACKNOWLEDGED" for value in results) == 1
    assert sum(value == "ACCOUNT_ENTRY_CAPACITY_EXHAUSTED" for value in results) == 1


@pytest.mark.skipif(__import__("os").name != "posix", reason="POSIX process lock coverage")
def test_flock_serializes_distinct_attempts_across_processes(tmp_path):
    import multiprocessing

    context = multiprocessing.get_context("fork")
    start = context.Barrier(3)
    result_queue = context.Queue()

    def worker(name):
        start.wait(timeout=5)
        with _factory(tmp_path, name) as reservation:
            result_queue.put(reservation.result["status"])
            if reservation.allowed:
                reservation.mark_unknown()

    first = context.Process(target=worker, args=("ONE",))
    second = context.Process(target=worker, args=("TWO",))
    first.start()
    second.start()
    start.wait(timeout=5)
    first.join(timeout=5)
    second.join(timeout=5)
    assert first.exitcode == 0
    assert second.exitcode == 0
    results = [result_queue.get(timeout=2), result_queue.get(timeout=2)]
    assert sum(value == "ACCOUNT_ENTRY_CAPACITY_RESERVED" for value in results) == 1
    assert sum(value == "ACCOUNT_ENTRY_CAPACITY_EXHAUSTED" for value in results) == 1
