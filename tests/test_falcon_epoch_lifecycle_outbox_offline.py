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
    opening = dict(
        trade_id="PAPER-1", idempotency_key="test-key", bot="FALCON", mode="PAPER",
        paper_epoch_id=epoch_id, status="OPEN", source="PAPER_EXECUTOR_INTEGRATED_V2",
        symbol="BTCUSDT", side="LONG", setup="OFFLINE_TEST", ny_date="2026-12-16",
        entry=100.0, sl_initial=90.0, sl_current=90.0, tp50=110.0, risk_pct=None,
        requested_qty=1.0, capital_allocated=100.0, raw_plan={"test": True},
        opened_at="16/12/2026 12:00:00", opened_epoch=1797422400.0,
        simulated_fill={"price": 100.0}, epoch_projection_sha256="a" * 64,
        exchange_executor_called=False, real_exchange_order_id=None,
        tp50_hit=False, breakeven=False, trailing_active=False,
    )
    opening["simulated_disaster_stop"] = build_epoch_disaster_stop(opening)
    position = dict(opening, status="CLOSED", close_reason="MANUAL_CLOSE",
                    closed_at="16/12/2026 12:01:00", closed_epoch=1797422460.0,
                    last_price=101.0, exit_price=101.0, pnl_pct=1.0, r_result=0.1)
    event = paper_lifecycle._build_lifecycle_event("PAPER_TRADE_CLOSED", position, opening, 101.0)
    event.update(event_id="lifecycle-event-1", partial_fill=True)
    position["_lifecycle_pending_events"] = [event]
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


@pytest.mark.parametrize("side,initial,mark,stop,delta", [
    ("LONG", 90.0, 120.0, 117.0, 1.0),
    ("SHORT", 110.0, 80.0, 83.0, -1.0),
])
@pytest.mark.parametrize("case", [
    "unchanged", "later-tightening", "regression", "same-tick-change",
    "later-regression", "ticker-only", "cycle-only", "missing-watermark",
    "false-activation", "close-disagrees", "close-weakened", "later-close",
    "pre-close-regression", "pre-close-reset", "pre-close-future", "same-cycle-close",
])
def test_trailing_protection_survives_outbox_recovery(
    epoch_outbox, monkeypatch, side, initial, mark, stop, delta, case,
):
    path, log, first = epoch_outbox
    opening = dict(first["before"], side=side, sl_initial=initial, sl_current=initial,
                   tp50=100.0 + 10 * delta)
    opening["simulated_disaster_stop"] = build_epoch_disaster_stop(opening)
    stamp = int(opening["opened_epoch"] * 1000) + 1000
    active = dict(opening, last_price=mark, sl_current=stop, tp50_hit=True,
                  tp50_price=mark, breakeven=True, trailing_active=True,
                  management_cycles=1, last_ticker_ms=stamp, pnl_pct=20.0, r_result=2.0)

    def transition(name, before, after):
        event = paper_lifecycle._build_lifecycle_event(name, after, before, after["last_price"])
        return dict(event, event_id=name)

    events = [transition(name, opening, active) for name in (
        "PAPER_TP50_HIT", "PAPER_BREAKEVEN_SET", "PAPER_TRAILING_STOP_SET",
    )]
    row = dict(active)
    if case.startswith("later-") or case == "cycle-only":
        row["management_cycles"] += 1
    if case.startswith("later-") or case == "ticker-only":
        row["last_ticker_ms"] += 1000
    if case in ("later-tightening", "later-close", "same-tick-change", "ticker-only", "cycle-only"):
        row["sl_current"] += delta
    if case in ("regression", "later-regression"):
        row["sl_current"] -= delta
    if case == "missing-watermark":
        events[-1]["after"].pop("last_ticker_ms")
    if case == "false-activation":
        events[-1] = transition("PAPER_TRAILING_STOP_SET", opening,
                                dict(active, trailing_active=False, sl_current=100.0))
    if "close" in case:
        previous = dict(row)
        row.update(status="CLOSED", close_reason="STOP_HIT", exit_price=stop,
                   last_price=stop, closed_epoch=1797422460.0, closed_at="16/12/2026 12:01:00",
                   management_cycles=row["management_cycles"] + 1,
                   last_ticker_ms=row["last_ticker_ms"] + 1000, pnl_pct=17.0, r_result=1.7)
        if case == "close-weakened":
            previous["sl_current"] += delta
        if case == "pre-close-regression":
            previous["sl_current"] -= delta
        if case == "pre-close-reset":
            previous.update(sl_current=100.0, trailing_active=False)
        if case == "pre-close-future":
            previous["last_ticker_ms"] += 2000
        if case == "same-cycle-close":
            row.update(management_cycles=1, last_ticker_ms=stamp, tp50_price=stop)
            previous = opening
            events = [transition(event["paper_event"], opening, row) for event in events]
        events.append(transition("PAPER_TRADE_CLOSED", previous, row))
        if case == "close-disagrees":
            row["sl_current"] += delta

    # Simulate interruption with a durable prefix and the whole queue retained.
    log.write_text(json.dumps(events[0]) + "\n", encoding="utf-8")
    row["_lifecycle_pending_events"] = events
    path.write_text(json.dumps([row]), encoding="utf-8")
    original = path.read_bytes(), log.read_bytes()
    valid = case in ("unchanged", "later-tightening", "later-close", "same-cycle-close")
    if not valid:
        monkeypatch.setattr(paper_lifecycle, "_append_jsonl", lambda *_: pytest.fail("invalid append"))
        monkeypatch.setattr(paper_lifecycle, "_write_json", lambda *_: pytest.fail("queue cleared"))
    else:
        def append(target, event):
            with target.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(event) + "\n")
            return True

        monkeypatch.setattr(paper_lifecycle, "_append_jsonl", append)
    for attempt in (1, 2):
        result = paper_lifecycle.flush_falcon_paper_epoch_lifecycle_events()
        assert result["ok"] is valid, result
        if valid:
            assert result["flushed_count"] == (len(events) if attempt == 1 else 0)
            assert [json.loads(line) for line in log.read_bytes().splitlines()] == events
            assert "_lifecycle_pending_events" not in json.loads(path.read_bytes())[0]
        else:
            assert original == (path.read_bytes(), log.read_bytes())


@pytest.mark.parametrize("side,initial,mark,stop,delta", [
    ("LONG", 90.0, 120.0, 117.0, 1.0),
    ("SHORT", 110.0, 80.0, 83.0, -1.0),
])
@pytest.mark.parametrize("case", ["logged", "pending", "foreign", "stronger", "wrong-fill",
                                  "partial", "disaster", "missing-tick", "duplicate", "peer"])
def test_manager_cannot_erase_trailing_conflict(
    epoch_outbox, monkeypatch, side, initial, mark, stop, delta, case,
):
    import paper_executor_integrated as executor

    path, log, first = epoch_outbox
    ctx, _ = paper_lifecycle._load_falcon_paper_epoch_context()
    opening = dict(first["before"], side=side, sl_initial=initial, sl_current=initial,
                   tp50=100.0 + 10 * delta)
    opening["simulated_disaster_stop"] = build_epoch_disaster_stop(opening)
    stamp = int(opening["opened_epoch"] * 1000) + 1000
    original = dict(opening, last_price=mark, sl_current=stop, tp50_hit=True,
                    tp50_price=mark, breakeven=True, trailing_active=True,
                    management_cycles=1, last_ticker_ms=stamp, pnl_pct=20.0, r_result=2.0)
    events = [
        dict(paper_lifecycle._build_lifecycle_event(name, original, opening, mark), event_id=name)
        for name in ("PAPER_TP50_HIT", "PAPER_BREAKEVEN_SET", "PAPER_TRAILING_STOP_SET")
    ]
    row = dict(original, sl_current=stop + (delta if case == "stronger" else -delta))
    if case == "foreign":
        events[-1]["paper_epoch_id"] = "foreign"
    if case == "wrong-fill":
        events[-1]["after"]["simulated_fill"] = {"price": 11.0}
    if case == "missing-tick":
        events[-1]["after"].pop("last_ticker_ms")
    if case == "duplicate":
        events.append(events[-1])
    if case == "pending":
        row["_lifecycle_pending_events"] = events
        events = events[:1]
    text = "".join(json.dumps(e) + "\n" for e in events)
    if case == "partial":
        text = text.rstrip()
    log.write_text(text, encoding="utf-8")
    # An unresolved sibling close may block settlement, not this trade's stop.
    peer = dict(opening, trade_id="PEER", idempotency_key="peer", status="CLOSED",
                close_reason="MANUAL_CLOSE", last_price=mark, exit_price=mark,
                closed_epoch=1797422460.0, closed_at="16/12/2026 12:01:00")
    peer["simulated_disaster_stop"] = build_epoch_disaster_stop(peer)
    rows = [row, peer] if case == "peer" else [row]
    path.write_text(json.dumps(rows), encoding="utf-8")
    baseline = path.read_bytes(), log.read_bytes()
    monkeypatch.setattr(paper_lifecycle, "PAPER_LIFECYCLE_ENABLED", True)
    monkeypatch.setattr(executor, "_paper_file_access_verified", lambda *_: True)
    monkeypatch.setattr(executor, "paper_file_exists", paper_lifecycle.paper_file_exists)
    monkeypatch.setattr(executor, "read_paper_text", paper_lifecycle.read_paper_text)
    monkeypatch.setattr(paper_lifecycle, "_append_jsonl", lambda *_: pytest.fail("invalid append"))

    def runtime(**_):
        rows = json.loads(path.read_bytes())
        batch = executor._falcon_paper_epoch_lifecycle_storage_state(ctx, rows)
        assert batch["ready"] is False
        return dict(ready=True, epoch_id=ctx.epoch_id, positions=rows,
                    lifecycle_log_ready=False, conflicting_trail_stops=batch["conflicting_trail_stops"])

    monkeypatch.setattr(executor, "_falcon_paper_epoch_runtime_state", runtime)

    def update(price, offset):
        result = paper_lifecycle.update_paper_position_price(
            trade_id=row["trade_id"], price=price, _falcon_manager_cycle=True,
            _ticker_ms=stamp + offset, _be_trigger_r=1.5, _trailing_stop=stop + 2 * delta,
        )
        assert result["ok"] is False

    update(mark + 3 * delta, 1)
    assert (path.read_bytes(), log.read_bytes()) == baseline
    price = stop + (0.5 if case == "stronger" else -0.5) * delta
    if case == "disaster":
        price = initial - delta
    update(price, 2)
    if case not in ("logged", "pending", "stronger", "disaster", "peer"):
        assert (path.read_bytes(), log.read_bytes()) == baseline
        return
    closed, *others = json.loads(path.read_bytes())
    assert others == rows[1:]
    assert closed["status"] == "CLOSED" and closed["exit_price"] == price
    assert closed["sl_current"] == row["sl_current"]
    assert closed["close_reason"] == ("PAPER_DISASTER_STOP" if case == "disaster" else "STOP_HIT")
    assert closed["_lifecycle_pending_events"][-1]["paper_event"] == "PAPER_TRADE_CLOSED"
    assert not paper_lifecycle.flush_falcon_paper_epoch_lifecycle_events()["ok"]
    assert log.read_bytes() == baseline[1]


@pytest.mark.parametrize("case", ["bad-tail", "foreign-origin", "duplicate-close", "bad-fill", "bad-log"])
def test_recovery_validates_entire_batch_before_writing(epoch_outbox, monkeypatch, case):
    from copy import deepcopy

    path, log, event = epoch_outbox
    rows = json.loads(path.read_bytes())
    queue = rows[0]["_lifecycle_pending_events"]
    if case == "bad-tail":
        queue.append(dict(event, event_id="other", position_id="foreign"))
    elif case == "foreign-origin":
        queue[0]["before"]["trade_id"] = "foreign"
    elif case == "duplicate-close":
        queue.append(dict(event, event_id="again"))
    elif case == "bad-fill":
        queue[0]["after"]["simulated_fill"]["price"] = 99.0
    else:
        foreign = deepcopy(event)
        foreign.update(event_id="other", trade_id="foreign")
        log.write_text(json.dumps(foreign) + "\n", encoding="utf-8")
    path.write_text(json.dumps(rows), encoding="utf-8")
    original = path.read_bytes(), log.read_bytes()
    monkeypatch.setattr(paper_lifecycle, "_append_jsonl", lambda *_: pytest.fail("invalid append"))
    monkeypatch.setattr(paper_lifecycle, "_write_json", lambda *_: pytest.fail("queue cleared"))
    for _ in range(2):
        result = paper_lifecycle.flush_falcon_paper_epoch_lifecycle_events()
        assert result["ok"] is False and result["flushed_count"] == 0
        assert original == (path.read_bytes(), log.read_bytes())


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
