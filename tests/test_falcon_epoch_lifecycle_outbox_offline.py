"""Offline durability and retry contracts for the isolated Falcon lifecycle log."""

from __future__ import annotations

import json
import socket
import importlib.util
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

import paper_lifecycle
from falcon_paper_epoch_registry import build_epoch_disaster_stop


socket.socket.connect = lambda *_args, **_kwargs: (_ for _ in ()).throw(
    AssertionError("network access is forbidden in this test")
)
socket.socket.connect_ex = socket.socket.connect
socket.create_connection = socket.socket.connect


@pytest.fixture()
def epoch_outbox(tmp_path, monkeypatch):
    epoch_id = "falcon-outbox-test"
    positions_path = tmp_path / "paper_integrated_positions.json"
    log_path = tmp_path / "paper_lifecycle_log.jsonl"
    event = {
        "event": "TRADE_CLOSED",
        "paper_event": "PAPER_TRADE_CLOSED",
        "event_id": "lifecycle-event-1",
        "trade_id": "PAPER-1",
        "bot": "FALCON",
        "mode": "PAPER",
        "paper_epoch_id": epoch_id,
        "partial_fill": True,
    }
    position = {
        "trade_id": "PAPER-1",
        "bot": "FALCON",
        "mode": "PAPER",
        "paper_epoch_id": epoch_id,
        "status": "CLOSED",
        "_lifecycle_pending_events": [event],
    }
    positions_path.write_text(json.dumps([position]), encoding="utf-8")
    log_path.write_text("", encoding="utf-8")

    state_paths = {
        "paper_positions": positions_path,
        "lifecycle_log": log_path,
    }
    context = SimpleNamespace(
        epoch_id=epoch_id,
        state_path=lambda name: state_paths[name],
    )

    monkeypatch.setenv("CENTRAL_FALCON_PAPER_EPOCH_ID", epoch_id)
    monkeypatch.setenv("CENTRAL_FALCON_PAPER_EPOCH_SOURCE_COMMIT", "a" * 40)
    monkeypatch.setenv("CENTRAL_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(paper_lifecycle, "DATA_DIR", tmp_path)
    monkeypatch.setattr(
        paper_lifecycle,
        "_load_falcon_paper_epoch_context",
        lambda: (context, None),
    )
    monkeypatch.setattr(paper_lifecycle, "paper_data_mount_verified", lambda *_a, **_k: True)
    monkeypatch.setattr(paper_lifecycle, "paper_file_exists", lambda path: Path(path).is_file())
    monkeypatch.setattr(
        paper_lifecycle,
        "read_paper_text",
        lambda path, **_kwargs: Path(path).read_text(encoding="utf-8"),
    )

    def write_json(path, payload):
        Path(path).write_text(json.dumps(payload), encoding="utf-8")
        return True

    monkeypatch.setattr(paper_lifecycle, "_write_json", write_json)
    return positions_path, log_path, event


def test_epoch_lifecycle_log_failure_keeps_durable_outbox_and_retries(
    epoch_outbox, monkeypatch
):
    positions_path, log_path, event = epoch_outbox
    monkeypatch.setattr(paper_lifecycle, "_append_jsonl", lambda *_a, **_k: False)

    failed = paper_lifecycle.flush_falcon_paper_epoch_lifecycle_events()

    assert failed["ok"] is False
    assert failed["status"] == "FALCON_PAPER_EPOCH_LIFECYCLE_LOG_WRITE_FAILED"
    persisted = json.loads(positions_path.read_text(encoding="utf-8"))
    assert persisted[0]["_lifecycle_pending_events"] == [event]

    def append(path, payload):
        with Path(path).open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload) + "\n")
        return True

    monkeypatch.setattr(paper_lifecycle, "_append_jsonl", append)
    recovered = paper_lifecycle.flush_falcon_paper_epoch_lifecycle_events()

    assert recovered["ok"] is True
    assert recovered["flushed_count"] == 1
    assert json.loads(positions_path.read_text(encoding="utf-8"))[0].get(
        "_lifecycle_pending_events"
    ) is None
    assert [json.loads(line) for line in log_path.read_text("utf-8").splitlines()] == [event]


def test_epoch_lifecycle_log_retry_deduplicates_after_outbox_clear_failure(
    epoch_outbox, monkeypatch
):
    positions_path, log_path, event = epoch_outbox

    def append(path, payload):
        with Path(path).open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload) + "\n")
        return True

    monkeypatch.setattr(paper_lifecycle, "_append_jsonl", append)
    original_write = paper_lifecycle._write_json
    monkeypatch.setattr(paper_lifecycle, "_write_json", lambda *_a, **_k: False)

    partial = paper_lifecycle.flush_falcon_paper_epoch_lifecycle_events()

    assert partial["ok"] is False
    assert partial["status"] == "FALCON_PAPER_EPOCH_LIFECYCLE_OUTBOX_CLEAR_FAILED"
    assert json.loads(positions_path.read_text(encoding="utf-8"))[0][
        "_lifecycle_pending_events"
    ] == [event]
    assert len(log_path.read_text("utf-8").splitlines()) == 1

    monkeypatch.setattr(paper_lifecycle, "_write_json", original_write)
    retried = paper_lifecycle.flush_falcon_paper_epoch_lifecycle_events()

    assert retried["ok"] is True
    assert retried["flushed_count"] == 1
    assert len(log_path.read_text("utf-8").splitlines()) == 1
    assert json.loads(positions_path.read_text(encoding="utf-8"))[0].get(
        "_lifecycle_pending_events"
    ) is None


def test_concurrent_epoch_lifecycle_flush_appends_event_once(epoch_outbox, monkeypatch):
    positions_path, log_path, event = epoch_outbox

    def append(path, payload):
        with Path(path).open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload) + "\n")
        return True

    monkeypatch.setattr(paper_lifecycle, "_append_jsonl", append)
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(
            executor.map(
                lambda _index: paper_lifecycle.flush_falcon_paper_epoch_lifecycle_events(),
                range(2),
            )
        )

    assert all(result["ok"] is True for result in results)
    assert sum(result["flushed_count"] for result in results) == 1
    assert [json.loads(line) for line in log_path.read_text("utf-8").splitlines()] == [
        event
    ]
    assert json.loads(positions_path.read_text(encoding="utf-8"))[0].get(
        "_lifecycle_pending_events"
    ) is None


def test_epoch_lifecycle_replay_rejects_same_id_with_different_payload(
    epoch_outbox,
):
    positions_path, log_path, event = epoch_outbox
    # Python considers True == 1; canonical JSON comparison must not.
    conflicting_event = {**event, "partial_fill": 1}
    log_path.write_text(json.dumps(conflicting_event) + "\n", encoding="utf-8")

    result = paper_lifecycle.flush_falcon_paper_epoch_lifecycle_events()

    assert result["ok"] is False
    assert result["status"] == (
        "FALCON_PAPER_EPOCH_LIFECYCLE_OUTBOX_INVALID:ValueError"
    )
    assert json.loads(positions_path.read_text(encoding="utf-8"))[0][
        "_lifecycle_pending_events"
    ] == [event]
    assert [json.loads(line) for line in log_path.read_text("utf-8").splitlines()] == [
        conflicting_event
    ]


def test_epoch_mark_to_market_updates_snapshot_without_unbounded_log_events(
    epoch_outbox, monkeypatch
):
    positions_path, log_path, _event = epoch_outbox
    legacy_positions_path = positions_path.parent / "legacy-paper-positions.json"
    legacy_positions_path.write_text("[]", encoding="utf-8")
    monkeypatch.setattr(paper_lifecycle, "PAPER_POSITIONS_FILE", legacy_positions_path)
    position = {
        "trade_id": "PAPER-1",
        "bot": "FALCON",
        "mode": "PAPER",
        "paper_epoch_id": "falcon-outbox-test",
        "status": "OPEN",
        "symbol": "BTCUSDT",
        "side": "LONG",
        "entry_price": 100.0,
        "sl_initial": 90.0,
        "sl_current": 90.0,
        "tp50": 120.0,
    }
    # Epoch state uses the executor's canonical entry, never a legacy
    # entry_price alias. An ambiguous row must not be updated in place.
    positions_path.write_text(json.dumps([position]), encoding="utf-8")
    original = positions_path.read_bytes()
    denied = paper_lifecycle.update_paper_position_price(trade_id="PAPER-1", price=101.0)
    assert denied["ok"] is False
    assert denied["status"] == "PAPER_STATE_FILES_INVALID"
    assert positions_path.read_bytes() == original
    assert log_path.read_bytes() == b""

    position["entry"] = position.pop("entry_price")
    position.update(source="PAPER_EXECUTOR_INTEGRATED_V2", exchange_executor_called=False,
                    requested_qty=1.0, opened_at="16/12/2026 12:00:00")
    position["simulated_disaster_stop"] = build_epoch_disaster_stop(position)
    positions_path.write_text(json.dumps([position]), encoding="utf-8")

    # This unit test isolates the price outbox. The executor integration
    # suite exercises the complete state/latch/opening journal guard.
    import paper_executor_integrated

    monkeypatch.setattr(paper_executor_integrated, "epoch_snapshot_error", lambda *_: None)
    for price in (101.0, 102.0, 103.0, 104.0, 105.0):
        result = paper_lifecycle.update_paper_position_price(
            trade_id="PAPER-1", price=price
        )
        assert result["ok"] is True
        assert result["updated_count"] == 1
        assert result["events_count"] == 0
        assert result["events"] == []

    persisted = json.loads(positions_path.read_text(encoding="utf-8"))
    assert persisted[0]["last_price"] == 105.0
    assert persisted[0]["pnl_pct"] == 5.0
    assert persisted[0].get("_lifecycle_pending_events") is None
    assert log_path.read_text(encoding="utf-8") == ""


def test_epoch_lifecycle_outbox_recovers_from_persisted_files_after_module_reload(
    epoch_outbox, monkeypatch
):
    positions_path, log_path, event = epoch_outbox
    monkeypatch.setattr(paper_lifecycle, "_append_jsonl", lambda *_a, **_k: False)

    interrupted = paper_lifecycle.flush_falcon_paper_epoch_lifecycle_events()

    assert interrupted["ok"] is False
    assert json.loads(positions_path.read_text(encoding="utf-8"))[0][
        "_lifecycle_pending_events"
    ] == [event]

    spec = importlib.util.spec_from_file_location(
        "paper_lifecycle_process_restart_fixture", paper_lifecycle.__file__
    )
    assert spec is not None and spec.loader is not None
    restarted_module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(restarted_module)
    state_paths = {
        "paper_positions": positions_path,
        "lifecycle_log": log_path,
    }
    restarted_context = SimpleNamespace(
        epoch_id="falcon-outbox-test",
        state_path=lambda name: state_paths[name],
    )
    monkeypatch.setattr(restarted_module, "DATA_DIR", positions_path.parent)
    monkeypatch.setattr(
        restarted_module,
        "_load_falcon_paper_epoch_context",
        lambda: (restarted_context, None),
    )
    monkeypatch.setattr(restarted_module, "paper_data_mount_verified", lambda *_a, **_k: True)
    monkeypatch.setattr(
        restarted_module, "paper_file_exists", lambda path: Path(path).is_file()
    )
    monkeypatch.setattr(
        restarted_module,
        "read_paper_text",
        lambda path, **_kwargs: Path(path).read_text(encoding="utf-8"),
    )

    def write_json(path, payload):
        Path(path).write_text(json.dumps(payload), encoding="utf-8")
        return True

    def append_jsonl(path, payload):
        with Path(path).open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload) + "\n")
        return True

    monkeypatch.setattr(restarted_module, "_write_json", write_json)
    monkeypatch.setattr(restarted_module, "_append_jsonl", append_jsonl)

    recovered = restarted_module.flush_falcon_paper_epoch_lifecycle_events()

    assert recovered["ok"] is True
    assert recovered["flushed_count"] == 1
    assert [json.loads(line) for line in log_path.read_text("utf-8").splitlines()] == [event]
    assert json.loads(positions_path.read_text(encoding="utf-8"))[0].get(
        "_lifecycle_pending_events"
    ) is None


def test_oversized_lifecycle_log_fails_closed_without_clearing_outbox(
    epoch_outbox, monkeypatch
):
    positions_path, log_path, _event = epoch_outbox
    original_read = paper_lifecycle.read_paper_text

    def bounded_read(path, **kwargs):
        if Path(path) == log_path:
            assert kwargs.get("max_bytes") == 16 * 1024 * 1024
            raise OSError("PAPER_FILE_SIZE_LIMIT_EXCEEDED")
        return original_read(path, **kwargs)

    monkeypatch.setattr(paper_lifecycle, "read_paper_text", bounded_read)

    result = paper_lifecycle.flush_falcon_paper_epoch_lifecycle_events()

    assert result["ok"] is False
    assert result["status"] == "FALCON_PAPER_EPOCH_LIFECYCLE_OUTBOX_INVALID:OSError"
    persisted = json.loads(positions_path.read_text(encoding="utf-8"))
    assert len(persisted[0]["_lifecycle_pending_events"]) == 1
    assert log_path.read_text(encoding="utf-8") == ""
