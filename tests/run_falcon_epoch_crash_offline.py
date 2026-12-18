"""One or two independent simulated trades across an abrupt, post-write worker exit.

Linux only. Use a FRESH --mounted cold-start bwrap sandbox per case:
python -I -B tests/run_falcon_epoch_crash_offline.py CASE
Cases: control, position, seen, entry, closed, evaluated, outcome-log, stats.
Use integrity for the control plus in-memory outcome marker corruption.
Use opening-proof for in-memory execution changes mirrored in the opening log.
Use opening-http for the HTTP-only checks of the same mirrored changes.
Use receipt-gap to check stops and delayed settlement after a self-consistent
receipt contradicts the original opening marker. Restore only in this lab.
Use manifest-controls and manifest to challenge the existing ACTIVE loader
and authenticated health using inconsistent and ambiguous activation proofs.
Use manifest-boot-control and manifest-boot to repeat a source mismatch and
a hidden source mismatch at cold start on a disposable tmpfs with scanner.
Use prepared-controls and prepared to check preflight in isolation without activation.
Use framing-http for a missing final newline in each of three otherwise valid logs.
Use capacity-http for guarded byte limits and missing streams on the health aliases.
Use jsonl-{denial,lifecycle,outcome}-{full,half,nolf} to exit during an append
after two proven opens. Check stop service, file framing and cold replay.
Use jsonl-denial-limit or jsonl-denial-over to end a complete rejection at
16 MiB or one byte over after repeated, valid synthetic rejection records.
Suffixes staged/replaced are counterfactuals: substitute one atomic write only
inside this disposable test, then restart unmodified readers and writers.
Use overlap-append, overlap-replace, overlap-last and overlap-locked to hold
the second opening while a rejected plan targets the same executor log.
Use split-{staged,saved,over,slow,parallel} for a disposable alternative:
separate denial segments, never a substitute for the opening ledger. Only
the rejection destination is varied; managers and restart readers are unmodified.
Use witness-{before,after,staged,saved} to compare a durable refusal receipt
against a secondary audit projection, without repairing either one.
Use proof to check persisted evidence and both HTTP stats/health aliases without evaluation.
Use probe-evaluated, probe-outcome-log and probe-stats to examine intercepted
proposals before the first management cycle after a single interrupted stop.
Use trailing for LONG and SHORT across restarts, crossing both stops before a rebound.
Use trail-saved, trail-first or trail-last to crash with three durable events queued.
Use trail-data to reject untrusted indicators without losing price-based protection.
Use quotes for a bad ticker on one symbol, a valid stop on another and fresh recovery.
Use ordering to replay in-window quotes after a restart, then cross on a fresh tick.
Use scan-control, scan-position, scan-seen, scan-entry, scan-signals or scan-events
for a scanner-generated entry cut, two management cycles and a replay.
Use capture-staged and capture-saved to collect proposed scanner writes before
any destination receives them. This does not restore or admit any position.
Use capture-result for evaluator proposals after a scanner entry and a stop;
compare to the normal cold cycle without making the proposals available to it.
Use scan-position-unconfirmed, scan-reply-lost, scan-reply-mutated and
receipt-unconfirmed for missing or contradictory write acknowledgements.
Use scan-integrity for conflicting synthetic Redis views of one settled trade.
Use selectors to check the authenticated manual and sample-price routes.
Use readers to inspect all lifecycle and outcome GET aliases while a writer is paused.
Use missing-readers with no shared history, mixed-readers with unrelated old totals.
Use slow-reader, slow-log, slow-health, slow-state, slow-open, slow-entry-log or slow-lifecycle to pause HTTP during stops.
Prefix any closing cut with idle- to wait a cycle before the second stop.
Prefix control or any entry/closing cut with solo- for one trade and two cold
management cycles before replay. The oracle requires recovery without a second trade.
Also use solo-signals, solo-events and solo-lifecycle for the two simulated Redis
writes and the closing lifecycle log respectively.
No host volume; real WSGI startup, guarded Falcon manager and serialized entries.
No exchange order, network, actual Gunicorn listener or legacy reconciliation.
A nonzero exit is intentional if the candidate loses any stop or result.
"""
import json
import os
from contextlib import contextmanager
from pathlib import Path
import runpy
import subprocess
import sys
import time
from unittest.mock import patch

HERE = Path(__file__).resolve()
ROOT = Path("/data")
ENTRY_CUTS = ("position", "seen", "entry")
REDIS_CUTS = ("signals", "events")
EVIDENCE_GAPS = {
    "marker-gap": "paper_integrated_seen.json",
    "opening-gap": "paper_integrated_executor_log.jsonl",
    "receipt-gap": "paper_opening_receipt.json",
}
SCAN_CUTS = ("control", *ENTRY_CUTS, *REDIS_CUTS)
CLOSE_CUTS = ("closed", "evaluated", "outcome-log", "stats")
TRAIL_CUTS = {"trail-saved": 0, "trail-first": 1, "trail-last": 3}
SLOW_READERS = {"slow-reader": "/outcome/stats", "slow-log": "/outcome/log", "slow-open": "/paper_integrated/open",
                "slow-entry-log": "/paper_integrated/log",
                "slow-lifecycle": "/paper_lifecycle/log",
                "slow-health": "/paper_integrated/health",
                "slow-state": "/paper_integrated/falcon_epoch/state"}
PROBES = ("probe-evaluated", "probe-outcome-log", "probe-stats")
CAPTURES = ("capture-staged", "capture-saved")
BOOT_PROOFS = ("manifest-boot-control", "manifest-boot")
RECOVERY_PROOFS = ("scan-redis-missing", "scan-redis-timeout", "scan-redis-late-loss", "scan-redis-denied",
                   "scan-redis-crash", "scan-redis-save-failed")
JSONL_CUTS = {f"jsonl-{source}-{boundary}": (source, boundary)
              for source in ("denial", "lifecycle", "outcome")
              for boundary in ("full", "half", "nolf", "staged", "replaced")}
for size_case in ("limit", "over"):
    JSONL_CUTS["jsonl-denial-" + size_case] = ("denial", size_case)
OVERLAP = ("overlap-append", "overlap-replace", "overlap-last", "overlap-locked")
WITNESS = ("witness-before", "witness-after", "witness-staged", "witness-saved")
SPLIT = ("split-staged", "split-saved", "split-over", "split-slow", "split-parallel", *WITNESS)
CONFIRMATION_CRASHES = ("confirm-crash", "confirm-prefix")
CONFIRMATION_RACES = ("confirm-race", "confirm-loss", "confirm-timeout", "confirm-local", *CONFIRMATION_CRASHES)
CASES = (*PROBES, *OVERLAP, *SPLIT, *CAPTURES, "capture-result", "normal-race", *CONFIRMATION_RACES,
         "manifest-controls", "manifest", *BOOT_PROOFS, "prepared-controls", "prepared",
         "control", "opening-proof", "opening-http", "framing-http", "capacity-http",
         "integrity", "proof", "trailing", "quotes", "ordering", "selectors", "receipt-only", "receipt-unconfirmed",
         "first-receipt", *EVIDENCE_GAPS,
         *ENTRY_CUTS, *CLOSE_CUTS, *JSONL_CUTS,
         "trail-data", "readers", *SLOW_READERS, "missing-readers", "mixed-readers", *TRAIL_CUTS,
         *("idle-" + s for s in CLOSE_CUTS),
         "scan-position-unconfirmed", "scan-reply-lost", "scan-reply-mutated",
         "scan-integrity", "scan-redis-race", *RECOVERY_PROOFS, *("scan-" + s for s in SCAN_CUTS),
         *("solo-" + s for s in ("control", *ENTRY_CUTS, *REDIS_CUTS, "lifecycle", *CLOSE_CUTS)))
SYMBOLS = ("BTCUSDT", "ETHUSDT")
INTERRUPTED = 73
INCOMPLETE = 74


def signal_for(ctx, symbol, *, short=False):
    from falcon_signal_identity import attach_falcon_signal_identity

    side = "SHORT" if short else "LONG"
    hi, lo = (105., 101.) if short else (99., 95.)
    return attach_falcon_signal_identity(
        dict(bot="FALCON", symbol=symbol, side=side, setup="FALCON15",
             timeframe="15m", ny_date="2026-12-16", entry=100., stop=hi if short else lo,
             tp50=90. if short else 110.,
             signal_ts=ctx.signal_candle_cutoff_ms + 86_400_000, risk_pct=1.,
             direction=side, range_start_ny="09:30", range_end_ny="09:45",
             range_minutes=15, range_high=hi, range_low=lo, execution_mode="PAPER"),
        birth_facts=dict(closed_candle_ts=ctx.signal_candle_cutoff_ms + 86_400_000,
                         closed_candle_high=101., closed_candle_low=99., closed_candle_close=100.,
                         orb_range_high=hi, orb_range_low=lo, orb_range_minutes=15,
                         orb_range_start_ny="09:30", orb_range_end_ny="09:45"),
    )


def interrupt_after(ctx, cut, symbols):
    """Install only during the operation selected by the parent, not earlier."""
    import paper_executor_integrated as ex
    import paper_lifecycle as lifecycle
    import outcome_evaluator as results

    module, fn, key = {
        "position": (ex, "_write_json", "paper_positions"),
        "seen": (ex, "_write_json", "paper_seen"),
        "entry": (ex, "_append_jsonl", "paper_log"),
        "closed": (lifecycle, "_write_json", "paper_positions"),
        "lifecycle": (lifecycle, "_append_jsonl", "lifecycle_log"),
        "trail-saved": (lifecycle, "_write_json", "paper_positions"),
        "trail-first": (lifecycle, "_append_jsonl", "lifecycle_log"),
        "trail-last": (lifecycle, "_append_jsonl", "lifecycle_log"),
        "evaluated": (results, "_write_json", "paper_positions"),
        "outcome-log": (results, "_append_jsonl", "outcome_log"),
        "stats": (results, "_write_json", "outcome_stats"),
    }[cut]
    write = getattr(module, fn)

    def write_then_exit(path, payload, **kwargs):
        ok = write(path, payload, **kwargs)
        if path == ctx.state_path(key) and (ok is True or (fn == "_append_jsonl" and ok is None)):
            saved = path.read_bytes()
            assert json.loads(saved.splitlines()[-1] if fn == "_append_jsonl" else saved) == payload
            rows = json.loads(ctx.state_path("paper_positions").read_bytes())
            assert len(rows) == len(symbols) and {p["symbol"] for p in rows} == set(symbols)
            assert sum(p["status"] == "CLOSED" for p in rows) == int(cut in CLOSE_CUTS or cut == "lifecycle")
            if cut == "lifecycle":
                assert payload["paper_event"] == "PAPER_TRADE_CLOSED" and payload["trade_id"] == rows[0]["trade_id"]
            if cut in TRAIL_CUTS:
                if not all(p.get("trailing_active") for p in rows):
                    return ok
                events = [json.loads(line) for line in ctx.state_path("lifecycle_log").read_bytes().splitlines()]
                if len(events) != 3 + TRAIL_CUTS[cut]:
                    return ok
                assert {r["side"]: r["sl_current"] for r in rows} == {"LONG": 117., "SHORT": 83.}
                pending = [e for r in rows for e in r.get("_lifecycle_pending_events", [])]
                assert len(pending) == 3 and events[3:] == pending[:TRAIL_CUTS[cut]]
                assert len({e["event_id"] for e in events + pending}) == 6
            print("CRASH_AFTER", cut, flush=True)
            os._exit(INTERRUPTED)
        return ok

    return patch.object(module, fn, write_then_exit)


def reject_invalid():
    from paper_executor_integrated import execute_paper_from_engine
    response = execute_paper_from_engine({"plan": {"payload": {"bot": "FALCON", "execution_mode": "PAPER"}}})
    assert not response["ok"] and response["payload"]["status"] == "PAPER_INVALID_PLAN"
    assert response["payload"]["exchange_executor_called"] is False
    return response["payload"]


def overlapping_entry(bot, ctx, entry, cut):
    """Only for this trial, compare append with two strategies for replacing the log."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    import paper_executor_integrated as executor
    from paper_state_storage import PAPER_STATE_LOCK, write_paper_bytes_atomically

    started, contended, completed = Event(), Event(), Event()
    log = ctx.state_path("paper_log")
    prefix = log.read_bytes()
    assert len(prefix.splitlines()) == 1
    append = executor.append_paper_text

    def write(path, content, *, encoding, **kwargs):
        assert path == log and content.endswith("\n")
        if json.loads(content)["event"] == "PAPER_INVALID_PLAN":
            if PAPER_STATE_LOCK.acquire(blocking=False):
                PAPER_STATE_LOCK.release()
                raise AssertionError("expected concurrent opening under lock")
            saved = path.read_bytes() if cut == "overlap-last" else None
            contended.set()
            if cut == "overlap-locked":
                with PAPER_STATE_LOCK:
                    write_paper_bytes_atomically(path, path.read_bytes() + content.encode(encoding))
            elif cut == "overlap-last":
                assert saved == prefix and completed.wait(10)
                assert len(path.read_bytes().splitlines()) == 2
                write_paper_bytes_atomically(path, saved + content.encode(encoding))
            else:
                append(path, content, encoding=encoding)
            return
        assert json.loads(content)["event"] == "PAPER_TRADE_OPENED"
        assert path.read_bytes() == prefix
        started.set()
        assert contended.wait(10)
        if cut in ("overlap-append", "overlap-replace"):
            rejected.result(timeout=10)
            assert path.read_bytes().startswith(prefix) and len(path.read_bytes().splitlines()) == 2
        if cut in ("overlap-append", "overlap-locked"):
            append(path, content, encoding=encoding, **kwargs)
        else:
            write_paper_bytes_atomically(path, prefix + content.encode(encoding))

    def reject_during_entry():
        assert started.wait(10)
        reject_invalid()

    with patch.object(executor, "append_paper_text", write), ThreadPoolExecutor(max_workers=1) as pool:
        rejected = pool.submit(reject_during_entry)
        result = bot._falcon_process_paper_entry_serialized(entry, {})
        completed.set()
        rejected.result(timeout=10)
    assert contended.is_set()
    return result


def split_receipts(ctx):
    """Independent test oracle, not used by the running application."""
    import hashlib
    from paper_state_storage import list_paper_files, read_paper_text

    count = size = 0
    for index, name in enumerate(list_paper_files(ctx.epoch_dir, suffix=".denials")):
        text = read_paper_text(ctx.epoch_dir / name, max_bytes=1024 * 1024)
        raw = text.encode("utf-8")
        assert name == f"{index:08d}-{hashlib.sha256(raw).hexdigest()}.denials"
        assert raw.endswith(b"\n")
        size += len(raw)
        for line in raw.splitlines():
            item = json.loads(line)
            assert item["event"] == "PAPER_INVALID_PLAN" and item["bot"] == "FALCON"
            assert item["paper_epoch_id"] == ctx.epoch_id and item["mode"] == "PAPER"
            assert item["payload"]["exchange_executor_called"] is False
            count += 1
    return count, size


def split_trial(ctx, cut, during_write=None):
    """Counterfactual only: keep diagnostic refusals away from proven openings."""
    import hashlib
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, Lock
    import paper_executor_integrated as executor
    from paper_state_storage import list_paper_files, write_paper_bytes_atomically

    log = ctx.state_path("paper_log")
    prefix = log.read_bytes()
    assert len(prefix.splitlines()) == (1 if cut == "split-parallel" else 2)
    assert not list_paper_files(ctx.epoch_dir, suffix=".denials")
    staged, resume = Event(), Event()
    serial = Lock()
    original = executor._append_jsonl

    def save(raw, *, probe=False):
        assert 0 < len(raw) <= 1024 * 1024
        index = len(list_paper_files(ctx.epoch_dir, suffix=".denials"))
        path = ctx.epoch_dir / f"{index:08d}-{hashlib.sha256(raw).hexdigest()}.denials"
        assert not path.exists()

        def checkpoint():
            assert not path.exists()
            if cut in ("split-staged", "witness-staged"):
                tmp, = ctx.epoch_dir.glob("." + path.name + ".*.tmp")
                assert tmp.read_bytes() == raw and log.read_bytes() == prefix
                print("SPLIT interrupted before publication", flush=True)
                os._exit(INTERRUPTED)
            if during_write:
                staged.set()
                assert resume.wait(20), "opening or management held up by unrelated audit I/O"

        write_paper_bytes_atomically(path, raw, after_temp_fsync=checkpoint if probe else None)
        assert path.read_bytes() == raw

    def separate(path, item, **kwargs):
        assert path == log and item["paper_epoch_id"] == ctx.epoch_id
        if item["event"] == "PAPER_TRADE_OPENED":
            assert cut == "split-parallel" and staged.is_set() and not resume.is_set()
            return original(path, item, **kwargs)
        assert item["event"] == "PAPER_INVALID_PLAN"
        raw = (json.dumps(item, ensure_ascii=False) + "\n").encode("utf-8")
        with serial:
            if cut in WITNESS:
                receipt = ctx.epoch_dir / "trial-00000000.receipt"
                assert not receipt.exists()
                proof = {
                    "format": "OFFLINE_REFUSAL_V1", "epoch": ctx.epoch_id,
                    "source": ctx.source_commit, "index": 0,
                    "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest(),
                    "record": raw.decode("utf-8"),
                }

                def before_receipt():
                    assert not receipt.exists()
                    if cut == "witness-before":
                        os._exit(INTERRUPTED)

                write_paper_bytes_atomically(receipt, json.dumps(proof).encode(), after_temp_fsync=before_receipt)
                assert json.loads(receipt.read_bytes()) == proof
                if cut == "witness-after":
                    os._exit(INTERRUPTED)
            if cut == "split-over":
                for _ in range(17):
                    save(raw * 1600)
            save(raw, probe=True)
        return True

    with patch.object(executor, "_append_jsonl", separate):
        if during_write:
            with ThreadPoolExecutor(max_workers=1) as pool:
                refusal = pool.submit(reject_invalid)
                try:
                    assert staged.wait(15)
                    result = during_write()
                    assert not refusal.done()
                    assert split_receipts(ctx) == (0, 0)
                finally:
                    resume.set()
                refusal.result(timeout=10)
            assert split_receipts(ctx)[0] == 1
            return result
        reject_invalid()
    assert log.read_bytes() == prefix
    count, size = split_receipts(ctx)
    print("SPLIT durable", count, "bytes", size, flush=True)
    assert count == (27201 if cut == "split-over" else 1)
    if cut == "split-over":
        assert size > 16 * 1024 * 1024
    os._exit(INTERRUPTED)


def witness_status(ctx, cut, count, pending):
    """Check the disposable audit copy, never auto-promote temp files."""
    import hashlib
    from paper_state_storage import list_paper_files, read_paper_text

    proof_path = ctx.epoch_dir / "trial-00000000.receipt"
    tmp = list(ctx.epoch_dir.glob(".trial-*.receipt.*.tmp"))
    assert len(tmp) == int(cut == "witness-before")
    if cut == "witness-before":
        assert not proof_path.exists() and not count
        return "UNPROVEN"
    proof = json.loads(read_paper_text(proof_path, max_bytes=16384))
    names = list_paper_files(ctx.epoch_dir, suffix=".denials")
    copy = read_paper_text(ctx.epoch_dir / names[0], max_bytes=16384).encode() if names else None

    def classify(fields, published):
        raw = fields["record"].encode("utf-8")
        if (fields["format"] != "OFFLINE_REFUSAL_V1" or fields["epoch"] != ctx.epoch_id
                or fields["source"] != ctx.source_commit or type(fields["index"]) is not int
                or fields["index"] != 0 or fields["bytes"] != len(raw)
                or fields["sha256"] != hashlib.sha256(raw).hexdigest()
                or not raw.endswith(b"\n") or raw.count(b"\n") != 1):
            return "CONFLICT"
        event = json.loads(raw)
        if (event["paper_epoch_id"] != ctx.epoch_id or event["bot"] != "FALCON"
                or event["mode"] != "PAPER" or event["event"] != "PAPER_INVALID_PLAN"
                or event["payload"]["status"] != event["event"]
                or event["payload"]["ok"] is not False
                or event["payload"]["exchange_executor_called"] is not False):
            return "CONFLICT"
        if published is None:
            return "COPY_PENDING"
        return "PROVEN" if published == raw else "CONFLICT"

    for key, damaged in (("epoch", "other"), ("source", "0"), ("index", False),
                         ("sha256", "0"), ("bytes", 1), ("record", proof["record"][:-1])):
        assert classify({**proof, key: damaged}, copy) == "CONFLICT"
    assert classify(proof, b"{}\n") == "CONFLICT"
    assert len(pending) == int(cut == "witness-staged")
    return classify(proof, copy)


def check_split(ctx, phase, cut, health, quotes):
    count, size = split_receipts(ctx)
    pending = list(ctx.epoch_dir.glob(".*.denials.*.tmp"))
    assert len(pending) == int(cut in ("split-staged", "witness-staged") and phase != "open")
    if pending:
        assert json.loads(pending[0].read_bytes())["event"] == "PAPER_INVALID_PLAN"
    expected = 27201 if cut == "split-over" else 1
    if cut in ("split-staged", "witness-staged", "witness-before", "witness-after"):
        expected = 0
    if phase == "open" and cut != "split-parallel":
        expected = 0
    assert count == expected
    if count == 27201:
        assert size > 16 * 1024 * 1024
    assert quotes == (2 if phase == "recover" else 0)
    entries = ctx.state_path("paper_log").read_bytes().splitlines()
    assert len(entries) == 2 and all(json.loads(e)["event"] == "PAPER_TRADE_OPENED" for e in entries)
    print("SPLIT", phase, "published", count, "temporary", len(pending),
          "admission", health["falcon_paper_epoch_admission_ready"], flush=True)
    if cut in WITNESS and phase != "open":
        status = witness_status(ctx, cut, count, pending)
        print("WITNESS", phase, status, flush=True)
        assert status == {"witness-before": "UNPROVEN", "witness-saved": "PROVEN"}.get(cut, "COPY_PENDING")
        return status == "PROVEN"
    return not pending


def check_entry_capacity(ctx, boundary):
    """Grow only a disposable rejection history, then use the normal executor."""
    import paper_executor_integrated as executor
    from paper_state_storage import write_paper_bytes_atomically

    path = ctx.state_path("paper_log")
    original = path.read_bytes()
    assert original.endswith(b"\n") and len(original.splitlines()) == 2
    reject_invalid()
    sample = path.read_bytes()
    assert sample.startswith(original)
    record = sample[len(original):]
    event = json.loads(record)
    assert record.endswith(b"\n") and event["event"] == "PAPER_INVALID_PLAN"
    assert event["paper_epoch_id"] == ctx.epoch_id
    ceiling = 16 * 1024 * 1024
    target = ceiling + int(boundary == "over")
    repeat, pad = divmod(target - len(sample) - len(record), len(record))
    assert repeat > 0 and json.loads(b" " * pad + record) == event
    write_paper_bytes_atomically(path, sample + b" " * pad + record * repeat)
    assert path.stat().st_size == target - len(record) < ceiling
    before = executor.paper_integrated_health()
    assert before["falcon_paper_epoch_admission_ready"] is True
    assert before["falcon_paper_epoch_entry_log_event_count"] == 3 + repeat
    prior = path.read_bytes()
    rejected = reject_invalid()
    raw = path.read_bytes()
    if boundary == "over":
        assert rejected["audit_persisted"] is False and raw == prior
        print("LOG_SIZE overflow refused, original intact", flush=True)
        os._exit(INTERRUPTED)
    assert len(raw) == target and raw.endswith(b"\n")
    assert raw[:-len(record)] == sample + b" " * pad + record * repeat
    final = json.loads(raw[-len(record):])
    assert final["event"] == "PAPER_INVALID_PLAN" and final["paper_epoch_id"] == ctx.epoch_id
    print("LOG_SIZE", boundary, "denials", repeat + 2, "bytes", len(raw),
          "last_append", len(record), "padding", pad, flush=True)
    os._exit(INTERRUPTED)


def interrupt_record(ctx, cut):
    """Model a persisted byte prefix, not an assertion about POSIX atomicity."""
    import paper_executor_integrated as executor
    import paper_lifecycle as lifecycle
    import outcome_evaluator as results

    source, boundary = JSONL_CUTS[cut]
    module, key, name = {
        "denial": (executor, "paper_log", "PAPER_INVALID_PLAN"),
        "lifecycle": (lifecycle, "lifecycle_log", "PAPER_TRADE_CLOSED"),
        "outcome": (results, "outcome_log", "PAPER_OUTCOME_EVALUATED"),
    }[source]
    append = module.append_paper_text

    if boundary in ("staged", "replaced", "half", "nolf"):
        import paper_state_storage as storage
        publish = storage.write_paper_bytes_atomically

        def check_publish(path, data, **kwargs):
            if path != ctx.state_path(key):
                return publish(path, data, **kwargs)
            original = path.read_bytes()
            assert data.startswith(original) and data.endswith(b"\n")
            event = json.loads(data[len(original):])
            assert event.get("paper_event", event.get("event")) == name
            assert event["paper_epoch_id"] == ctx.epoch_id

            def on_disk():
                tmp, = path.parent.glob("." + path.name + ".*.tmp")
                assert tmp.read_bytes() == data and path.read_bytes() == original
                if boundary in ("half", "nolf"):
                    length = len(data)-1 if boundary == "nolf" else (len(original)+len(data))//2
                    with tmp.open("r+b") as handle:
                        handle.truncate(length)
                        os.fsync(handle.fileno())
                    assert tmp.read_bytes() == data[:length] and path.read_bytes() == original
                if boundary != "replaced":
                    print("CRASH_AFTER", cut, "temporary only; original intact", flush=True)
                    os._exit(INTERRUPTED)

            publish(path, data, after_temp_fsync=on_disk)
            assert path.read_bytes() == data
            print("CRASH_AFTER", cut, "durable replacement", flush=True)
            os._exit(INTERRUPTED)

        return patch.object(storage, "write_paper_bytes_atomically", check_publish)

    def persist_prefix(path, content, *, encoding):
        assert path == ctx.state_path(key) and content.endswith("\n")
        event = json.loads(content)
        assert event["paper_epoch_id"] == ctx.epoch_id
        assert event.get("paper_event", event.get("event")) == name
        original = path.read_bytes()
        assert not original or original.endswith(b"\n")
        assert boundary == "full"
        piece = content
        append(path, piece, encoding=encoding)
        assert path.read_bytes() == original + piece.encode(encoding)
        print("CRASH_AFTER", cut, name, len(piece.encode(encoding)), "bytes", flush=True)
        os._exit(INTERRUPTED)

    return patch.object(module, "append_paper_text", persist_prefix)


def result_evidence(epoch_id, positions, events, stats):
    """Test-only: check completed synthetic trades, not an admission/retry decision."""
    import outcome_evaluator as evaluator

    def exact(value):
        return json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":"))

    try:
        closed = [p for p in positions if p["status"] == "CLOSED"]
        markers = stats["evaluated_closed_executions"]
        if not closed or len(events) != len(closed) or len(markers) != len(closed):
            return False
        if not evaluator._falcon_epoch_outcome_stats_are_valid(stats, epoch_id):
            return False
        expected = {}
        for row in closed:
            if not evaluator._is_falcon_paper_epoch_position(row, epoch_id) or row["outcome_evaluated"] is not True:
                return False
            identity = evaluator._closed_execution_identity(row)
            if not identity["ok"] or identity["has_alias_conflict"]:
                return False
            if (row["outcome_execution_key"] != identity["canonical_key"]
                    or row["outcome_execution_identity_kind"] != identity["identity_kind"]):
                return False
            key = identity["canonical_key"]
            if key in expected:
                return False
            expected[key] = evaluator._closed_execution_marker(row, identity)
        # Compare the entire regenerated record, not just the event ID.
        for marker in markers:
            if exact(marker) != exact(expected.pop(marker["canonical_key"])):
                return False
        return not expected and evaluator._falcon_epoch_outcome_records_reconcile(
            positions, stats, events, epoch_id)
    except (KeyError, ValueError, TypeError, AttributeError):
        return False


def probe_settlement(ctx, cut):
    """Cold, synthetic epoch only. Capture evaluator proposals; never apply them."""
    from contextlib import ExitStack
    import outcome_evaluator as evaluator
    import paper_executor_integrated as executor
    import paper_state_storage as storage

    positions, log, stats = (ctx.state_path(k) for k in ("paper_positions", "outcome_log", "outcome_stats"))
    def disk():
        return {p: p.read_bytes() for p in ctx.epoch_dir.iterdir() if p.is_file()}

    original = disk()
    row, = json.loads(original[positions])
    events = [json.loads(line) for line in original[log].splitlines()]
    totals = json.loads(original[stats])
    assert row["status"] == "CLOSED" and row["outcome_evaluated"] is True
    assert row["close_reason"] == "PAPER_DISASTER_STOP" and row["exit_price"] == 94.
    assert row["simulated_fill"]["exchange_order_sent"] is False
    assert len(events) == int(cut != "evaluated")
    assert len(totals["evaluated_closed_executions"]) == int(cut == "stats")
    assert result_evidence(ctx.epoch_id, [row], events, totals) is (cut == "stats")

    def proposal(view):
        reads, writes = set(), []
        read = storage.read_paper_text

        def sample(path, *args, **kwargs):
            if path in view:
                reads.add(path)
                return view[path]
            return read(path, *args, **kwargs)

        def replace(path, payload):
            assert path in (positions, stats)
            writes.append((path, json.dumps(payload, allow_nan=False)))
            return True

        def append(path, payload):
            assert path == log
            writes.append((path, json.dumps(payload, allow_nan=False) + "\n"))

        with ExitStack() as stack:
            for module in (storage, executor, evaluator):
                stack.enter_context(patch.object(module, "read_paper_text", sample))
            stack.enter_context(patch.object(evaluator, "_write_json", replace))
            stack.enter_context(patch.object(evaluator, "_append_jsonl", append))
            result = evaluator.evaluate_closed_paper_trades(epoch_only=True)
        assert disk() == original
        assert positions in reads
        return result, writes, reads

    base = {p: original[p].decode() for p in (positions, log, stats)}
    result, writes, reads = proposal(base)
    assert reads == set(base) and result["ok"] is True, result.get("status")
    assert result["evaluated_count"] == int(cut != "stats")
    expected = {"evaluated": [positions, log, stats], "outcome-log": [positions, stats], "stats": []}
    assert [p for p, _ in writes] == expected[cut]
    # Supply the intercepted proposal only to a second in-memory evaluation.
    after = dict(base)
    for path, text in writes:
        after[path] = after[path] + text if path == log else text
    proposed, = json.loads(after[positions])
    assert {k for k in row.keys() | proposed.keys() if row.get(k) != proposed.get(k)} <= {"outcome_evaluated_at"}
    recorded = [json.loads(line) for line in after[log].splitlines()]
    aggregate = json.loads(after[stats])
    assert result_evidence(ctx.epoch_id, [proposed], recorded, aggregate)
    assert len(recorded) == aggregate["global"]["trades"] == 1
    assert recorded[0]["outcome"]["trade_id"] == row["trade_id"]
    assert recorded[0]["outcome"]["exit_price"] == 94.
    repeated, retry, reads = proposal(after)
    assert reads == set(after) and repeated["ok"] and repeated["evaluated_count"] == 0 and not retry
    print("SETTLEMENT", cut, "proposed", len(writes), "event-appends", sum(p == log for p, _ in writes),
          "timestamp-changed", row["outcome_evaluated_at"] != proposed["outcome_evaluated_at"],
          "replay-writes", len(retry), flush=True)

    failed = []
    for field in ("outcome_execution_key", "outcome_execution_identity_kind", "outcome_version"):
        assert row[field] and row[field] != "mismatch"
        changed = dict(base)
        changed[positions] = json.dumps([{**row, field: "mismatch"}])
        attempt, planned, _ = proposal(changed)
        print("CONFLICT", cut, field, "ok", attempt["ok"], "writes", len(planned), flush=True)
        if attempt["ok"] is not False or planned:
            failed.append(field)
    assert not failed, ("inconsistent partial outcome accepted", failed)


def verify_result_identity(ctx, health, client, auth, *, proof_only=False):
    """Admission, reports, evaluation and stats must agree. Trap all evaluator writes."""
    from copy import deepcopy
    import outcome_evaluator as evaluator
    import paper_executor_integrated as executor
    import paper_state_storage as storage

    stats_path = ctx.state_path("outcome_stats")
    if proof_only:
        # Neither a missing shared ledger nor its unrelated health should
        # conceal a false positive in the aggregate fields of these GETs.
        with (ROOT / ctx.state_path("paper_positions").name).open("xb") as f:
            f.write(b"[]")
        with (ROOT / ctx.state_path("paper_seen").name).open("xb") as f:
            f.write(b"{}")
        check_lifecycle_http_proof(ctx, client, auth)
    original = stats_path.read_bytes()
    stats = json.loads(original)
    rows = json.loads(ctx.state_path("paper_positions").read_bytes())
    events = evaluator._read_falcon_paper_epoch_outcome_log(ctx.state_path("outcome_log"), ctx.epoch_id)
    first, second = stats["evaluated_closed_executions"]
    assert first["trade_id"] != second["trade_id"] and stats["global"]["trades"] == 2
    read = evaluator.read_paper_text
    before = {p: p.read_bytes() for p in ctx.epoch_dir.iterdir() if p.is_file()}
    bad = []
    def get(path):
        response = client.get(path, auth=auth)
        assert response.status_code == 200
        return response.get_json()

    samples = (
        ("valid", {}),
        ("wrong-key", {"canonical_key": "wrong"}),
        ("wrong-trade", {"trade_id": second["trade_id"]}),
        ("swapped-record", {"identity_record": second["identity_record"]}),
        ("incomplete-record", {"identity_record": {"bot": "FALCON"}}),
        ("wrong-kind", {"identity_kind": "wrong"}),
        ("wrong-version", {"version": "wrong"}),
        ("wrong-bot", {"identity_record": {**first["identity_record"], "bot": "OTHER"}}),
        ("wrong-count", {}),
        ("wrong-pnl", {}),
    )
    if proof_only:
        samples += tuple((case, {}) for case in (
            "position-key", "position-kind", "position-version", "position-missing",
            "event-version", "event-missing", "both-versions",
        ))
    for case, change in samples:
        sample = deepcopy(stats)
        positions, records = deepcopy(rows), deepcopy(events)
        if case in ("position-key", "position-kind"):
            field = "outcome_execution_key" if case == "position-key" else "outcome_execution_identity_kind"
            positions[0][field] = "wrong"
        if case in ("position-version", "both-versions"):
            positions[0]["outcome_version"] = "wrong"
        if case in ("event-version", "both-versions"):
            records[0]["version"] = "wrong"
        if case == "position-missing":
            positions[0].pop("outcome_version")
        if case == "event-missing":
            records[0].pop("version")
        sample["evaluated_closed_executions"][0].update(change)
        if case in {"wrong-count", "wrong-pnl"}:
            sample["global"]["trades" if case == "wrong-count" else "pnl_total_pct"] = 999
        assert (sample == stats and rows == positions and records == events) == (case == "valid")
        if positions == rows and records == events:
            assert result_evidence(ctx.epoch_id, rows, events, sample) is (case == "valid"), case
        reads = []

        def read_sample(path, *args, **kwargs):
            if proof_only and path == ctx.state_path("paper_positions"):
                return json.dumps(positions)
            if proof_only and path == ctx.state_path("outcome_log"):
                return "".join(json.dumps(event) + "\n" for event in records)
            if path == stats_path:
                reads.append(path)
                return json.dumps(sample)
            return read(path, *args, **kwargs)

        with patch.object(storage, "read_paper_text", read_sample), patch.object(
            executor, "read_paper_text", read_sample
        ), patch.object(evaluator, "read_paper_text", read_sample), patch.object(
            evaluator, "_write_json", return_value=True
        ) as write, patch.object(evaluator, "_append_jsonl", return_value=None) as append:
            if proof_only:
                for path in ("/outcome/log", "/outcome_evaluator/log"):
                    reads.clear()
                    assert client.get(path).status_code == 401
                    response = client.get(path + "?limit=1", auth=auth)
                    assert response.status_code == 200 and response.cache_control.no_store
                    view = response.get_json()
                    if view["ok"] is not (case == "valid"):
                        bad.append((case, path, "unexpected log confirmation", view["count"]))
                        continue
                    if case == "valid":
                        assert view["count"] == 1 and view["items"] == events[-1:]
                        assert view["falcon_paper_epoch_id"] == ctx.epoch_id
                        assert view["falcon_paper_epoch_count"] == 1 and view["legacy_count"] == 0
                        assert view["falcon_paper_epoch_outcomes_confirmed"] is True
                        assert view["runtime_admission_evaluated"] is False
                    else:
                        assert view["items"] is None and view["count"] is None
                        assert view.get("falcon_paper_epoch_outcomes_confirmed") is not True
                for path in ("/outcome/stats", "/outcome_evaluator/stats"):
                    reads.clear()
                    response = client.get(path, auth=auth)
                    assert reads and response.status_code == 200 and response.cache_control.no_store
                    view = response.get_json()
                    assert view["ok"] is (case == "valid"), (case, path)
                    if case == "valid":
                        assert view["stats"] == {"falcon_paper_epoch": stats}
                    else:
                        assert view["stats"] is None and "falcon_paper_epoch" not in view
                for path in ("/outcome/health", "/outcome_evaluator/health"):
                    reads.clear()
                    response = client.get(path, auth=auth)
                    assert reads and response.status_code == 200 and response.cache_control.no_store
                    data = response.get_json()
                    assert data["falcon_paper_epoch_routing_ready"] is (case == "valid"), (case, path)
                    if case == "valid":
                        assert data["falcon_paper_epoch_pending_evaluation"] == 0
                    else:
                        assert data["ok"] is False and data["falcon_paper_epoch_pending_evaluation"] is None
                for path in ("/paper_integrated/health", "/paper/integrated/health", "/paperintegratedhealth"):
                    assert client.get(path).status_code == 401
                    reads.clear()
                    reply = client.get(path, auth=auth)
                    assert reply.status_code == 200 and reads == [stats_path]
                    data = reply.get_json()
                    ready = data["falcon_paper_epoch_admission_ready"]
                    integrated = data["falcon_paper_epoch_runtime_integration_ready"]
                    pending = data["falcon_paper_epoch_pending_outcome"]
                    assert data["falcon_paper_epoch_id"] == ctx.epoch_id
                    assert data["falcon_paper_epoch_open_positions"] == 0
                    expected = case == "valid"
                    if (ready is not expected or integrated is not expected
                            or data["ok"] is not expected or data["admission_ready"] is not expected
                            or data["pending_outcome"] != pending
                            or (pending != 0 if expected else pending is not None)
                            or not reply.cache_control.no_store):
                        bad.append((case, path, ready, integrated, pending, reply.cache_control.no_store))
                for path in ("/paper_integrated/falcon_epoch/state", "/paper/integrated/falcon-epoch/state"):
                    assert client.get(path).status_code == 401
                    reads.clear()
                    reply = client.get(path, auth=auth)
                    assert reply.status_code == 200 and reply.cache_control.no_store and reads == [stats_path]
                    data = reply.get_json()
                    assert data["ok"] is True and data["runtime_admission_evaluated"] is False
                    assert data["positions"] == positions and data["open_positions"] == []
                    assert data["outcome_confirmed"] is (case == "valid"), (path, case)
                    assert data["pending_outcome"] == (0 if case == "valid" else None)
                write.assert_not_called()
                append.assert_not_called()
                continue
            # A stricter HTTP response must not mask the internal gate.
            web = health()
            assert reads
            reads.clear()
            h = executor.paper_integrated_health()
            assert reads
            reads.clear()
            try:
                executor.falcon_paper_epoch_report_snapshot(ctx.epoch_id)
                report = True
            except ValueError:
                report = False
            assert reads
            reads.clear()
            routing = get("/outcome_evaluator/health")["falcon_paper_epoch_routing_ready"]
            assert reads
            reads.clear()
            view = get("/outcome_evaluator/stats")
            assert reads
            reads.clear()
            exposed = isinstance((view.get("stats") or {}).get("falcon_paper_epoch"), dict)
            result = evaluator.evaluate_closed_paper_trades(epoch_only=True)
            assert reads
            proposed = [c.args[1]["global"]["trades"] for c in write.call_args_list if c.args[0] == stats_path]
            accepted = (h["falcon_paper_epoch_admission_ready"], report, result["ok"], routing, view["ok"], exposed,
                        web["falcon_paper_epoch_admission_ready"])
            writes = write.call_count + append.call_count
            print("INTEGRITY", case, "internal/report/evaluation/routing/stats/exposed/http", accepted, "writes", writes,
                  "proposed-counts", proposed, flush=True)
            expected = case == "valid"
            if any(flag is not expected for flag in accepted) or writes:
                bad.append(case)
        assert stats_path.read_bytes() == original
    assert {p: p.read_bytes() for p in ctx.epoch_dir.iterdir() if p.is_file()} == before
    assert not bad, ("inconsistent result identity checks", bad)
    if proof_only:
        print("PROOF eleven GETs: healthy accepted; inconsistent samples refused", len(samples) - 1, flush=True)


def quote_gap(bot, ctx, cycles, feed, health, parser):
    """Run the real parser and manager against synthetic tickers, never a client request."""
    positions = ctx.state_path("paper_positions")
    original, = [r for r in json.loads(positions.read_bytes()) if r["symbol"] == SYMBOLS[0]]
    valid = feed.fetch_ticker.side_effect

    def damaged(case):
        pair = "BTC/USDT:USDT"
        raw = valid(pair)["info"]
        market = parser.market(pair)
        if case == "unknown-id":
            raw["symbol"] = "OTHER-USDT"
        elif case == "no-last":
            del raw["lastPrice"]
            raw.update(openPrice="100", priceChange="-6")
        elif case in ("preflight", "before-fill"):
            if case == "preflight":
                raw["closeTime"] = int((ROOT / "preflight-tick-ms").read_text(encoding="ascii"))
            else:
                raw["closeTime"] = int(original["opened_epoch"] * 1000) - 1
            assert 0 < time.time_ns() // 1_000_000 - raw["closeTime"] < 60_000
        elif case == "stale":
            raw["closeTime"] -= 600_000
        elif case == "future":
            raw["closeTime"] += 600_000
        elif case == "no-clock":
            del raw["closeTime"]
        elif case == "timeout":
            return None
        parsed = parser.parse_ticker(raw, market)
        if case in ("unknown-id", "no-last"):
            assert parsed["symbol"] == pair and parsed["last"] == 94.
        if case == "wrong-pair":
            parsed["symbol"] = "ETH/USDT:USDT"
        elif case == "boolean":
            parsed["last"] = True
        elif case == "nan":
            parsed["last"] = float("nan")
        elif case == "price-conflict":
            parsed["last"] = 93.
        elif case == "time-conflict":
            parsed["timestamp"] -= 1
        return parsed

    def fetch(pair):
        if pair != "BTC/USDT:USDT":
            return valid(pair)
        if bad is None:
            raise TimeoutError("synthetic-only")
        return bad

    feed.fetch_ticker.side_effect = fetch
    for i, case in enumerate(("preflight", "before-fill", "unknown-id", "no-last", "stale", "future", "no-clock",
                              "wrong-pair", "boolean", "nan", "price-conflict", "time-conflict", "timeout")):
        # Build and check the injected response outside safe_fetch_price's exception handler.
        bad = damaged(case)
        feed.fetch_ticker.reset_mock()
        cycles.run_once(bot, "management", bot.management_loop, bot.MANAGEMENT_SLEEP_SECONDS)
        h = health()
        rows = {r["symbol"]: r for r in json.loads(positions.read_bytes())}
        assert rows[SYMBOLS[0]] == original, case
        other = rows[SYMBOLS[1]]
        assert other["status"] == "CLOSED" and other["outcome_evaluated"] is True
        assert other["close_reason"] == "PAPER_DISASTER_STOP" and other["exit_price"] == 94.
        assert feed.fetch_ticker.call_count == (1 if i else 2)
        assert h["falcon_paper_epoch_open_positions"] == 1 and h["falcon_paper_epoch_pending_outcome"] == 0
        assert h["falcon_paper_epoch_manager_ready"] is h["falcon_paper_epoch_runtime_integration_ready"] is False
        assert "PAPER_PRICE_UNAVAILABLE" in h["falcon_paper_epoch_manager_status"]
        ok, decision = bot._falcon_process_paper_entry_serialized(signal_for(ctx, "SOLUSDT"), {})
        assert not ok and decision["status"] == h["falcon_paper_epoch_runtime_integration_status"]
        assert decision["send_attempted"] is decision["exchange_executor_called"] is False
        print("GAP", case, "stop preserved, second closed, new entry denied", flush=True)


def check_manual_selectors(ctx, client, auth):
    """With a valid, empty shared store, no bulk/sample write may target the epoch."""
    from paper_lifecycle import PAPER_POSITIONS_FILE

    assert PAPER_POSITIONS_FILE == ROOT / "paper_integrated_positions.json"
    with PAPER_POSITIONS_FILE.open("xb") as f:
        f.write(b"[]")

    def snapshot():
        return {p: p.read_bytes() for p in ctx.epoch_dir.iterdir() if p.is_file()}

    before = snapshot()
    for suffix in ("test_tp50", "test_close", "update"):
        compact = suffix.replace("_", "")
        routes = ("/paper_lifecycle/" + suffix, "/paper/lifecycle/" + suffix,
                  "/paperlifecycle" + compact, "/paper" + compact)
        for route in routes:
            bodies = ({},) if suffix != "update" else (
                {"price": 94.}, {"price": 94., "symbol": "BTCUSDT"},
                {"price": 94., "trade_id": False, "_falcon_manager_cycle": True},
            )
            for payload in bodies:
                reply = client.post(route, auth=auth, json=payload)
                assert reply.status_code == 200, (route, reply.status_code)
                result = reply.get_json()
                print("SELECTOR", route, result.get("status"), result.get("updated_count"), flush=True)
                assert snapshot() == before and PAPER_POSITIONS_FILE.read_bytes() == b"[]", route
                assert result["ok"] is False and result["updated_count"] == result["events_count"] == 0
                assert result["status"] == "FALCON_PAPER_EPOCH_EXACT_TRADE_ID_REQUIRED"

    positions = ctx.state_path("paper_positions")
    original = {row["symbol"]: row for row in json.loads(before[positions])}
    trade_id = original["ETHUSDT"]["trade_id"]
    reply = client.post("/paperupdate", auth=auth, json={"price": 102., "trade_id": trade_id})
    assert reply.status_code == 200
    result = reply.get_json()
    assert result["ok"] is True and result["updated_trade_ids"] == [trade_id]
    updated = {row["symbol"]: row for row in json.loads(positions.read_bytes())}
    assert updated["BTCUSDT"] == original["BTCUSDT"]
    assert updated["ETHUSDT"]["last_price"] == 102.
    assert PAPER_POSITIONS_FILE.read_bytes() == b"[]"
    print("SELECTOR exact-id one position updated", flush=True)


def delayed_open(bot, entry):
    """Model slow storage without sleeping or changing the manager's clock."""
    import paper_executor_integrated as executor

    guard = executor._paper_persistence_guard
    checks = []
    now_ms = time.time_ns() // 1_000_000

    def sample_during_probe():
        checks.append(True)
        if len(checks) == 2:
            (ROOT / "preflight-tick-ms").write_text(str(now_ms - 2500), encoding="ascii")
            clock.time.return_value = now_ms / 1000
        return guard()

    with (
        patch.object(executor, "time", wraps=time) as clock,
        patch.object(executor, "_paper_persistence_guard", side_effect=sample_during_probe),
    ):
        clock.time.return_value = now_ms / 1000 - 5
        response = bot._falcon_process_paper_entry_serialized(entry, {})
    assert len(checks) == 7 and (ROOT / "preflight-tick-ms").is_file()
    return response


def check_slow_reader(ctx, client, auth, run_cycle, route):
    """An authenticated diagnostic must not stall stops or return a torn result."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    import outcome_evaluator as evaluator
    import paper_executor_integrated as executor
    from paper_state_storage import PAPER_STATE_LOCK

    waiting, resume = Event(), Event()
    target = evaluator
    watched = ctx.state_path("outcome_stats")
    if route == SLOW_READERS["slow-entry-log"]:
        target = executor
        watched = ctx.state_path("paper_log")
    elif route == SLOW_READERS["slow-lifecycle"]:
        target = executor
        watched = ctx.state_path("lifecycle_log")
    elif route == SLOW_READERS["slow-open"]:
        target = executor
        watched = ctx.state_path("paper_positions")
        with (ROOT / ctx.state_path("paper_positions").name).open("xb") as f:
            f.write(b"[]")
        with (ROOT / ctx.state_path("paper_seen").name).open("xb") as f:
            f.write(b"{}")
    read = target.read_paper_text

    def pause(path, *args, **kwargs):
        raw = read(path, *args, **kwargs)
        if path == watched and not waiting.is_set():
            if route == SLOW_READERS["slow-entry-log"]:
                assert sum(json.loads(line)["event"] == "PAPER_TRADE_OPENED" for line in raw.splitlines()) == 2
            elif route == SLOW_READERS["slow-lifecycle"]:
                assert not raw
            elif route == SLOW_READERS["slow-open"]:
                assert [row["status"] for row in json.loads(raw)] == ["OPEN", "OPEN"]
            else:
                assert json.loads(raw)["evaluated_trade_ids"] == []
            waiting.set()
            assert resume.wait(15), "reader not released"
        return raw

    with patch.object(target, "read_paper_text", pause), ThreadPoolExecutor(max_workers=1) as pool:
        query = pool.submit(client.application.test_client().get, route, auth=auth)
        try:
            assert waiting.wait(5), "reader did not start"
            assert PAPER_STATE_LOCK.acquire(blocking=False), "diagnostic held the management lock during read"
            PAPER_STATE_LOCK.release()
            run_cycle()
            assert not query.done()
            rows = json.loads(ctx.state_path("paper_positions").read_bytes())
            assert len(rows) == 2 and all(row["close_reason"] == "PAPER_DISASTER_STOP" for row in rows)
            assert json.loads(ctx.state_path("outcome_stats").read_bytes())["global"]["trades"] == 2
        finally:
            resume.set()
        reply = query.result(timeout=5)
    assert reply.status_code == 503 and reply.cache_control.no_store
    assert reply.get_json() == {"ok": False, "status": "FALCON_PAPER_EPOCH_READ_BUSY"}
    fresh = client.get(route, auth=auth)
    assert fresh.status_code == 200 and fresh.cache_control.no_store
    data = fresh.get_json()
    if route == SLOW_READERS["slow-state"]:
        assert data["outcome_confirmed"] is True and data["open_positions"] == [] and data["count"] == 2
    elif route == SLOW_READERS["slow-lifecycle"]:
        assert data["ok"] and data["count"] == 2
        assert data["items"] == [json.loads(s) for s in ctx.state_path("lifecycle_log").read_bytes().splitlines()]
    elif route == SLOW_READERS["slow-open"]:
        assert data["ok"] is True and data["positions"] == [] and data["count"] == 0
    elif route == SLOW_READERS["slow-entry-log"]:
        items = [json.loads(line) for line in ctx.state_path("paper_log").read_bytes().splitlines()]
        assert data["ok"] and data["items"] == items[-20:] and data["falcon_paper_epoch_id"] == ctx.epoch_id
        for path in (route, "/paper/integrated/log", "/paperintegratedlog"):
            assert client.get(path).status_code == 401
            latest = client.get(path + "?limit=1", auth=auth)
            assert latest.status_code == 200 and latest.cache_control.no_store
            assert latest.get_json()["items"] == items[-1:]
    elif route == SLOW_READERS["slow-log"]:
        assert data["ok"] and data["count"] == data["falcon_paper_epoch_count"] == 2
        assert data["items"] == [json.loads(s) for s in ctx.state_path("outcome_log").read_bytes().splitlines()]
    elif route == SLOW_READERS["slow-health"]:
        assert data["falcon_paper_epoch_open_positions"] == 0 and data["falcon_paper_epoch_pending_outcome"] == 0
        assert data["falcon_paper_epoch_simulated_disaster_closes"] == 2
    else:
        assert data["stats"]["falcon_paper_epoch"]["global"]["trades"] == 2
    print("READERS delayed:", route, "both stops served, old result withheld, fresh retry", flush=True)


def check_lifecycle_recovery_order(ctx):
    """Read simulated log/queue views; never apply a repair to the crash image."""
    from contextlib import ExitStack
    import paper_executor_integrated as executor
    import paper_lifecycle as lifecycle
    import paper_state_storage as storage

    log, positions = ctx.state_path("lifecycle_log"), ctx.state_path("paper_positions")
    before = {p: p.read_bytes() for p in (log, positions)}
    rows = json.loads(before[positions])
    owner, = [row for row in rows if row.get("_lifecycle_pending_events")]
    queue = owner["_lifecycle_pending_events"]
    saved = [json.loads(line) for line in before[log].splitlines()]
    assert len(saved) == 4 and saved[-1] == queue[0]
    assert [e["paper_event"] for e in queue] == [
        "PAPER_TP50_HIT", "PAPER_BREAKEVEN_SET", "PAPER_TRAILING_STOP_SET",
    ]
    other = saved[:-1]
    read = storage.read_paper_text
    failed = []
    for case, events, pending, valid in (
        ("prefix", saved, queue, True),
        ("interleaved", [queue[0], *other], queue, True),
        ("missing-first", other + queue[1:2], queue, False),
        ("last-only", other + queue[2:], queue, False),
        ("hole", saved + queue[2:], queue, False),
        ("reversed", other + queue[1::-1], queue, False),
        ("published-reversed", other + queue[::-1], [], False),
        ("queue-reversed", other + queue, queue[::-1], False),
        ("stale-queue", other + queue, queue[:1], False),
    ):
        owner["_lifecycle_pending_events"] = pending
        views = {log: "".join(json.dumps(e) + "\n" for e in events), positions: json.dumps(rows)}

        def view(path, *args, **kwargs):
            return views[path] if path in views else read(path, *args, **kwargs)

        with ExitStack() as stack:
            for mod in (executor, lifecycle, storage):
                stack.enter_context(patch.object(mod, "read_paper_text", view))
            append = stack.enter_context(patch.object(lifecycle, "_append_jsonl", return_value=True))
            clear = stack.enter_context(patch.object(lifecycle, "_write_json", return_value=True))
            state = executor._falcon_paper_epoch_runtime_state()
            result = lifecycle.flush_falcon_paper_epoch_lifecycle_events()
        if (state.get("lifecycle_log_ready") is not valid or result.get("ok") is not valid
                or [c.args[1] for c in append.call_args_list] != (queue[1:] if valid else [])
                or clear.call_count != int(valid)):
            failed.append(case)
    assert all(p.read_bytes() == data for p, data in before.items())
    print("RECOVERY_ORDER unexpected", failed, flush=True)
    assert not failed, failed


def check_lifecycle_http_proof(ctx, client, auth):
    """No alias may certify a management view rejected by the executor."""
    from contextlib import ExitStack
    import paper_executor_integrated as executor
    import paper_lifecycle as lifecycle
    import paper_state_storage as storage

    log = ctx.state_path("lifecycle_log")
    positions = ctx.state_path("paper_positions")
    receipt = ctx.epoch_dir / "paper_opening_receipt.json"
    original = storage.read_paper_text
    before = {p: p.read_bytes() for p in ROOT.rglob("*") if p.is_file()}
    rows = json.loads(before[positions])
    events = [json.loads(line) for line in before[log].splitlines()]
    assert len(rows) == len(events) == 2
    failures = []
    for case in (
        "valid", "foreign-event", "duplicate-event", "lost-receipt", "wrong-fill",
        "first-owner", "other-setup", "other-fill", "other-position", "other-entry",
        "wrong-stop", "wrong-result", "no-before", "changed-tp", "nested-queue",
    ):
        def view(path, *args, **kwargs):
            text = original(path, *args, **kwargs)
            if path == log and case not in (
                "valid", "foreign-event", "duplicate-event", "lost-receipt", "wrong-fill",
            ):
                first, second = text.splitlines(True)
                event = json.loads(first)
                if case == "first-owner":
                    event["before"]["trade_id"] = events[1]["trade_id"]
                elif case == "other-setup":
                    event["before"]["raw_plan"]["payload"]["setup"] = "OTHER"
                elif case == "other-fill":
                    event["after"]["simulated_fill"]["price"] += 1000.0
                elif case == "other-position":
                    event["position_id"] = events[1]["trade_id"]
                elif case == "other-entry":
                    event["entry_price"] += 1000.0
                elif case == "wrong-stop":
                    event["initial_sl"] = True
                elif case == "wrong-result":
                    event["result"] = "WIN" if event["pnl_pct"] <= 0 else "LOSS"
                elif case == "no-before":
                    del event["before"]
                elif case == "changed-tp":
                    event["tp50"] = event["after"]["tp50"] = event["tp50"] + 1
                elif case == "nested-queue":
                    event["after"]["_lifecycle_pending_events"] = [events[1]]
                else:
                    raise AssertionError(case)
                return json.dumps(event) + "\n" + second
            if path == log and case == "foreign-event":
                return json.dumps(dict(events[0], trade_id="other")) + "\n" + text.splitlines(True)[1]
            if path == log and case == "duplicate-event":
                return text + text.splitlines(True)[-1]
            if path == receipt and case == "lost-receipt":
                return "{}"
            if path == positions and case == "wrong-fill":
                sample = json.loads(text)
                sample[-1]["simulated_fill"]["price"] += 10.0
                return json.dumps(sample)
            return text

        valid = case == "valid"
        with ExitStack() as stack:
            for module in (storage, executor, lifecycle):
                stack.enter_context(patch.object(module, "read_paper_text", view))
            state = client.get("/paper_integrated/falcon_epoch/state", auth=auth).get_json()
            if case in ("lost-receipt", "wrong-fill"):
                assert state["ok"] is False and state["positions"] is None
            elif state["outcome_confirmed"] is not valid:
                failures.append((case, "settlement"))
            if case not in ("valid", "lost-receipt", "wrong-fill"):
                assert state["positions"] == rows
                if state["pending_outcome"] is not None or not executor.epoch_snapshot_error(ctx, rows):
                    failures.append((case, "snapshot"))
            replies = diagnostic_reads(client, auth, lifecycle_only=True)
            for path, (kind, code, data, private, retry) in replies.items():
                assert code == 200 and private and retry is None, (case, path, code)
                if data["ok"] is not valid:
                    failures.append((case, path))
                    continue
                if kind == "management":
                    assert data["falcon_paper_epoch_routing_ready"] is valid
                    if valid:
                        assert data["open_positions"] == 0 and data["total_positions"] == 2
                    else:
                        assert data["open_positions"] is data["total_positions"] is None
                        assert data["falcon_paper_epoch_open_positions"] is None
                else:
                    field = "items" if kind == "transitions" else "positions"
                    if valid:
                        assert data[field] == (events if field == "items" else rows)
                    else:
                        assert data["count"] is data[field] is None
        assert before == {p: p.read_bytes() for p in ROOT.rglob("*") if p.is_file()}
        print("LIFECYCLE_HTTP", case, "unexpected", sum(c == case for c, _ in failures),
              "routes", len(replies), flush=True)
    assert not failures, (len(failures), failures[:2])


def diagnostic_reads(client, auth, *, lifecycle_only=False):
    paths = {
        "health": ("/outcome/health", "/outcome_evaluator/health"),
        "stats": ("/outcome/stats", "/outcome_evaluator/stats"),
        "outcomes": ("/outcome/log", "/outcome_evaluator/log"),
        "management": ("/paper_lifecycle/health", "/paper/lifecycle/health",
                       "/paperlifecyclehealth", "/paperhealth"),
        "positions": ("/paper_lifecycle/positions", "/paper/lifecycle/positions",
                      "/paperlifecyclepositions", "/paperpositions", "/paperopen"),
        "transitions": ("/paper_lifecycle/log", "/paper/lifecycle/log", "/paperlifecyclelog", "/paperlog"),
    }
    reader = client.application.test_client()
    result = {}
    for name, routes in paths.items():
        if lifecycle_only and name not in ("management", "positions", "transitions"):
            continue
        for route in routes:
            assert reader.get(route).status_code == 401, route
            response = reader.get(route, auth=auth)
            result[route] = (name, response.status_code, response.get_json(),
                             response.cache_control.no_store, response.headers.get("Retry-After"))
    assert len(result) == (13 if lifecycle_only else 19)
    return result


def check_reader_scope(ctx, client, auth, phase, mixed):
    """The shared ledger may be missing, not empty. Reads must not hydrate it."""
    from falcon_paper_epoch_registry import EPOCH_STATE_FILES

    def snapshot():
        return {p: p.read_bytes() for p in ROOT.rglob("*") if p.is_file()}

    def read(path):
        assert client.get(path).status_code == 401
        response = client.get(path, auth=auth)
        assert response.status_code == 200
        return response.get_json()

    legacy = {"global": {"trades": 37}, "by_bot": {"FALCON": {"trades": 11}},
              "evaluated_trade_ids": ["old-only"]}
    historical = ROOT / EPOCH_STATE_FILES["outcome_stats"]
    history_log = ROOT / EPOCH_STATE_FILES["outcome_log"]
    other = {"event": "PAPER_OUTCOME_EVALUATED", "outcome": {"bot": "DONKEY", "trade_id": "old-other"}}
    if mixed and phase == "open":
        with historical.open("x", encoding="utf8") as f:
            json.dump(legacy, f)
        with history_log.open("x", encoding="utf8") as f:
            for record in (other, {"outcome": {"bot": "FALCON", "trade_id": "old-only"}}):
                f.write(json.dumps(record) + "\n")
    for filename in EPOCH_STATE_FILES.values():
        assert (ROOT / filename).exists() == (mixed and filename in (historical.name, history_log.name)), filename
    before = snapshot()
    rows = json.loads(before[ctx.state_path("paper_positions")])
    stats = json.loads(before[ctx.state_path("outcome_stats")])
    closed = {p["trade_id"] for p in rows if p["status"] == "CLOSED"}
    opened = [p for p in rows if p["status"] == "OPEN"]
    assert len(rows) == 2 and len(closed) == (0 if phase == "open" else 2)
    assert set(stats["evaluated_trade_ids"]) == closed
    health = read("/paper_integrated/health")
    general = read("/paper_integrated/open")
    state = read("/paper_integrated/falcon_epoch/state")
    results = diagnostic_reads(client, auth)
    assert snapshot() == before
    view = results["/outcome/stats"][2]
    print("SCOPE", phase, "legacy", view.get("legacy_stats_status"), "global",
          (view.get("stats") or {}).get("global", {}).get("trades"), "epoch", len(closed),
          "shared-open", general.get("count"), "epoch-open", len(opened), flush=True)
    assert not health["ok"] and not health["admission_ready"] and not health["real_execution_enabled"]
    assert health["state_files_status"] == "PAPER_STATE_FILES_MISSING"
    assert health["falcon_legacy_history_quarantined"] and health["falcon_paper_epoch_runtime_integration_ready"]
    assert all(health[k] is None for k in ("open_positions", "closed_positions", "pending_outcome", "seen_count"))
    assert not general["ok"] and general["positions"] is general["count"] is None
    assert state["ok"] and state["positions"] == rows and state["open_positions"] == opened
    assert state["falcon_paper_epoch_id"] == ctx.epoch_id and state["pending_outcome"] == 0
    assert state["read_scope"] == "PERSISTED_EPOCH_LEDGER_ONLY" and not state["runtime_admission_evaluated"]
    for route, (name, code, data, private, retry) in results.items():
        assert code == 200 and private and retry is None, route
        if name in ("health", "management"):
            assert not data["ok"] and data["state_files_status"] == "PAPER_STATE_FILES_MISSING", route
            if name == "health":
                assert data["closed_positions"] is data["pending_evaluation"] is None
                assert data["falcon_paper_epoch_closed_positions"] == len(closed)
                assert data["falcon_paper_epoch_pending_evaluation"] == 0
            else:
                assert data["open_positions"] is data["total_positions"] is None
                assert data["falcon_paper_epoch_open_positions"] == len(opened)
        elif name == "positions":
            assert not data["ok"] and data["count"] is data["positions"] is None, route
        elif name == "stats":
            assert data["ok"] and data["stats"]["falcon_paper_epoch"] == stats
            assert data["falcon_paper_epoch_id"] == ctx.epoch_id
            assert data["runtime_admission_evaluated"] is False
            assert data["legacy_stats_status"] == ("OUTCOME_STATS_PRESENT" if mixed else "OUTCOME_STATS_MISSING")
            assert data["stats"] == {**(legacy if mixed else {}), "falcon_paper_epoch": stats}, route
            assert data["read_scope"] == ("SEPARATE_LEGACY_AND_FALCON_EPOCH_STATS" if mixed
                                           else "FALCON_EPOCH_STATS_ONLY")
        elif name == "outcomes":
            active = [json.loads(line) for line in before[ctx.state_path("outcome_log")].splitlines()]
            expected = ([other] if mixed else []) + active
            assert data["ok"] and data["items"] == expected and data["count"] == len(expected)
            assert data["falcon_paper_epoch_count"] == len(closed) and data["legacy_count"] == int(mixed)
            assert data["falcon_paper_epoch_id"] == ctx.epoch_id
            assert data["falcon_paper_epoch_outcomes_confirmed"] is True
            assert data["runtime_admission_evaluated"] is False
            page = read(route + "?limit=1")
            assert page["items"] == expected[-1:] and page["count"] == min(1, len(expected))
            assert page["falcon_paper_epoch_count"] == int(bool(active))
            assert page["legacy_count"] == int(mixed and not active)
            for value in ("0", "-3", "n/a"):
                limited = read(route + "?limit=" + value)
                assert limited["items"] == (expected if value == "n/a" else expected[-1:])
        else:
            assert data["ok"] and data["count"] == len(data["items"]) == len(closed), route
            assert all(e["paper_epoch_id"] == ctx.epoch_id for e in data["items"])
            assert {e.get("outcome", e)["trade_id"] for e in data["items"]} == closed
    assert snapshot() == before


def check_busy_readers(ctx, client, auth, run_cycle):
    """Pause the real evaluator after its first append, before writing stats."""
    from concurrent.futures import ThreadPoolExecutor
    import outcome_evaluator as evaluator
    from paper_state_storage import PAPER_STATE_LOCK

    legacy = ROOT / "paper_integrated_positions.json"
    with legacy.open("xb") as f:
        f.write(b"[]")
    append = evaluator._append_jsonl
    observed = {}

    def read_all():
        return diagnostic_reads(client, auth)

    def pause(path, payload):
        result = append(path, payload)
        if path == ctx.state_path("outcome_log") and not observed:
            assert PAPER_STATE_LOCK._is_owned()
            assert len(path.read_bytes().splitlines()) == 1
            assert json.loads(ctx.state_path("outcome_stats").read_bytes())["evaluated_trade_ids"] == []
            observed.update(pool.submit(read_all).result(timeout=15))
        return result

    with ThreadPoolExecutor(max_workers=1) as pool, patch.object(evaluator, "_append_jsonl", pause):
        run_cycle()
    assert len(observed) == 19
    exposed = [route for route, (_, code, data, private, retry) in observed.items()
               if code != 503 or data != {"ok": False, "status": "FALCON_PAPER_EPOCH_READ_BUSY"}
               or not private or retry != "1"]
    print("READERS busy", len(observed) - len(exposed), "of", len(observed),
          "http200", sum(v[1] == 200 for v in observed.values()),
          "ok", sum(v[2].get("ok") is True for v in observed.values()),
          "visible-events", observed["/outcome/log"][2].get("count"),
          "visible-pending", observed["/outcome/health"][2].get("falcon_paper_epoch_pending_evaluation"),
          flush=True)
    assert not exposed, exposed
    def snapshot():
        return {p.name: p.read_bytes() for p in ctx.epoch_dir.iterdir() if p.is_file()}

    def assert_unavailable():
        for route, (_, code, data, private, retry) in read_all().items():
            assert code == 503 and private and retry is None, route
            assert data == {"ok": False, "status": "FALCON_PAPER_EPOCH_READ_UNAVAILABLE"}, route

    before = snapshot()
    with patch.dict(os.environ, CENTRAL_FALCON_PAPER_EPOCH_ID="", CENTRAL_FALCON_PAPER_EPOCH_SOURCE_COMMIT=""):
        assert_unavailable()  # An existing directory alone still prohibits legacy fallback.
    with patch.dict(os.environ, CENTRAL_FALCON_PAPER_EPOCH_SOURCE_COMMIT=""):
        assert_unavailable()
    from main import _paper_file_stat

    def unavailable(path, **kwargs):
        if path == ctx.state_path("outcome_log"):
            raise FileNotFoundError("synthetic: active file absent")
        return _paper_file_stat(path, **kwargs)

    with patch("main._paper_file_stat", unavailable):
        assert_unavailable()
    print("READERS unavailable: 19 routes x 3 missing selectors or file", flush=True)
    settled = read_all()
    for route, (name, code, data, private, retry) in settled.items():
        assert code == 200 and data["ok"] and private and retry is None, route
        if name == "health":
            assert data["falcon_paper_epoch_closed_positions"] == 2
            assert data["falcon_paper_epoch_pending_evaluation"] == 0
        elif name == "stats":
            assert data["stats"]["falcon_paper_epoch"]["global"]["trades"] == 2
        elif name == "management":
            assert data["falcon_paper_epoch_open_positions"] == 0
        else:
            assert data["count"] == 2
    assert snapshot() == before and legacy.read_bytes() == b"[]"
    print("READERS settled", len(settled), "private; no anonymous reads", flush=True)


def solo_recovered(ctx, client, auth, phase, health):
    """A local evaluated flag alone does not prove the result reached the ledger."""
    def read(path):
        reply = client.get(path, auth=auth)
        assert reply.status_code == 200
        return reply.get_json()

    row, = json.loads(ctx.state_path("paper_positions").read_bytes())
    events = [json.loads(line) for line in ctx.state_path("outcome_log").read_bytes().splitlines()]
    stats = json.loads(ctx.state_path("outcome_stats").read_bytes())
    markers = stats["evaluated_trade_ids"]
    state = read("/paper_integrated/falcon_epoch/state")
    route = read("/outcome_evaluator/health")
    counts = read("/outcome_evaluator/stats")
    log = read("/outcome_evaluator/log")
    visible = (counts.get("stats") or {}).get("falcon_paper_epoch")
    ready = health["falcon_paper_epoch_runtime_integration_ready"]
    routing = route["falcon_paper_epoch_routing_ready"]
    complete = result_evidence(ctx.epoch_id, [row], events, stats)
    print("PROOF", phase, "complete", complete, flush=True)
    print("SOLO", phase, row["status"], "evaluated", row.get("outcome_evaluated"),
          "events/markers", len(events), len(markers), "state/pending", state["ok"], state["pending_outcome"],
          "routing/pending", routing, route["falcon_paper_epoch_pending_evaluation"],
          "stats/log", counts["ok"], log["ok"], "reason", health["falcon_paper_epoch_runtime_integration_status"],
          flush=True)
    if state["ok"]:
        assert state["positions"] == [row]
    if counts["ok"]:
        assert visible == stats
    if row["status"] == "CLOSED" and not complete:
        assert state["ok"] and state["outcome_confirmed"] is False and state["pending_outcome"] is None
        assert health["falcon_paper_epoch_pending_outcome"] is None
        assert health["falcon_paper_epoch_admission_ready"] is False
        assert counts["ok"] is False and counts["stats"] is None
        assert counts["status"] == "FALCON_PAPER_EPOCH_STATS_UNCONFIRMED"
        assert log["ok"] is False and log["items"] is None and log["count"] is None
        assert log["status"] == "FALCON_PAPER_EPOCH_OUTCOME_LOG_UNCONFIRMED"
        assert route["ok"] is False and routing is False
        assert route["falcon_paper_epoch_pending_evaluation"] is None
        assert route["falcon_paper_epoch_routing_status"] == "FALCON_PAPER_EPOCH_STATS_UNCONFIRMED"
    if log["ok"]:
        assert log["items"] == events
    return (complete and ready is True and health["falcon_paper_epoch_admission_ready"] is True
            and state["ok"] and state["open_positions"] == [] and state["pending_outcome"] == 0
            and health["falcon_paper_epoch_open_positions"] == health["falcon_paper_epoch_pending_outcome"] == 0
            and routing is True and route["falcon_paper_epoch_pending_evaluation"] == 0
            and counts["ok"] and log["ok"] and row["status"] == "CLOSED"
            and row["outcome_evaluated"] is True and markers == [row["trade_id"]]
            and len(events) == 1 and events[0]["outcome"]["trade_id"] == row["trade_id"]
            and stats["global"]["trades"] == 1)


@contextmanager
def projection_response(bot, **options):
    """Inject paired replies below the SDK, keeping both the command and response guards."""
    from base64 import b64encode
    from unittest.mock import Mock
    import httpx

    sample = Mock(**options)

    def respond(request):
        command, script, count, *keys = json.loads(request.content)
        assert command == "EVAL_RO" and count == 2
        assert keys == [bot.SIGNALS_KEY, bot.FALCON_PAPER_EPOCH_EVENTS_KEY]
        values = sample(script, keys=keys)
        if isinstance(values, list):
            values = [b64encode(v.encode()).decode() if isinstance(v, str) else v for v in values]
        return httpx.Response(200, json={"result": values})

    with httpx.Client(transport=httpx.MockTransport(respond)) as transport, patch.object(
        bot.redis._http._client, "_delegate", transport
    ):
        yield sample


def check_history_capacity(bot, signal, event, refusal):
    """Exercise actual per-epoch appenders; never replace even the synthetic store."""
    # Simulate CAS rejection for a changed key between read and mutation.
    # Neither a false success nor an independent SET is acceptable.
    with patch.object(bot, "bandwidth_redis_set", return_value=True) as blind, patch(
        "redis_bandwidth.submit_falcon_epoch_recovery_once", return_value=0
    ) as guarded:
        accepted = bot.redis_list_append(bot.EVENTS_KEY, refusal)
        print("DENIAL_RACE accepted", accepted, "blind", blind.call_count, "cas", guarded.call_count, flush=True)
        assert not accepted and not blind.called and guarded.call_count == 1
    base = json.dumps([event], ensure_ascii=False)
    # A positive reply alone is not evidence that the event survived.
    original = json.dumps([signal])
    for after in ([original, -1, base, -1], ["", -2, json.dumps([event, refusal], ensure_ascii=False), -1]):
        with projection_response(bot, side_effect=[[original, -1, base, -1], after]), patch(
            "redis_bandwidth.submit_falcon_epoch_recovery_once", return_value=1
        ) as acknowledged:
            assert bot.redis_list_append(bot.EVENTS_KEY, refusal) is False
            acknowledged.assert_called_once()
    size = len(json.dumps([event, refusal], ensure_ascii=False).encode())
    unexpected = []
    for case, fragment in (
        ("duplicate", r'"event_\u0074ype":"TRADE_BLOCKED"'),
        ("nested", '"data":{"id":1,"id":2}'),
        ("nan", '"test_number":NaN'),
        ("overflow", '"test_number":1e999'),
        ("new", None), ("count", None), ("bytes", None), ("signals", None), ("exact", None),
    ):
        key, item = bot.EVENTS_KEY, refusal
        raw = base if fragment is None else "[{" + fragment + "," + base[2:]
        if case == "new":
            item = dict(refusal, volume=float("inf"))
        if case == "signals":
            key, item, raw = bot.SIGNALS_KEY, signal, json.dumps([signal])
        with projection_response(bot, side_effect=[
            [original, -1, raw, -1], [original, -1, json.dumps([event, refusal], ensure_ascii=False), -1]
        ]), patch("redis_bandwidth.submit_falcon_epoch_recovery_once", return_value=1) as write, patch.object(
            bot, "bandwidth_redis_set", return_value=True
        ) as blind, patch.object(bot, "FALCON_EVENTS_MAX_COUNT", 1 if case == "count" else 2), patch.object(
            bot, "FALCON_EVENTS_MAX_SERIALIZED_BYTES", size - (case == "bytes") if case in ("bytes", "exact") else size * 2
        ):
            ok = bot.redis_list_append(key, item, max_len=1)
            blind.assert_not_called()
            if case == "exact":
                assert ok is True and write.call_count == 1
                args = write.call_args.kwargs["args"]
                assert args[:3] == [original, raw, ""] and args[4:] == ["1", "1"]
                assert json.loads(args[3]) == [event, refusal]
            elif ok is not False or write.call_count:
                unexpected.append(case)
    print("APPEND unexpected", unexpected, flush=True)
    assert not unexpected


def check_projection_samples(bot, ctx, records, health, client, auth):
    """Inspect fresh evidence, without entry, replay, or writes to the fixtures."""
    from copy import deepcopy

    signal_key = ctx.redis_key("falcon:signals")
    event_key = ctx.redis_key("falcon:events")
    signal, = json.loads(records[signal_key])
    event, = json.loads(records[event_key])
    from falcon_paper_epoch_sizing import epoch_entry_projections_match as matches
    row, = json.loads(ctx.state_path("paper_positions").read_bytes())
    assert matches(ctx, [row], [signal], [event])
    unbound = {k: v for k, v in row.items() if k != "epoch_projection_sha256"}
    # Isolate the retention check with repeated references: this predicate
    # consumes an already validated ordered ledger, not its disk parser.
    subset = matches(ctx, [unbound] + [row] * 5000, [signal] * 5000, [event] * 5000)
    unknown = matches(ctx, [unbound], [signal], [event])
    print("PROJECTION_SCOPE suffix", subset, "unbound", unknown, flush=True)
    assert not subset and not unknown
    assert signal["id"] == event["trade_id"] and signal["volume_rel"] == event["volume_rel"]
    assert event["event_type"] == "SIGNAL" and event["paper_executor_trade_id"] != event["trade_id"]
    # The epoch scanner can also record a risk refusal. It has no executor
    # identity. It must neither count as a fill nor hide a second acceptance.
    deny = dict(allowed=False, decision="DENY", status="FALCON_PAPER_ADMISSION_STATE_CHANGED",
                reasons=["FALCON_POSITION_ALREADY_OPEN"], warnings=[], sent=False,
                send_attempted=False, exchange_executor_called=False)
    refusal = bot.record_event("TRADE_BLOCKED", signal, dict(
        result="DENY", execution_decision=deny, reasons=deny["reasons"], warnings=[],
    ), _prepare_only=True)
    assert refusal and "paper_executor_trade_id" not in refusal
    check_history_capacity(bot, signal, event, refusal)
    decision = event["execution_decision"]
    overrides_signal = (
        {"context": {"execution_mode": "LIVE"}}, {"metadata": {"epoch_id": "foreign-epoch"}},
        {"execution_decision": dict(decision, allowed=1)},
        {"execution_decision": dict(decision, reconciliation_required=True)},
        {"execution_decision": dict(decision, status="DENY")},
        {"execution_decision": dict(decision, idempotency_key="another-epoch")},
        {"execution_decision": dict(decision, sent=True)}, {"execution_decision": None},
        {"paper_executor_trade_id": "another-trade"}, {"result": "DENY"}, {"risk_pct": True},
        {"context": {"positionSide": "SHORT" if event["side"] == "LONG" else "LONG"}},
        {"owner_type": "MANUAL_EXTERNAL"}, {"signal_id": "another-signal"},
        {"event_type": "OTHER"}, {"execution_decision": dict(decision, paper_notional_usdt=True)},
        {"execution_decision": dict(decision, paper_notional_usdt=11.0)},
    )
    invalid_accepted = []
    # A truncated display must not hide a contradiction just before the page.
    for path in ("/paper_integrated/falcon_epoch/events", "/paper/integrated/falcon-epoch/events"):
        for overrides in ({}, {"filled_qty": 1}, {"context": {"execution_mode": "LIVE"}},
                          {"execution_decision": dict(deny, status=" paper_accepted ")}):
            rows = [event, dict(refusal, **overrides), refusal]
            with patch.object(bot, "bandwidth_redis_get", return_value=json.dumps(rows)) as read:
                assert client.get(path).status_code == 401
                read.assert_not_called()
                response = client.get(path + "?limit=1", auth=auth)
                read.assert_called_once()
                assert read.call_args.args[1] == event_key and read.call_args.kwargs["no_cache"] is True
            assert "no-store" in response.headers["Cache-Control"]
            page = response.get_json()
            if overrides:
                assert response.status_code == 503 and page["ok"] is False and page["events"] is None
                assert page["status"] == "FALCON_PAPER_EPOCH_EVENT_IDENTITY_INVALID"
            else:
                assert response.status_code == 200 and page["ok"] is True and page["events"] == [refusal]
                assert page["runtime_admission_evaluated"] is False
        for index, override in enumerate(overrides_signal):
            rows = [dict(event, **override), refusal]
            with patch.object(bot, "bandwidth_redis_get", return_value=json.dumps(rows)):
                response = client.get(path + "?limit=1", auth=auth)
            page = response.get_json()
            if response.status_code != 503 or page.get("ok") is not False or page.get("events") is not None:
                invalid_accepted.append((path, index, response.status_code))
            else:
                assert page["status"] == "FALCON_PAPER_EPOCH_EVENT_IDENTITY_INVALID"
    assert not invalid_accepted, invalid_accepted
    print("SCOPE_HTTP routes=2 refused=", 2 * len(overrides_signal), flush=True)
    print("DENIAL_HTTP routes=2 refused=6 valid=2", flush=True)
    original = {p: p.read_bytes() for p in ctx.epoch_dir.iterdir() if p.is_file()}
    before = records.copy()
    accepted = []
    for case in ("valid", "other-epoch", "other-execution", "other-key", "other-stop",
                 "alias", "signal-volume", "event-volume", "both-volumes", "event-score",
                 "refusal", "inserted-refusal", "executor-denial", "relabel", "hidden-accept", "hidden-fill", "hidden-send",
                 "false-as-zero", "orphan-id", "bad-status", "other-reason", "unknown", "missing-type",
                 "context-order", "context-live", "nested-context", "nested-observation",
                 "foreign-order", "foreign-fill", "hidden-approval", "padded-approval", "empty-reason", "executor-alias",
                 "valid-again"):
        s, e = deepcopy((signal, event))
        if case == "other-epoch":
            e["paper_epoch_id"] = "synthetic-other"
        elif case == "other-execution":
            s["paper_executor_trade_id"] = "synthetic-other"
        elif case == "other-key":
            e["execution_decision"]["idempotency_key"] = "synthetic-other"
        elif case == "other-stop":
            e["stop"] -= 0.1
        elif case == "alias":
            e["trade_id"] = "synthetic-other"
        elif case == "event-score":
            e["score"] -= 1
        if case in ("signal-volume", "both-volumes"):
            s["volume_rel"] += 1
        if case in ("event-volume", "both-volumes"):
            e["volume_rel"] += 1
        history = [e]
        if case == "relabel":
            history.append(dict(e, event_type="TRADE_BLOCKED"))
        elif case == "hidden-accept":
            history.append(dict(refusal, execution_decision=e["execution_decision"]))
        elif case == "hidden-fill":
            history.append(dict(refusal, execution_decision=dict(deny, position_persisted=True)))
        elif case == "hidden-send":
            history.append(dict(refusal, execution_decision=dict(deny, sent=True)))
        elif case == "false-as-zero":
            history.append(dict(refusal, execution_decision=dict(deny, allowed=0)))
        elif case == "context-order":
            history.append(dict(refusal, context={"exchange_order_id": "synthetic"}))
        elif case == "context-live":
            history.append(dict(refusal, context={"execution_mode": "LIVE"}))
        elif case == "nested-context":
            history.append(dict(refusal, context={"hour": {"position_persisted": True}}))
        elif case == "nested-observation":
            history.append(dict(refusal, score=[{"simulated_fill": True}]))
        elif case == "foreign-order":
            history.append(dict(refusal, real_exchange_order_id="synthetic"))
        elif case == "foreign-fill":
            history.append(dict(refusal, filled_qty=0.5, fill_price=100))
        elif case == "hidden-approval":
            history.append(dict(refusal, decision="PAPER_ACCEPTED", status="PAPER_OPENED"))
        elif case == "padded-approval":
            history.append(dict(refusal, execution_decision=dict(deny, status=" paper_opened ")))
        elif case == "empty-reason":
            history.append(dict(refusal, execution_decision=dict(deny, reasons=[" "]), reasons=[" "]))
        elif case == "executor-alias":
            history.append(dict(refusal, paper_executor_called=True, idempotency_key="synthetic"))
        elif case == "orphan-id":
            history.append(dict(refusal, paper_executor_trade_id=event["paper_executor_trade_id"]))
        elif case == "bad-status":
            history.append(dict(refusal, execution_decision=dict(deny, status="PAPER_OPENED")))
        elif case == "other-reason":
            history.append(dict(refusal, reasons=["different"]))
        elif case == "executor-denial":
            status = "PAPER_DUPLICATE_BLOCKED"
            decision = dict(deny, status=status, reasons=[status], paper_executor_called=True)
            history.append(dict(refusal, execution_decision=decision, reasons=[status]))
        elif case == "unknown":
            history.append(dict(refusal, event_type="signal"))
        elif case == "missing-type":
            history.append({k: v for k, v in refusal.items() if k != "event_type"})
        elif case == "inserted-refusal":
            history = [refusal, e, refusal]
        elif case == "refusal":
            history = [e, refusal]
        valid = case in ("valid", "refusal", "executor-denial", "valid-again")
        assert (s, history) != (signal, [event]) or case in ("valid", "valid-again")
        sample = {signal_key: json.dumps([s]), event_key: json.dumps(history)}
        with projection_response(bot, return_value=[
            sample[signal_key], -1, sample[event_key], -1
        ]) as reads, patch.object(bot.redis, "get") as split_read:
            result = bot._falcon_epoch_entry_evidence(ctx)
        assert reads.call_count == 1 and reads.call_args.kwargs["keys"] == [signal_key, event_key]
        split_read.assert_not_called()
        assert result is None or result == (signal["paper_executor_trade_id"],)
        state = health()
        admitted = state["falcon_paper_epoch_admission_ready"]
        print("PROJECTION", case, "verified", result is not None, "admission", admitted, flush=True)
        if valid:
            assert result is not None and admitted is True
        elif result is not None or admitted is not False:
            accepted.append(case)
    # A valid Redis reply must not certify a different on-disk generation.
    import hashlib
    import paper_executor_integrated as executor
    from paper_state_storage import write_paper_bytes_atomically

    receipt = ctx.epoch_dir / "paper_opening_receipt.json"
    doc = json.loads(original[receipt])
    doc.pop("sha256")
    assert doc["status"] == "VERIFIED"

    def reseal(**changes):
        changed = dict(doc, **changes)
        digest = hashlib.sha256(executor._entry_bytes(changed)).hexdigest()
        return executor._entry_bytes(dict(changed, sha256=digest))

    # Coherent synthetic hashes are not a substitute for a PAPER binding.
    # Exercise the receipt parser without installing altered bytes on disk.
    assert doc["event_count"] == 1
    for target, change in (("signal", {"metadata": {"epoch_id": "foreign-epoch"}}),
                           ("event", {"context": {"execution_mode": "LIVE"}})):
        foreign = deepcopy(doc)
        foreign[target].update(change)
        digest = executor.epoch_projection_digest(foreign["signal"], foreign["event"])
        foreign["projection"] = digest
        foreign["opening"]["result"]["position"]["epoch_projection_sha256"] = digest
        foreign["event_sha256"] = hashlib.sha256(executor._entry_bytes([foreign["event"]])).hexdigest()
        ledger = [dict(row, epoch_projection_sha256=digest)]
        assert executor._epoch_opening_record_matches(foreign["opening"], ledger[0])
        for state in ("PENDING", "VERIFIED"):
            raw = reseal(**dict(foreign, status=state)).decode()
            with patch.object(executor, "read_paper_text", return_value=raw), patch.object(
                executor, "_write_json"
            ) as write, patch.object(executor, "_append_jsonl") as append:
                assert executor._read_receipt(ctx)["status"] == state
                try:
                    executor._recover_opening_prefix(ctx, ledger, {})
                except ValueError as exc:
                    assert str(exc) == "FALCON_PAPER_EPOCH_RECEIPT_MISMATCH"
                else:
                    raise AssertionError("foreign receipt passed the recovery gate")
                write.assert_not_called()
                append.assert_not_called()
    print("SCOPE_RECOVERY foreign_receipts=4 writes=0", flush=True)

    for case, path, replacement in (
        ("reverted", receipt, reseal(status="ACKNOWLEDGED")),
        ("replaced", receipt, reseal(before="a" * 64)),
        ("marker", ctx.state_path("paper_seen"), b"{}"),
        ("ledger", ctx.state_path("paper_positions"), b"[]"),
        ("epoch-latch", ctx.state_path("reconciliation_latch"), json.dumps(dict(
            json.loads(original[ctx.state_path("reconciliation_latch")]), reconciliation_required=True
        )).encode()),
    ):
        def change_during_sample(*args, **kwargs):
            assert not bot.PAPER_STATE_LOCK._is_owned()
            write_paper_bytes_atomically(path, replacement)
            return [before[signal_key], -1, before[event_key], -1]

        bot.HEALTH["falcon_paper_epoch_projection_checked_monotonic"] -= 301
        request = {"manager_count": 1} if path == receipt else {"proposed_event": event}
        try:
            with projection_response(bot, side_effect=change_during_sample) as reads, \
                    patch.object(bot.redis, "eval") as writes:
                observed = bot._falcon_epoch_entry_evidence(ctx, **request)
            assert reads.call_count == 1 and path.read_bytes() == replacement
            writes.assert_not_called()
        finally:
            write_paper_bytes_atomically(path, original[path])
        cached = bot.HEALTH["falcon_paper_epoch_projection_status"] == "VERIFIED"
        admitted = health()["falcon_paper_epoch_admission_ready"]
        print("SAMPLE_RACE", case, "verified", observed is not None, "cached", cached, "admission", admitted, flush=True)
        if observed is not None or cached or admitted is not False:
            accepted.append(case)
        assert bot._falcon_epoch_entry_evidence(ctx) == (row["trade_id"],)
        assert health()["falcon_paper_epoch_admission_ready"] is True
    # Same count and time window: only the same confirmed receipt may reuse
    # the manager's cache. A different receipt requires another paired read.
    with projection_response(bot, return_value=[
        before[signal_key], -1, before[event_key], -1,
    ]) as reads:
        assert bot._falcon_epoch_entry_evidence(ctx, manager_count=1) is True
        reads.assert_not_called()
        try:
            write_paper_bytes_atomically(receipt, reseal(before="b" * 64))
            assert bot._falcon_epoch_entry_evidence(ctx, manager_count=1) == (row["trade_id"],)
            reads.assert_called_once()
        finally:
            write_paper_bytes_atomically(receipt, original[receipt])
        assert bot._falcon_epoch_entry_evidence(ctx, manager_count=1) == (row["trade_id"],)
        assert reads.call_count == 2
    assert records == before
    assert {p: p.read_bytes() for p in ctx.epoch_dir.iterdir() if p.is_file()} == original
    assert not accepted, ("conflicting projections accepted", accepted)


def open_from_scanner(bot, ctx, cycles, cut, symbols):
    from contextlib import nullcontext
    import stat

    # Only the parent owns the anonymous witness. No application
    # path or recovery worker has this as a source of truth.
    issue = bot.analyze_symbol_setup
    fd = int(os.environ.pop("CQ_SCAN_WITNESS"))
    info = os.fstat(fd)
    assert fd > 2 and stat.S_ISREG(info.st_mode) and info.st_nlink == 0
    assert info.st_dev == os.stat("/tmp").st_dev and info.st_size == 0
    with os.fdopen(fd, "wb") as stream:
        def capture(symbol, setup, cfg, closed):
            signal = issue(symbol, setup, cfg, closed)
            if signal:
                if cut == "control":
                    # A projection must preserve observations not
                    # used as identity. Never submit the second signal.
                    from falcon_paper_epoch_sizing import build_falcon_paper_epoch_plan
                    other = closed.copy()
                    other.loc[other.index[-1], "volume"] *= 2
                    with patch.object(bot, "funnel_inc", return_value=None):
                        twin = issue(symbol, setup, cfg, other)
                    assert twin and twin["volume_rel"] != signal["volume_rel"]
                    params = dict(paper_epoch_id=ctx.epoch_id,
                                  signal_candle_cutoff_ms=ctx.signal_candle_cutoff_ms)
                    same_plan = (build_falcon_paper_epoch_plan(signal, **params)
                                 == build_falcon_paper_epoch_plan(twin, **params))
                    print("VOLUME", signal["volume_rel"], twin["volume_rel"],
                          "same-plan", same_plan, flush=True)
                assert stream.tell() == 0
                stream.write(json.dumps(signal, allow_nan=False).encode())
                stream.flush()
            return signal

        if sys.argv[1] in ("scan-position-unconfirmed", "scan-reply-lost", "scan-reply-mutated"):
            # Exercise the real writer; interrupt only after the scanner handles
            # a lost directory sync or an unusable reply from a completed write.
            import paper_executor_integrated as executor

            assert not json.loads(ctx.state_path("paper_positions").read_bytes())
            sync = os.fsync
            execute = executor.execute_paper_from_engine
            faults = []

            def lose_position_ack(fd):
                if not faults and stat.S_ISDIR(os.fstat(fd).st_mode):
                    rows = json.loads(ctx.state_path("paper_positions").read_bytes())
                    if rows:
                        faults.append(rows)
                        raise OSError("offline position directory fsync")
                return sync(fd)

            def damage_reply(*args, **kwargs):
                result = execute(*args, **kwargs)
                assert result["ok"]
                payload = result["payload"]
                faults.append([payload["position"]])
                if sys.argv[1] == "scan-reply-lost":
                    raise TimeoutError("offline reply lost")
                changed = dict(payload["position"], simulated_disaster_stop=None)
                return dict(result, payload=dict(payload, position=changed))

            fault = (patch.object(os, "fsync", lose_position_ack) if cut == "position"
                     else patch.object(executor, "execute_paper_from_engine", damage_reply))
            candles = bot.get_last_candles_by_symbol().copy()
            with patch.object(bot, "analyze_symbol_setup", capture), patch.object(
                bot, "exchange", cycles.public_feed()
            ), fault, patch.object(bot, "record_event", wraps=bot.record_event) as events:
                assert cycles.scan_once(bot, ROOT, ctx.signal_candle_cutoff_ms + 172_800_000) == 0
            assert len(faults) == 1 and len(faults[0]) == 1 and stream.tell() > 0
            assert faults[0] == json.loads(ctx.state_path("paper_positions").read_bytes())
            assert bot.get_last_candles_by_symbol() == candles
            assert not bot.HEALTH["last_error"], bot.HEALTH["last_error"]
            decision = bot.HEALTH["last_execution_decision"]
            assert decision["status"] == {
                "scan-position-unconfirmed": "PAPER_STATE_PERSISTENCE_FAILED",
                "scan-reply-lost": "FALCON_PAPER_EPOCH_EXECUTOR_FAILED:TimeoutError",
                "scan-reply-mutated": "FALCON_PAPER_EPOCH_EXECUTOR_RESULT_INVALID",
            }[sys.argv[1]], decision["status"]
            assert decision["reconciliation_required"] is True
            assert decision["position_persisted"] is None
            assert not decision["allowed"] and not decision["sent"] and decision["paper_executor_called"]
            assert bot.HEALTH["falcon_paper_epoch_runtime_integration_ready"] is False
            assert not executor.paper_integrated_health()["falcon_paper_epoch_admission_ready"]
            assert not any(call.args[0] == "TRADE_BLOCKED" for call in events.call_args_list)
            bot.safe_send_telegram.assert_not_called()
            print("UNCONFIRMED_POSITION_NO_DENIAL", sys.argv[1], flush=True)
            os._exit(INTERRUPTED)

        with patch.object(bot, "analyze_symbol_setup", capture), patch.object(
            bot, "exchange", cycles.public_feed()
        ), interrupt_after(ctx, cut, symbols) if cut in ENTRY_CUTS else nullcontext():
            assert cycles.scan_once(bot, ROOT, ctx.signal_candle_cutoff_ms + 172_800_000) == 1
        assert cut in ("control", "integrity") and stream.tell() > 0


def replay_from_scanner(bot, ctx, cycles, records, health):
    """Lose the candle memo, then separately exercise ledger idempotency."""
    state = health()
    if not state["falcon_paper_epoch_persistence_state_ready"]:
        try:
            bot.get_positions()
        except RuntimeError as exc:
            assert str(exc) == "FALCON_PAPER_EPOCH_STATE_UNAVAILABLE"
            print("SCAN_REPLAY blocked before candle read", flush=True)
            return
        raise AssertionError("scanner returned positions from unverified storage")

    ts = ctx.signal_candle_cutoff_ms + 172_800_000
    with patch.object(bot, "exchange", cycles.public_feed()):
        assert cycles.scan_once(bot, ROOT, ts) == 0
        records.pop(bot.LAST_CANDLES_KEY, None)
        assert cycles.scan_once(bot, ROOT, ts) == 0
    bot.safe_send_telegram.assert_not_called()
    if not state["falcon_paper_epoch_runtime_integration_ready"]:
        print("SCAN_REPLAY no second admission; integration unavailable", flush=True)
        return

    import paper_executor_integrated as executor
    row, = json.loads(ctx.state_path("paper_positions").read_bytes())
    plan = row["raw_plan"]
    assert plan["payload"]["signal_ts"] == ts
    assert bot.had_trade_today("BTCUSDT", "2026-12-17")
    with patch("falcon_paper_epoch_sizing.time", wraps=time) as clock:
        clock.time_ns.return_value = (ts + 900_001) * 1_000_000
        result = executor.execute_paper_from_engine(plan)
    denial = result["payload"]
    assert not result["ok"] and denial["status"] == "PAPER_DUPLICATE_BLOCKED", denial["status"]
    assert denial["exchange_executor_called"] is False
    assert denial["trade_id"] == row["trade_id"] and denial["idempotency_key"] == row["idempotency_key"]
    bot.safe_send_telegram.assert_not_called()
    print("SCAN_REPLAY no memo, same trade, no notification,", denial["status"], flush=True)


def check_opening_http(ctx, client, auth, rows, case):
    valid = case in ("valid", "cold")
    admitted = case == "valid"
    errors = []
    for kind, paths in (
        ("health", ("/paper_integrated/health", "/paper/integrated/health", "/paperintegratedhealth")),
        ("ledger", ("/paper_integrated/falcon_epoch/state", "/paper/integrated/falcon-epoch/state")),
        ("opened", ("/paper_integrated/open", "/paper/integrated/open", "/paperintegratedpositions",
                    "/paperintegratedopen", "/paper/integrated/positions")),
    ):
        for path in paths:
            assert client.get(path).status_code == 401, path
            response = client.get(path, auth=auth)
            data = response.get_json()
            assert response.status_code == 200, (case, path, response.status_code)
            expected = admitted if kind == "health" else valid
            if data["ok"] is not expected or not response.cache_control.no_store:
                errors.append((path, data["ok"], response.cache_control.no_store, data.get("admission_status")))
                continue
            if kind == "health":
                assert data["falcon_paper_epoch_id"] == ctx.epoch_id
                assert data["falcon_paper_epoch_entry_log_ready"] is valid
                assert data["falcon_paper_epoch_admission_ready"] is admitted
                assert data["falcon_paper_epoch_runtime_integration_ready"] is admitted
                assert data["admission_ready"] is admitted
                if valid:
                    assert data["open_positions"] == data["falcon_paper_epoch_open_positions"] == 2
                    assert data["falcon_paper_epoch_manager_ready"] is admitted
                    if not admitted:
                        assert data["admission_status"] == data["falcon_paper_epoch_runtime_integration_status"]
                else:
                    assert data["falcon_paper_epoch_pending_outcome"] is data["open_positions"] is None
                    assert data["falcon_paper_epoch_open_positions"] is None
            elif valid:
                assert data["positions"] == rows and data["count"] == 2
            else:
                assert data["count"] is data["positions"] is None
                assert data.get("outcome_confirmed") is not True
    print("OPENING_HTTP", case, "unverified responses", len(errors), "of 10", flush=True)
    return errors


def check_mirrored_openings(ctx, records, client, auth, *, warm_up=None):
    """Mirror execution changes; intercept the first lifecycle proposal before any write."""
    import paper_executor_integrated as executor
    import paper_lifecycle as lifecycle
    from falcon_paper_epoch_sizing import epoch_entry_projections_match

    def snapshot():
        return {p: p.read_bytes() for p in ctx.epoch_dir.iterdir() if p.is_file()}

    def mutate(row, case):
        if case in ("position-only", "quantity"):
            fill = row["simulated_fill"]
            fill["requested_quantity"] = fill["filled_quantity"] = 0.2
            row["requested_qty"] = row["simulated_disaster_stop"]["quantity"] = 0.2
        elif case == "fill-price":
            row["simulated_fill"]["price"] += 1e-12
        elif case == "fill-qty":
            row["simulated_fill"]["filled_quantity"] += 1e-14
        elif case == "bool-risk":
            row["risk_pct"] = True
        elif case == "qty-plan":
            row["raw_plan"]["requested_qty"] *= 2
        elif case == "stop":
            row["sl_initial"] = row["sl_current"] = row["simulated_disaster_stop"]["trigger_price"] = 90.
        elif case == "receipt":
            row["raw_plan"]["payload"]["signal_identity_receipt"]["sha256"] = "0" * 64
        elif case == "capital":
            row["capital_allocated"] *= 2
        elif case in ("risk", "tp50"):
            row["risk_pct" if case == "risk" else "tp50"] *= 2

    before = snapshot()
    positions = ctx.state_path("paper_positions")
    log = ctx.state_path("paper_log")
    initial = json.loads(before[positions])
    http_only = warm_up is not None
    if http_only:
        # A missing shared ledger would hide a false positive in aggregate GETs.
        with (ROOT / positions.name).open("xb") as f:
            f.write(b"[]")
        with (ROOT / ctx.state_path("paper_seen").name).open("xb") as f:
            f.write(b"{}")
        cold = check_opening_http(ctx, client, auth, initial, "cold")
        assert not cold, cold
        assert snapshot() == before
        warm_up()
        before = snapshot()
        assert all(row["management_cycles"] == 1 for row in json.loads(before[positions]))
    signals = json.loads(records[ctx.redis_key("falcon:signals")])
    history = json.loads(records[ctx.redis_key("falcon:events")])
    read = executor.read_paper_text
    faults = []
    cases = ("valid", "position-only", "receipt", "quantity", "stop", "capital", "tp50", "risk")
    if http_only:
        cases += ("fill-price", "fill-qty", "bool-risk", "qty-plan")
    for case in cases:
        rows = json.loads(before[positions])
        events = [json.loads(line) for line in before[log].splitlines()]
        row = rows[-1]
        opening, = [e for e in events if e["event"] == "PAPER_TRADE_OPENED" and e["trade_id"] == row["trade_id"]]
        # A real manager cycle updates the current row, not its opening.
        assert opening["result"]["position"] == initial[-1]
        mutate(row, case)
        if case != "position-only":
            mutate(opening["result"]["position"], case)
        # Python considers True == 1.0. Verify the actual JSON types injected.
        original = json.dumps(json.loads(before[positions]), sort_keys=True)
        assert (json.dumps(rows, sort_keys=True) == original) is (case == "valid")
        # The receipt binds all bytes before the last opening. Re-serializing
        # the untouched prefix would reject even the positive control and mask
        # which mutation actually blocked the read.
        lines = before[log].decode("utf-8").splitlines(keepends=True)
        if case not in ("valid", "position-only"):
            lines[events.index(opening)] = json.dumps(opening, ensure_ascii=False) + "\n"
        samples = {
            positions: before[positions].decode("utf-8") if case == "valid" else json.dumps(rows),
            log: "".join(lines),
        }
        assert (samples[log].encode() == before[log]) is (case in ("valid", "position-only"))
        observed = set()

        def view(path, *args, **kwargs):
            if path in samples:
                observed.add(path)
                return samples[path]
            return read(path, *args, **kwargs)

        with patch.object(executor, "read_paper_text", view):
            if http_only:
                with patch.dict(os.environ, FALCON_PAPER_NOTIONAL_USDT="5"):
                    errors = check_opening_http(ctx, client, auth, rows, case)
                if errors:
                    faults.append((case, len(errors), errors[0]))
                assert snapshot() == before
                continue
            managed = executor.get_falcon_paper_epoch_management_state()
            assert positions in observed and log in observed
            observed.clear()
            response = client.get("/paper_integrated/falcon_epoch/state", auth=auth)
            assert response.status_code == 200 and response.cache_control.no_store
            state = response.get_json()
            assert positions in observed and log in observed
            # Use the actual locked lifecycle path, but force the first write
            # to fail. Never flush or submit the proposal, even for the control.
            with patch.object(lifecycle, "read_paper_text", view), patch.object(
                lifecycle, "_write_json", return_value=False
            ) as proposed, patch.object(lifecycle, "_append_jsonl", return_value=False) as append:
                attempt = lifecycle.update_paper_position_price(
                    trade_id=row["trade_id"], price=94., _falcon_manager_cycle=True,
                    _ticker_ms=time.time_ns() // 1_000_000, _be_trigger_r=1.,
                )
                append.assert_not_called()
                assert not attempt["ok"]
            if proposed.called:
                proposed.assert_called_once()
                target, result = proposed.call_args.args
                assert target == positions and result[:-1] == rows[:-1]
                assert attempt["error"] == "FALCON_PAPER_EPOCH_POSITIONS_ATOMIC_WRITE_FAILED"
                after = result[-1]
                assert after["trade_id"] == row["trade_id"] and after["last_price"] == 94.
                print("PROPOSAL", case, after["status"], after["close_reason"],
                      "qty", after["simulated_disaster_stop"]["quantity"], flush=True)
                if case == "valid":
                    assert after["status"] == "CLOSED" and after["close_reason"] == "PAPER_DISASTER_STOP"
            elif case == "valid":
                raise AssertionError(("valid stop not served", attempt.get("status")))
        projected = epoch_entry_projections_match(ctx, rows, signals, history)
        print("MIRROR", case, "manager/state/projection", managed["ok"], state["ok"], projected,
              "status", managed.get("status"), state.get("status"),
              "same-log", samples[log].encode() == before[log], flush=True)
        if case == "valid":
            assert managed["ok"] and state["ok"] and projected
            assert managed["positions"] == state["positions"] == rows
        elif managed["ok"] or state["ok"] or proposed.called:
            faults.append(case)
        assert snapshot() == before
    assert not faults, ("inconsistent execution accepted", faults)


def check_opening_prefix(ctx, records, cut):
    """Inspect a two-position restart before management; never supply a substitute log."""
    import copy
    import paper_executor_integrated as executor
    from falcon_paper_epoch_sizing import epoch_entry_projections_match

    positions = json.loads(ctx.state_path("paper_positions").read_bytes())
    seen = json.loads(ctx.state_path("paper_seen").read_bytes())
    events = [json.loads(line) for line in ctx.state_path("paper_log").read_bytes().splitlines()]
    opened = [e for e in events if e["event"] == "PAPER_TRADE_OPENED"]
    signals = json.loads(records[ctx.redis_key("falcon:signals")])
    history = json.loads(records[ctx.redis_key("falcon:events")])
    projected = [e for e in history if e["event_type"] == "SIGNAL"]
    assert tuple(p["symbol"] for p in positions) == SYMBOLS
    assert all(p["status"] == "OPEN" for p in positions)
    ids = [p["trade_id"] for p in positions]
    assert len(set(ids)) == 2
    audited = positions[:len(opened)]
    assert [e["trade_id"] for e in opened] == ids[:len(audited)]
    assert executor._falcon_paper_epoch_entry_log_state(ctx, audited)["ready"]
    assert executor._epoch_seen_matches_positions(positions, seen) is (cut != "position")
    assert executor._epoch_seen_matches_positions(positions, seen, allow_missing_tail=(cut == "position"))
    assert set(seen) == {p["idempotency_key"] for p in positions[:len(seen)]}
    assert epoch_entry_projections_match(ctx, positions[:len(signals)], signals, history)
    counts = (len(seen), len(opened), len(signals), len(projected))
    assert counts == {"position": (1, 1, 1, 1), "seen": (2, 1, 1, 1),
                      "entry": (2, 2, 1, 1), "control": (2, 2, 2, 2)}[cut]
    management = executor.get_falcon_paper_epoch_management_state()
    print("PREFIX", cut, "seen/log/signals/events", counts, "audited", len(audited),
          "manager", management["status"], flush=True)
    for row in positions:
        assert executor._build_trade_id(row["raw_plan"]) == row["trade_id"]
        assert executor._epoch_opening_matches_birth(ctx, row)
        assert row["simulated_fill"]["filled_quantity"] == row["raw_plan"]["requested_qty"]
        assert row["sl_initial"] == row["raw_plan"]["payload"]["sl"]
    # Exercise only the checks that could still run *without* an entry event.
    # Keeping dependent fields consistent is not independent corroboration.
    if len(audited) == 1:
        weak = []
        for field in ("trade", "quantity", "stop", "receipt"):
            changed = copy.deepcopy(positions)
            candidate = changed[-1]
            stop = candidate["simulated_disaster_stop"]
            if field == "trade":
                candidate["trade_id"] = stop["trade_id"] = "PAPER-" + "0" * 20
            elif field == "quantity":
                fill = candidate["simulated_fill"]
                fill["requested_quantity"] = fill["filled_quantity"] = 0.2
                candidate["requested_qty"] = stop["quantity"] = 0.2
            elif field == "stop":
                candidate["sl_initial"] = candidate["sl_current"] = stop["trigger_price"] = 90.
            else:
                candidate["raw_plan"]["payload"]["signal_identity_receipt"]["sha256"] = "0" * 64
            if (executor._paper_state_shape_is_valid(changed, seen, epoch_id=ctx.epoch_id)
                    and executor._epoch_seen_matches_positions(changed, seen, allow_missing_tail=(cut == "position"))
                    and executor._epoch_opening_matches_birth(ctx, candidate)):
                weak.append(field)
            assert not executor._falcon_paper_epoch_entry_log_state(ctx, changed)["ready"]
        print("PREFIX_NO_LOG", cut, "shape+seen+birth insufficient for", weak, flush=True)
        assert "receipt" not in weak


def cut_proposals(ctx, proposals, cut):
    from paper_state_storage import write_paper_bytes_atomically
    payload = {"fixture": "synthetic-only-v1", "epoch": ctx.epoch_id, "source": ctx.source_commit,
               "cutoff": ctx.signal_candle_cutoff_ms, "latch": ctx.legacy_latch_sha256, **proposals}
    raw = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode()
    target = ROOT / "fixture-only.proposal"
    assert not target.exists() and len(raw) <= 65536
    write_paper_bytes_atomically(target, raw, after_temp_fsync=(
        (lambda: os._exit(INTERRUPTED)) if cut == "capture-staged" else None
    ))
    print("CAPTURE", tuple(proposals), len(raw), flush=True)
    os._exit(INTERRUPTED)


def capture_entry(bot, ctx, cycles, records, cut):
    """Test-only diversion of proposals. Never install these as application state."""
    import paper_executor_integrated as executor

    proposals = {}
    before = {name: ctx.state_path(name).read_bytes() for name in ("paper_positions", "paper_seen", "paper_log")}
    assert json.loads(before["paper_positions"]) == [] and json.loads(before["paper_seen"]) == {}
    assert not before["paper_log"]

    def collect(name, item):
        assert name not in proposals
        proposals[name] = json.loads(json.dumps(item, allow_nan=False))
        return True

    def disk(path, value, *, before_publish):
        # Capture proposed data only; no temp files or publication here.
        assert callable(before_publish)
        name, = [k for k in before if path == ctx.state_path(k)]
        assert name == tuple(before)[len(proposals)]
        return collect(name, value)

    evidence = bot._falcon_epoch_entry_evidence
    receipt = {}

    def project(context, **kwargs):
        if "opening_trade_id" not in kwargs:
            return evidence(context, **kwargs)
        assert context == ctx and len(proposals) == 3
        assert receipt["status"] == "PENDING" and kwargs["opening_trade_id"] == receipt["trade_id"]
        assert not any(ctx.redis_key("falcon:" + k) in records for k in REDIS_CUTS)
        collect("signals", receipt["signal"])
        collect("events", receipt["event"])
        assert all(ctx.state_path(k).read_bytes() == data for k, data in before.items())
        cut_proposals(ctx, proposals, cut)

    def capture_receipt(context, body, *, before_publish):
        assert context == ctx
        before_publish()
        receipt.update(body)

    with patch.object(executor, "_write_json", disk), patch.object(
        executor, "_append_jsonl", disk
    ), patch.object(executor, "_save_receipt", capture_receipt), patch.object(
        executor, "_read_receipt", side_effect=lambda context: receipt.copy() or None
    ), patch.object(
        bot, "_falcon_epoch_entry_evidence", project
    ):
        open_from_scanner(bot, ctx, cycles, "control", SYMBOLS[:1])
    raise AssertionError("scanner did not propose all five writes")


def check_activation_proofs(ctx, client, auth, *, controls):
    """Vary only registry reads. Never install a substitute decision or context."""
    import falcon_paper_epoch_registry as registry

    manifest = ctx.epoch_dir / registry.MANIFEST_FILENAME
    receipt = ctx.epoch_dir / registry.ACTIVATION_RECEIPT_FILENAME
    attempt = ctx.epoch_dir / registry.ACTIVATION_ATTEMPT_FILENAME
    originals = {p: p.read_bytes() for p in (manifest, receipt, attempt)}
    read = registry.read_paper_text
    failed = []

    def observe():
        try:
            selected = registry.load_configured_active_falcon_paper_epoch_context(data_root=ROOT)
        except ValueError as exc:
            assert str(exc).startswith("FALCON_PAPER_EPOCH_")
            selected = None
        if selected is not None:
            assert (selected.epoch_id, selected.source_commit) == (ctx.epoch_id, ctx.source_commit)
        response = client.get("/paper_integrated/health", auth=auth)
        assert response.status_code == 200
        h = response.get_json()
        assert h["real_execution_enabled"] is False
        ready = (h["falcon_paper_epoch_admission_ready"], h["falcon_paper_epoch_runtime_integration_ready"])
        assert all(type(flag) is bool for flag in ready)
        if any(ready):
            assert h["falcon_legacy_history_quarantined"] is True
            assert h["falcon_paper_epoch_id"] == ctx.epoch_id
        return (selected is not None, *ready)

    def challenge(label, path, text):
        hits = 0

        def substitute(target, *args, **kwargs):
            nonlocal hits
            actual = read(target, *args, **kwargs)
            if Path(target) == path:
                assert actual.encode("utf-8") == originals[path]
                hits += 1
                return text
            return actual

        with patch.object(registry, "read_paper_text", substitute):
            result = observe()
        assert hits >= 2, (label, hits)
        print("ACTIVATION", label, "loader/admission/runtime", result, flush=True)
        if any(result):
            failed.append(label)

    assert observe() == (True, True, True)
    different_sha = next(c * 40 for c in "ab" if c * 40 != ctx.source_commit)
    for label, path, keys, conflict in (
        ("manifest-sha", manifest, ("source_commit",), different_sha),
        ("manifest-cutoff", manifest, ("activation", "signal_candle_cutoff_ms"), 1),
        ("receipt-latch", receipt, ("legacy_latch_sha256",), "0" * 64),
        ("receipt-redis", receipt, ("redis_namespace_audit", "key_count"), 1),
        ("attempt-state", attempt, ("status",), "IN_PROGRESS"),
    ):
        doc = json.loads(originals[path])
        item = doc
        for key in keys[:-1]:
            item = item[key]
        field = keys[-1]
        original = item[field]
        assert conflict != original
        item[field] = "duplicate-field-placeholder"
        raw = json.dumps(doc)
        marker = json.dumps(field) + ': "duplicate-field-placeholder"'
        assert raw.count(marker) == 1
        # Opposite orders must both fail. Single invalid values control for
        # a loader that never validated the field in the first place.
        variants = ((conflict,),) if controls else ((conflict, original), (original, conflict))
        for i, values in enumerate(variants):
            pairs = ", ".join(json.dumps(field) + ": " + json.dumps(v) for v in values)
            challenge(label + ("-single" if controls else ("-bad-first", "-bad-last")[i]),
                      path, raw.replace(marker, pairs))
    if not controls:
        doc = json.loads(originals[receipt])
        doc["signal_candle_cutoff_ms"] = float(doc["signal_candle_cutoff_ms"])
        challenge("receipt-float-cutoff", receipt, json.dumps(doc))
    assert all(path.read_bytes() == data for path, data in originals.items())
    assert observe() == (True, True, True)
    print("ACTIVATION unblocked", failed, flush=True)
    return not failed


def exercise(bot, client, auth, phase, cut, cycles, symbols, *, scanner=False, draining_stop=False):
    from base64 import b64encode
    import httpx
    from contextlib import nullcontext
    from paper_state_storage import write_paper_bytes_atomically

    ctx = bot.FALCON_PAPER_EPOCH_CONTEXT
    redis = ROOT / "fake-redis.json"
    records = json.loads(redis.read_bytes()) if redis.exists() else {}
    allowed = {ctx.redis_key("falcon:" + k) for k in ("signals", "events", "trades", "funnel")}
    if scanner:
        allowed.add(ctx.redis_key("falcon:last_scanned_candles_by_symbol"))

    def get(key):
        assert key in allowed
        return records.get(key)

    foreign = '[{"concurrent":"preserve-me"}]'

    def put(key, value):
        assert key in allowed
        if cut == "normal-race" and key == keys[0]:
            records[key] = foreign
        write_paper_bytes_atomically(redis, json.dumps({**records, key: value}, allow_nan=False).encode())
        records[key] = value
        return True

    def crash_after_projection():
        if phase == "open" and cut in REDIS_CUTS:
            saved = json.loads(redis.read_bytes())
            position, = json.loads(ctx.state_path("paper_positions").read_bytes())
            assert position["status"] == "OPEN"
            for stream in REDIS_CUTS:
                name = ctx.redis_key("falcon:" + stream)
                if stream == "events" and cut == "signals":
                    assert name not in saved
                    continue
                item, = json.loads(saved[name])
                assert item["paper_executor_trade_id"] == position["trade_id"]
                if stream == "events":
                    assert item["event_type"] == "SIGNAL"
            print("CRASH_AFTER", cut, flush=True)
            os._exit(INTERRUPTED)

    submit = bot._recover_epoch_redis_suffix

    def simulate_prefix(context, positions, pending, signals, events, raw):
        if phase == "open" and cut == "confirm-prefix":
            assert pending[0] == "PENDING" and not signals and len(events) == 2
            original = receipt.read_bytes()
            # All three variants are individually valid denials, but none
            # are the ordered prefix observed before the fill was persisted.
            for variant in (events[1:], events[::-1], [events[0], events[0]]):
                assert not submit(context, positions, pending, signals, variant, (raw[0], json.dumps(variant)))
                assert receipt.read_bytes() == original and not attempts
            print("PENDING_PREFIX drop=blocked reorder=blocked replace=blocked attempts=0", flush=True)
        if phase == "open" and cut == "signals":
            # Compatibility: the older scanner could leave just the first
            # stream and a PENDING receipt. A single MSET cannot split.
            assert pending[0] == "PENDING" and not signals and not events
            put(keys[0], json.dumps([pending[1]]))
            crash_after_projection()
        return submit(context, positions, pending, signals, events, raw)

    def health():
        reply = client.get("/paper_integrated/health", auth=auth)
        assert reply.status_code == 200
        data = reply.get_json()
        assert data["real_execution_enabled"] is False and data["falcon_legacy_history_quarantined"]
        return data

    trailing = cut in ("trailing", "trail-data") or cut in TRAIL_CUTS
    untrusted = phase in ("untrusted", "recheck", "rollover")
    # For rollover, advance only the OHLCV clock. The ticker is sampled first.
    candle_ms = time.time_ns() // 1_000_000 + (900_000 if phase == "rollover" else 0)

    def signal(symbol):
        return signal_for(ctx, symbol, short=trailing and symbol == SYMBOLS[1])

    def check_unpaired(symbol):
        import paper_executor_integrated as executor
        from falcon_paper_epoch_sizing import build_falcon_paper_epoch_plan

        def snapshot():
            return {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()}, dict(records)

        before = snapshot()
        trial = signal(symbol)
        plan = build_falcon_paper_epoch_plan(
            trial, paper_epoch_id=ctx.epoch_id, signal_candle_cutoff_ms=ctx.signal_candle_cutoff_ms,
        )
        with patch("falcon_paper_epoch_sizing.time", wraps=time) as clock:
            clock.time_ns.return_value = (trial["signal_ts"] + 900_001) * 1_000_000
            result = executor.execute_paper_from_engine({"plan": plan})
        status = result["payload"]["status"]
        print("NO_PAIR", symbol, status, "changed", before != snapshot(), flush=True)
        assert not result["ok"] and status == "FALCON_PAPER_EPOCH_PROJECTION_REQUIRED"
        assert result["payload"]["exchange_executor_called"] is False and before == snapshot()

    def check_observation_scope():
        import paper_executor_integrated as executor
        from falcon_paper_epoch_sizing import build_falcon_paper_epoch_plan

        def snapshot():
            return {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()}, [records.get(k) for k in keys]

        before = snapshot()
        trial = signal(SYMBOLS[0])
        foreign = dict(trial, paper_epoch_id="foreign-epoch", execution_mode="LIVE")
        with patch("falcon_paper_epoch_sizing.time", wraps=time) as clock:
            clock.time_ns.return_value = (trial["signal_ts"] + 900_001) * 1_000_000
            for row in (foreign, dict(trial, paper_epoch_id="foreign-epoch"),
                        dict(trial, execution_mode="LIVE"), dict(trial, paper_executor_trade_id="old")):
                ok, decision = bot._falcon_process_paper_entry_serialized(row, {})
                assert not ok and decision["status"] == "FALCON_PAPER_EPOCH_SIGNAL_SCOPE_INVALID"
                assert not decision.get("paper_executor_called") and not decision["exchange_executor_called"]
                assert before == snapshot()
            plan = build_falcon_paper_epoch_plan(
                trial, paper_epoch_id=ctx.epoch_id, signal_candle_cutoff_ms=ctx.signal_candle_cutoff_ms,
            )
            for index, conflict in enumerate(({"metadata": {"epoch_id": "foreign-epoch"}},
                                               {"context": {"execution_mode": "LIVE"}})):
                pair = cycles.synthetic_proposal(ctx, plan, trial)
                pair[index].update(conflict)
                result = executor.execute_paper_from_engine({"plan": plan}, _epoch_projection=pair)
                status = result["payload"]["status"]
                assert not result["ok"] and status == "FALCON_PAPER_EPOCH_OPENING_NOT_PREPARED", status
                assert before == snapshot()
        with patch.object(bot, "get_last_candles_by_symbol", return_value={}), patch.object(
            bot, "exchange", cycles.public_feed()
        ), patch.object(bot, "analyze_symbol_setup", return_value=foreign) as analyze, patch.object(
            bot, "record_event"
        ) as record:
            assert cycles.scan_once(bot, ROOT, trial["signal_ts"]) == 0
            assert analyze.called and bot.HEALTH["last_warning"] == "FALCON_PAPER_EPOCH_SIGNAL_SCOPE_INVALID"
            record.assert_not_called()
        bot.safe_send_telegram.assert_not_called()
        assert before == snapshot()
        print("SCOPE_REJECT admission=4 proposal=2 scanner=1 unchanged=True", flush=True)

    def quote(symbol):
        if not trailing:
            return 100. if phase == "idle" or cut == "opening-http" else 94.
        offset = 20. if untrusted else {"advance": 20., "recover": 15., "replay": 21.}[phase]
        return 100. + (offset if symbol == SYMBOLS[0] else -offset)

    def candles(symbol, timeframe, limit):
        # ATR=2 for both sides. Once the stop is hit, even malformed OHLCV
        # must not prevent processing the already observed price.
        mid = 120. if symbol == "BTC/USDT:USDT" else 80.
        start = candle_ms // 900_000 * 900_000
        if untrusted:
            # A spurious extreme would put the proposed stop past the current price.
            mid += 10. if mid > 100. else -10.
            if phase == "untrusted":
                start -= 900_000
        rows = [[start - (limit - i - 1) * 900_000, mid, mid + 1., mid - 1., mid, 100.] for i in range(limit)]
        if phase == "recheck":
            rows[-4][0] = rows[-3][0]
        if phase == "recover":
            rows[-2][2] = "invalid"
        return rows

    assert set(records) <= allowed
    import ccxt
    parser = ccxt.bingx()
    markets = {
        s + "/USDT:USDT": dict(symbol=s + "/USDT:USDT", id=s + "-USDT", type="swap",
                               swap=True, spot=False, linear=True)
        for s in ("BTC", "ETH")
    }
    parser.markets = markets
    parser.markets_by_id = {m["id"]: [m] for m in markets.values()}
    stamp_record = ROOT / "synthetic-ticker-ms"
    if phase == "mark":
        stamp_record.write_text(str(time.time_ns() // 1_000_000), encoding="ascii")
    if phase in ("mark", "rewind"):
        previous_ms = int(stamp_record.read_text(encoding="ascii"))

    def ticker(pair):
        market = markets[pair]
        value = quote(market["id"].replace("-", ""))
        stamp = time.time_ns() // 1_000_000
        if phase == "mark":
            value, stamp = 102., previous_ms
        elif phase == "rewind" and market["id"] == "BTC-USDT":
            value, stamp = replay_value, previous_ms + offset
        raw = dict(symbol=market["id"], closeTime=stamp, lastQty="1", lastPrice=str(value))
        return parser.parse_ticker(raw, market)

    redis_race = sys.argv[1] == "scan-redis-race" and phase == "recover"
    recovery = sys.argv[1] if sys.argv[1] in RECOVERY_PROOFS else None
    read_failures = []
    keys = [ctx.redis_key("falcon:" + name) for name in ("signals", "events")]
    attempts, applied, rejected = [], [], []
    collision = None
    confirmation_hook = None

    def compare_and_append(request):
        # Real SDK and retry loop, simulated server contract (not a Lua interpreter).
        command, script, count, signals_key, events_key, *args = json.loads(request.content)
        assert request.url.host == "example.invalid"
        assert set(request.extensions["timeout"].values()) == {7.5}
        if command == "EVAL_RO":
            assert count == 2 and [signals_key, events_key] == keys and not args
            assert script.count("'GET'") == script.count("'PTTL'") == 2 and "SET" not in script
            if confirmation_hook is not None:
                confirmation_hook(request)
            if attempts and recovery in ("scan-redis-timeout", "scan-redis-late-loss"):
                read_failures.append(request.content)
                raise httpx.ReadTimeout("unavailable read after EVAL", request=request)
            response = []
            for key in keys:
                value = bot.redis.get(key)
                response.extend([b64encode((value or "").encode()).decode(), -2 if value is None else -1])
            return httpx.Response(200, json={"result": response})
        assert phase in ("open", "recover") or recovery
        assert command == "EVAL" and count == 2 and [signals_key, events_key] == keys
        assert not bot.PAPER_STATE_LOCK._is_owned(), "disk mutex held during HTTP"
        assert "PTTL" in script and "ARGV[i + 4]" in script and "MSET" in script
        assert len(args) == 6 and set(args[4:]) <= {"0", "1"}
        attempts.append(request.content)
        if recovery == "scan-redis-denied" and phase == "recover":
            return httpx.Response(200, json={"error": "synthetic denied script"})
        if cut == "normal-race" and not rejected:
            records[keys[0]] = foreign
        snapshot = {key: records.get(key) for key in keys}
        if collision:
            changed, value, expiring = collision
            snapshot[changed] = value
        else:
            expiring = False
        expected = [old if present == "1" else None for old, present in zip(args[:2], args[4:])]
        if [snapshot[key] for key in keys] != expected or expiring:
            rejected.append(expected)
            return httpx.Response(200, json={"result": 0})
        update = {}
        for key, old, new in zip(keys, args[:2], args[2:4]):
            if not new:
                assert key == keys[0]
                continue
            rows = json.loads(new)
            assert rows[:-1] == json.loads(old or "[]")
            assert rows[-1]["paper_epoch_id"] == ctx.epoch_id
            update[key] = new
        assert not collision
        if recovery in ("scan-redis-missing", "scan-redis-late-loss", "scan-redis-crash"):
            return httpx.Response(200, json={"result": 1})  # ACK, but nothing retained.
        write_paper_bytes_atomically(redis, json.dumps({**records, **update}, allow_nan=False).encode())
        records.update(update)
        applied.append(tuple(update))
        crash_after_projection()
        if redis_race or cut == "confirm-loss":
            raise httpx.ReadTimeout("lost EVAL acknowledgement", request=request)
        return httpx.Response(200, json={"result": 1})

    with httpx.Client(timeout=None, transport=httpx.MockTransport(compare_and_append)) as transport, patch.object(
        bot.redis._http._client, "_delegate", transport
    ), patch.object(bot.redis._http, "_retries", 1), patch.object(bot.redis._http, "_retry_interval", 0), patch.object(
        bot.redis, "get", get
    ), patch.object(bot.redis, "set", put), patch.object(bot, "_recover_epoch_redis_suffix", simulate_prefix), patch.object(
        bot, "safe_send_telegram", return_value=True
    ), patch.object(
        bot, "exchange", spec_set=["fetch_ohlcv", "fetch_ticker", "markets"]
    ) as feed:
        feed.markets = markets
        price = feed.fetch_ticker
        price.side_effect = ticker
        feed.fetch_ohlcv.side_effect = candles
        cold = health()
        assert not cold["falcon_paper_epoch_runtime_integration_ready"]
        if cut in CONFIRMATION_CRASHES and phase != "open":
            print("AFTER_CRASH", phase, "admission", cold["falcon_paper_epoch_admission_ready"],
                  "integration", cold["falcon_paper_epoch_runtime_integration_ready"], flush=True)
            before = {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()}
            ok, denied = bot._falcon_process_paper_entry_serialized(signal(symbols[1]), {})
            assert not ok and not denied.get("paper_executor_called")
            assert before == {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()}
            assert not attempts and not price.called
            print("COLD_ENTRY denied=1 executor=0", flush=True)
            assert not cold["falcon_paper_epoch_admission_ready"]
        if phase == "probe" and cut in ("manifest-controls", "manifest"):
            cycles.run_once(bot, "management", bot.management_loop, bot.MANAGEMENT_SLEEP_SECONDS)
            assert health()["falcon_paper_epoch_runtime_integration_ready"] is True
            passed = check_activation_proofs(ctx, client, auth, controls=cut == "manifest-controls")
            price.assert_not_called()
            feed.fetch_ohlcv.assert_not_called()
            return passed
        if cut in ("opening-proof", "opening-http") and phase == "probe":
            def warm_up():
                price.assert_not_called()
                cycles.run_once(bot, "management", bot.management_loop, bot.MANAGEMENT_SLEEP_SECONDS)
                assert price.call_count == 2
                assert health()["falcon_paper_epoch_runtime_integration_ready"] is True

            check_mirrored_openings(ctx, records, client, auth, warm_up=warm_up if cut == "opening-http" else None)
            assert price.call_count == (2 if cut == "opening-http" else 0)
            feed.fetch_ohlcv.assert_not_called()
            return
        if phase == "recover" and not scanner and len(symbols) == 2 and cut in ("control", *ENTRY_CUTS):
            check_opening_prefix(ctx, records, cut)
        if phase == "probe":
            probe_settlement(ctx, cut)
            price.assert_not_called()
            feed.fetch_ohlcv.assert_not_called()
            return
        if phase == "gap":
            quote_gap(bot, ctx, cycles, feed, health, parser)
            feed.fetch_ohlcv.assert_not_called()
            return
        if phase == "rewind":
            positions = ctx.state_path("paper_positions")
            original, = [row for row in json.loads(positions.read_bytes()) if row["symbol"] == SYMBOLS[0]]
            assert original["last_price"] == 102. and original["management_cycles"] == 1
            assert original["opened_epoch"] * 1000 < previous_ms - 1
            assert 0 < time.time_ns() // 1_000_000 - previous_ms < 59_999
            failed = []
            for case, offset, replay_value in (("same", 0, 102.), ("older", -1, 94.), ("conflict", 0, 94.)):
                cycles.run_once(bot, "management", bot.management_loop, bot.MANAGEMENT_SLEEP_SECONDS)
                rows = {row["symbol"]: row for row in json.loads(positions.read_bytes())}
                current = rows[SYMBOLS[0]]
                h = health()
                assert rows[SYMBOLS[1]]["status"] == "CLOSED"
                assert rows[SYMBOLS[1]]["outcome_evaluated"] is True
                print("ORDER", case, current["status"], current["management_cycles"],
                      "ready", h["falcon_paper_epoch_runtime_integration_ready"], flush=True)
                if current != original or h["falcon_paper_epoch_runtime_integration_ready"] is not False:
                    failed.append(case)
            assert not failed, failed
            assert original["last_ticker_ms"] == previous_ms
            assert price.call_count == 4
            feed.fetch_ohlcv.assert_not_called()
            return
        if phase == "recover" and cut in TRAIL_CUTS:
            if cut == "trail-first":
                check_lifecycle_recovery_order(ctx)
            h = health()
            assert h["falcon_paper_epoch_lifecycle_outbox_pending"] == 3
            assert h["falcon_paper_epoch_admission_ready"] is False
            assert h["falcon_paper_epoch_open_positions"] == 2
        interrupt = phase == "interrupt" or (phase == "advance" and cut in TRAIL_CUTS)

        def run_cycle():
            cycles.run_once(bot, "management", bot.management_loop, bot.MANAGEMENT_SLEEP_SECONDS,
                            scan_ms=candle_ms if trailing else None, concurrent=draining_stop)
        if cut == "receipt-only" and phase != "open":
            import paper_executor_integrated as executor

            if sys.argv[1] == "first-receipt":
                pending = executor._read_receipt(ctx)
                assert pending["status"] == "PENDING" and pending["marker"]["symbol"] == symbols[0]
                assert not executor.recover_falcon_epoch_opening(ctx)
                run_cycle()
                state = client.get("/paper_integrated/falcon_epoch/state", auth=auth).get_json()
                assert state["ok"] and state["positions"] == [] and not state["outcome_confirmed"]
                assert state["pending_outcome"] is None
                for report in (cold, health()):
                    assert report["falcon_reconciliation_required"] and not report["falcon_paper_epoch_admission_ready"]
                    assert report["falcon_paper_epoch_admission_status"] == "FALCON_PAPER_EPOCH_OPENING_UNCONFIRMED"
                    assert report["falcon_paper_epoch_pending_outcome"] is None
                for kind, code, data, private, _ in diagnostic_reads(client, auth, lifecycle_only=True).values():
                    assert code == 200 and private and data["ok"] is False
                    if kind == "management":
                        assert data["falcon_paper_epoch_routing_ready"] is False
                    else:
                        assert data["count"] is None
                for prefix in ("/outcome", "/outcome_evaluator"):
                    for route in ("health", "stats", "log"):
                        url = prefix + "/" + route
                        assert client.get(url).status_code == 401
                        response = client.get(url, auth=auth)
                        assert response.status_code == 200 and response.cache_control.no_store
                        data = response.get_json()
                        assert not data["ok"], url
                        if route == "health":
                            assert not data["falcon_paper_epoch_routing_ready"]
                            assert data["falcon_paper_epoch_pending_evaluation"] is None
                        elif route == "stats":
                            assert data["stats"] is None
                        else:
                            assert data["count"] is data["items"] is None
                            assert data.get("falcon_paper_epoch_outcomes_confirmed") is not True
                ok, denied = bot._falcon_process_paper_entry_serialized(signal(symbols[0]), {})
                assert not ok and not denied.get("paper_executor_called") and not denied["exchange_executor_called"]
                assert not attempts and not price.called and executor._read_receipt(ctx) == pending
                bot.safe_send_telegram.assert_not_called()
                print("FIRST_RECEIPT", phase, "fills=0 reentry=0 results=unconfirmed redis_writes=0", flush=True)
                return
            first, = json.loads(ctx.state_path("paper_positions").read_bytes())
            pending = executor._read_receipt(ctx)
            assert first["symbol"] == symbols[0] and first["trade_id"] != pending["trade_id"]
            assert pending["status"] == "PENDING" and pending["marker"]["symbol"] == symbols[1]
            assert not cold["falcon_paper_epoch_admission_ready"]
            assert not executor.recover_falcon_epoch_opening(ctx)
            run_cycle()
            state = health()
            assert state["falcon_paper_epoch_admission_ready"] is False
            assert state["falcon_paper_epoch_runtime_integration_ready"] is False
            assert state["falcon_reconciliation_required"] is True
            managed = executor.get_falcon_paper_epoch_management_state()
            assert managed["ok"] and managed["falcon_paper_epoch_management_only"]
            assert managed["positions"] == [] and managed["pending_outcome"] == 1
            only, = json.loads(ctx.state_path("paper_positions").read_bytes())
            assert only["trade_id"] == first["trade_id"] and only["status"] == "CLOSED"
            assert only["close_reason"] == "PAPER_DISASTER_STOP" and not only["outcome_evaluated"]
            assert not ctx.state_path("outcome_log").read_bytes()
            assert price.call_count == int(phase == "recover")
            ok, denied = bot._falcon_process_paper_entry_serialized(signal(symbols[1]), {})
            assert not ok and not denied.get("paper_executor_called") and not denied["exchange_executor_called"]
            assert not attempts and executor._read_receipt(ctx) == pending
            bot.safe_send_telegram.assert_not_called()
            print("RECEIPT_ONLY", phase, "stops=1 pending=1 new_fills=0 redis_writes=0", flush=True)
            return
        if cut in EVIDENCE_GAPS and phase in ("recover", "observe"):
            import paper_executor_integrated as executor

            evidence_path = ctx.epoch_dir / EVIDENCE_GAPS[cut]
            damaged = evidence_path.read_bytes()
            projected = records.copy()
            receipt = ctx.epoch_dir / "paper_opening_receipt.json"
            proof = receipt.read_bytes()
            assert json.loads(proof)["status"] == "VERIFIED"
            if cut == "receipt-gap":
                # Prove that the file still passes the checksum check. Only
                # comparison with the executed position exposes the mismatch.
                doc = executor._read_receipt(ctx)
                assert doc["marker"]["symbol"] == "OFFLINE-MISMATCH"
                assert doc["opening"]["result"]["position"]["symbol"] == SYMBOLS[-1]
                conflict = "FALCON_PAPER_EPOCH_OPENING_UNCONFIRMED"
            elif cut == "marker-gap":
                assert set(json.loads(damaged)) == {json.loads(proof)["opening"]["idempotency_key"]}
                conflict = "FALCON_PAPER_EPOCH_SEEN_IDENTITY_CONFLICT"
            else:
                first, last = map(json.loads, damaged.splitlines())
                assert first["result"]["position"]["outcome_evaluated"] is True
                assert last == json.loads(proof)["opening"]
                conflict = "FALCON_PAPER_EPOCH_OPENING_RECORD_CONFLICT"
            assert cold["falcon_paper_epoch_admission_status"] == conflict
            assert not executor.recover_falcon_epoch_opening(ctx)
            run_cycle()
            state = health()
            assert state["falcon_paper_epoch_admission_ready"] is False
            assert state["falcon_paper_epoch_runtime_integration_ready"] is False
            assert state["falcon_reconciliation_required"] is True
            assert state["falcon_paper_epoch_open_positions"] is None
            managed = executor.get_falcon_paper_epoch_management_state()
            assert managed["ok"] and managed["falcon_paper_epoch_management_only"]
            assert managed["positions"] == [] and managed["pending_outcome"] == 2
            assert price.call_count == (2 if phase == "recover" else 0)
            rows = json.loads(ctx.state_path("paper_positions").read_bytes())
            assert len(rows) == 2 and all(row["status"] == "CLOSED" and
                                          row["close_reason"] == "PAPER_DISASTER_STOP" for row in rows)
            assert not ctx.state_path("outcome_log").read_bytes()
            before = {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()}
            ok, denied = bot._falcon_process_paper_entry_serialized(signal("SOLUSDT"), {})
            assert not ok and not denied.get("paper_executor_called") and not denied["exchange_executor_called"]
            assert before == {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()}
            assert not attempts and evidence_path.read_bytes() == damaged and receipt.read_bytes() == proof
            assert records == projected
            print(cut.upper().replace("-", "_"), phase, "stops=2 pending=2 entries=0 redis_writes=0", flush=True)
            return
        if redis_race:
            import paper_executor_integrated as executor

            receipt = ctx.epoch_dir / "paper_opening_receipt.json"
            original = receipt.read_bytes()
            assert json.loads(original)["status"] == "PENDING"
            assert not any(key in records for key in keys)
            read = executor.read_paper_text
            samples = []

            def changed_latch(path, **kwargs):
                raw = read(path, **kwargs)
                if path == ctx.state_path("reconciliation_latch") and keys[1] in samples:
                    return json.dumps(dict(json.loads(raw), reconciliation_required=True))
                return raw

            with patch.object(executor, "read_paper_text", changed_latch), patch.object(
                bot.redis, "get", lambda key: samples.append(key) or get(key)
            ), patch.object(bot.redis, "eval", return_value=0) as attempted:
                assert bot._falcon_epoch_entry_evidence(ctx, manager_count=1) is None
                print("LATCH_RACE", samples.count(keys[1]), "writes_attempted", attempted.call_count, flush=True)
                assert samples == keys and attempted.call_count == 0
                assert receipt.read_bytes() == original and not any(key in records for key in keys)
                assert not health()["falcon_paper_epoch_runtime_integration_ready"]
            for sample in (None, [], ["", -2], ["", -1, "", -2], ["", -2, "[]", 0],
                           ["[]", True, "[]", -1], ["[]", -2, "", -2], ["", -2, "", -2, "extra"],
                           ['[{"id":1,"id":2}]', -1, "", -2]):
                with projection_response(bot, return_value=sample), patch.object(
                    bot.redis, "get"
                ) as split_read:
                    assert bot._falcon_epoch_entry_evidence(ctx, manager_count=1) is None
                    split_read.assert_not_called()
                assert receipt.read_bytes() == original and not attempts
            print("INVALID_SAMPLES rejected=9 fallback=0", flush=True)
            # Neither a response for the wrong epoch nor an invented empty
            # pair may consume the PENDING receipt or trigger a publication.
            eval_ro = bot.redis.eval_ro

            def wrong_namespace(script, *, keys):
                return eval_ro(script, keys=[key.replace(ctx.epoch_id, "other-epoch") for key in keys])

            before_read = {p: p.read_bytes() for p in ctx.epoch_dir.iterdir() if p.is_file()}
            for spoof in (wrong_namespace, lambda *a, **kw: ["", -2, "", -2]):
                with patch.object(bot.redis, "eval_ro", side_effect=spoof) as query, patch.object(
                    bot.redis._http._client._delegate, "post"
                ) as wire, patch.object(bot.redis, "eval") as write:
                    assert bot._falcon_epoch_entry_evidence(ctx, manager_count=1) is None
                    query.assert_called_once()
                    wire.assert_not_called()
                    write.assert_not_called()
                assert not health()["falcon_paper_epoch_runtime_integration_ready"]
                assert before_read == {p: p.read_bytes() for p in ctx.epoch_dir.iterdir() if p.is_file()}
                assert not attempts and not any(key in records for key in keys)
            print("UNBOUND_READ rejected=2 submitted=0 receipt=PENDING", flush=True)
            # A stale or relabelled acceptance is not a benign non-signal.
            # Never authorize appending a "missing" pair over contradictory evidence.
            stored = json.loads(original)
            prior = dict(stored["event"], event_type="TRADE_BLOCKED")
            conflicting = json.dumps([prior])
            copy_path = ROOT / "relabelled-acceptance.json"
            write_paper_bytes_atomically(copy_path, original)
            with patch.object(executor, "_receipt_path", return_value=copy_path), projection_response(
                bot, return_value=["", -2, conflicting, -1]
            ), patch.object(bot.redis, "eval", return_value=0) as write:
                assert bot._falcon_epoch_entry_evidence(ctx, manager_count=1) is None
                print("HIDDEN_ACCEPTANCE writes", write.call_count, flush=True)
                write.assert_not_called()
                assert copy_path.read_bytes() == original
                assert not health()["falcon_paper_epoch_admission_ready"]
            assert receipt.read_bytes() == original and not attempts
            # A different activity may have invalidated the epoch while the
            # manager waited for the final write lock. No stale CAS may leave.
            late = []
            lock = bot.redis_lock
            trial = ROOT / "late-redis-lock.json"
            write_paper_bytes_atomically(trial, original)

            class DelayedLock:
                def __enter__(self):
                    lock.acquire()
                    late.append("locked")

                def __exit__(self, *_):
                    lock.release()

            def changed_under_lock(path, **kwargs):
                raw = read(path, **kwargs)
                if len(late) >= 2 and path == ctx.state_path("reconciliation_latch"):
                    return json.dumps(dict(json.loads(raw), reconciliation_required=True))
                return raw

            with patch.object(executor, "_receipt_path", return_value=trial), patch.object(
                bot, "redis_lock", DelayedLock()
            ):
                with patch.object(executor, "read_paper_text", changed_under_lock), patch.object(
                    bot.redis, "eval", return_value=0
                ) as write:
                    assert bot._falcon_epoch_entry_evidence(ctx, manager_count=1) is None
                    print("LATE_LATCH", len(late), "writes", write.call_count, flush=True)
                    assert len(late) == 2 and write.call_count == 0
                    assert trial.read_bytes() == original
            assert receipt.read_bytes() == original and not attempts
            # A peer owns the disk lock exactly when Redis becomes available.
            # Defer without consuming the receipt. Watchdog prevents deadlock.
            import threading
            busy, release, expired = threading.Event(), threading.Event(), threading.Event()

            def hold_disk():
                with executor._PAPER_EXECUTION_LOCK:
                    busy.set()
                    if not release.wait(5):
                        expired.set()

            peer = threading.Thread(target=hold_disk)

            class BusyAtWrite(DelayedLock):
                def __enter__(self):
                    super().__enter__()
                    if len(late) == 2:
                        peer.start()
                        assert busy.wait(3)

            late.clear()
            try:
                with patch.object(bot, "redis_lock", BusyAtWrite()), patch.object(
                    bot.redis, "eval", return_value=0
                ) as write:
                    assert bot._falcon_epoch_entry_evidence(ctx, manager_count=1) is None
                    assert len(late) == 2 and write.call_count == 0 and not expired.is_set()
                    assert receipt.read_bytes() == original and not attempts
            finally:
                release.set()
                if peer.ident is not None:
                    peer.join(5)
            assert busy.is_set() and not peer.is_alive() and not expired.is_set()
            print("BUSY_DISK deferred=1 writes=0 receipt=PENDING", flush=True)
            # A new conflict can appear while the ATTEMPTED reservation is syncing.
            # Preserve its exact bytes and never reach the SDK write.
            import hashlib
            contested_receipt = ROOT / "contested-reservation.json"
            write_paper_bytes_atomically(contested_receipt, original)
            disputed = dict(json.loads(original), status="CONFLICT")
            disputed.pop("sha256")
            disputed["sha256"] = hashlib.sha256(executor._entry_bytes(disputed)).hexdigest()
            claimed = executor._entry_bytes(disputed)
            hits = []

            def contested(path, raw, *, after_temp_fsync):
                def replace():
                    assert path == contested_receipt and json.loads(raw)["status"] == "ATTEMPTED"
                    write_paper_bytes_atomically(contested_receipt, claimed)
                    hits.append(path)
                    if after_temp_fsync is not None:
                        after_temp_fsync()

                write_paper_bytes_atomically(path, raw, after_temp_fsync=replace)

            with patch.object(executor, "_receipt_path", return_value=contested_receipt), patch.object(
                executor, "write_paper_bytes_atomically", contested
            ), patch.object(bot.redis, "eval", return_value=0) as write:
                assert bot._falcon_epoch_entry_evidence(ctx, manager_count=1) is None
                assert hits == [contested_receipt]
                print("DISPUTED_RESERVATION attempts", write.call_count,
                      "peer_intact", contested_receipt.read_bytes() == claimed, flush=True)
                assert write.call_count == 0
                assert contested_receipt.read_bytes() == claimed and receipt.read_bytes() == original

            # A valid but stale first read must not authorize changes to a
            # concurrently created empty list, or overwrite it on retry.
            def dispute():
                # Independent synthetic receipt per race. Never restore the
                # original or silently permit a second CAS on this receipt.
                trial = ROOT / f"race-{len(attempts)}.json"
                assert not trial.exists()
                write_paper_bytes_atomically(trial, original)
                with patch.object(executor, "_receipt_path", return_value=trial):
                    before = len(attempts)
                    assert bot._falcon_epoch_entry_evidence(ctx, manager_count=1) is None
                    reserved = trial.read_bytes()
                    assert json.loads(reserved)["status"] == "ATTEMPTED"
                    assert bot._falcon_epoch_entry_evidence(ctx, manager_count=1) is None
                    assert len(attempts) == before + 1 and trial.read_bytes() == reserved

            for key in keys:
                for value in ("", "[]", "conflict"):
                    collision = (key, value, False)
                    dispute()
                    assert receipt.read_bytes() == original and not applied
            assert len(attempts) == 6 and rejected == [[None, None]] * 6
            for i, key in enumerate(keys):
                collision = (key, "[]", True)
                with patch.object(bot.redis, "get", lambda k: "[]" if k == key else get(k)):
                    dispute()
                assert rejected[-1][i] == "[]" and not applied
            collision = None
            assert len(attempts) == len(rejected) == 8
            assert receipt.read_bytes() == original and not any(key in records for key in keys)
            print("REDIS_RACE conflicts=6 ttl=2 applied=0", flush=True)
            # A successful CAS can be followed by eviction before the SDK's
            # automatic retry. Identical preimages do not prove no prior write.
            # Each trial gets an independent receipt, never reset production state.
            invalid = []
            for label, code, body in (
                ("lost-and-evicted", None, None),
                ("http", 503, b'{"result":1}'),
                ("duplicate", 200, b'{"result":0,"result":1}'),
                ("extra", 200, b'{"result":1,"error":null}'),
                ("truncated", 200, b'{"result":'),
                ("bool", 200, b'{"result":true}'),
            ):
                trial = ROOT / f"uncertain-{label}.json"
                assert not trial.exists()
                write_paper_bytes_atomically(trial, original)
                calls = []

                def uncertain_reply(request):
                    op, script, n, k1, k2, *argv = json.loads(request.content)
                    if op == "EVAL_RO":
                        return compare_and_append(request)
                    assert op == "EVAL" and n == 2 and [k1, k2] == keys
                    assert argv[:2] == ["", ""] and argv[4:] == ["0", "0"]
                    assert not any(k in records for k in keys)
                    calls.append(request.content)
                    if code is None:
                        # Both new values have disappeared before the reply.
                        raise httpx.ReadTimeout("ambiguous after eviction", request=request)
                    return httpx.Response(code, content=body)

                with httpx.Client(transport=httpx.MockTransport(uncertain_reply)) as uncertain_http, patch.object(
                    bot.redis._http._client, "_delegate", uncertain_http
                ), patch.object(executor, "_receipt_path", return_value=trial):
                    assert bot._falcon_epoch_entry_evidence(ctx, manager_count=1) is None
                    reserved = trial.read_bytes()
                    state = json.loads(reserved)["status"]
                    assert bot._falcon_epoch_entry_evidence(ctx, manager_count=1) is None
                    assert trial.read_bytes() == reserved and receipt.read_bytes() == original
                    assert not any(k in records for k in keys)
                    if len(calls) != 1 or state != "ATTEMPTED":
                        invalid.append((label, len(calls), state))
            print("REDIS_UNCERTAIN unexpected", invalid, flush=True)
            assert not invalid
        if interrupt and cut in SPLIT:
            split_trial(ctx, cut)
            raise AssertionError("missing rejection interruption")
        if interrupt and cut in JSONL_CUTS:
            if JSONL_CUTS[cut][1] in ("limit", "over"):
                check_entry_capacity(ctx, JSONL_CUTS[cut][1])
            with interrupt_record(ctx, cut):
                if JSONL_CUTS[cut][0] == "denial":
                    reject_invalid()
                else:
                    run_cycle()
            raise AssertionError("record boundary not reached")
        with interrupt_after(ctx, cut, symbols) if interrupt else nullcontext():
            if phase == "recover" and recovery in ("scan-redis-crash", "scan-redis-save-failed"):
                import paper_executor_integrated as executor
                save = executor._save_receipt
                failures = []

                def stop_before_ack(context, body, **kwargs):
                    if body["status"] == "ACKNOWLEDGED":
                        failures.append(body["status"])
                        if recovery == "scan-redis-crash":
                            print("CRASH_BEFORE_ACK", len(attempts), flush=True)
                            os._exit(INTERRUPTED)
                        raise OSError("synthetic receipt write failure")
                    return save(context, body, **kwargs)

                with patch.object(executor, "_save_receipt", stop_before_ack):
                    run_cycle()
                assert failures == ["ACKNOWLEDGED"]
            elif phase == "recover" and cut == "split-slow":
                split_trial(ctx, cut, run_cycle)
            elif phase == "recover" and cut == "readers":
                check_busy_readers(ctx, client, auth, run_cycle)
            elif phase == "recover" and cut in SLOW_READERS:
                check_slow_reader(ctx, client, auth, run_cycle, SLOW_READERS[cut])
            else:
                run_cycle()
        if redis_race:
            assert len(attempts) == 9 and len(rejected) == 8 and applied == [tuple(keys)]
            uncertain = receipt.read_bytes()
            assert json.loads(uncertain)["status"] == "ATTEMPTED" and price.call_count == 1
            assert health()["falcon_paper_epoch_runtime_integration_ready"] is False
            saved = redis.read_bytes()
            # After an uncertain write, even a complete pair cannot finalize
            # the receipt if the authority changed during that read.
            samples.clear()
            with patch.object(executor, "read_paper_text", changed_latch), patch.object(
                bot.redis, "get", lambda key: samples.append(key) or get(key)
            ):
                assert bot._falcon_epoch_entry_evidence(ctx, manager_count=1) is None
                assert samples == keys and receipt.read_bytes() == uncertain
                assert not health()["falcon_paper_epoch_runtime_integration_ready"]
            print("LATCH_AFTER_LOSS verified=0", flush=True)
            run_cycle()
            assert json.loads(receipt.read_bytes())["status"] == "VERIFIED"
            assert len(attempts) == 9 and price.call_count == 1 and saved == redis.read_bytes()
            print("REDIS_LOST_REPLY attempts=1 applied=1 verified_on_reread=1", flush=True)
        if cut in CONFIRMATION_RACES:
            import paper_executor_integrated as executor

            receipt = ctx.epoch_dir / "paper_opening_receipt.json"
            changed = []
            lost = cut == "confirm-loss"
            transient = cut in ("confirm-timeout", "confirm-local")
            if cut in CONFIRMATION_CRASHES and phase != "open":
                doc = json.loads(receipt.read_bytes())
                row, = json.loads(ctx.state_path("paper_positions").read_bytes())
                assert doc["status"] == "VERIFIED" and row["trade_id"] == doc["trade_id"]
                assert row["status"] == "CLOSED" and row["close_reason"] == "PAPER_DISASTER_STOP"
                assert row["outcome_evaluated"] and len(ctx.state_path("outcome_log").read_bytes().splitlines()) == 1
                assert price.call_count == int(phase == "recover")
                assert not attempts and not bot.safe_send_telegram.called
                view = health()
                ready = phase == "replay"
                print("CONFIRM_CUT", cut, phase, "events", len(json.loads(records[keys[1]])),
                      "ready", view["falcon_paper_epoch_runtime_integration_ready"], flush=True)
                assert view["falcon_paper_epoch_runtime_integration_ready"] is ready
                assert view["falcon_paper_epoch_admission_ready"] is ready
                if not ready:
                    original = json.loads((ROOT / "fixture-only.displaced").read_bytes())
                    assert json.loads(records[keys[1]]) == original[1:]
                    assert view["falcon_paper_epoch_admission_status"].endswith("PROJECTION_CONFLICT")
                    ok, denied = bot._falcon_process_paper_entry_serialized(signal(symbols[1]), {})
                    assert not ok and not denied.get("paper_executor_called")
                    # Restore only the displaced bytes on the fake server.
                    put(keys[1], (ROOT / "fixture-only.displaced").read_text(encoding="utf-8"))
                restored = json.loads(records[keys[1]])
                assert restored[-1] == doc["event"] and len(restored) == (3 if cut == "confirm-prefix" else 1)
                assert not attempts and not bot.safe_send_telegram.called
                print("CRASH_RECOVERY", phase, "closed=1 outcomes=1 writes=0 ready=", ready, flush=True)
                return
            if phase == "replay":
                # Fresh process; the remote pair is now present even for a
                # durable conflict. Reappearing rows cannot clear the receipt.
                view = health()
                doc = json.loads(receipt.read_bytes())
                assert doc["status"] == ("VERIFIED" if transient else "CONFLICT")
                assert all(json.loads(records[key]) == [doc[name]]
                           for key, name in zip(keys, ("signal", "event")))
                assert view["falcon_paper_epoch_admission_ready"] is transient
                assert view["falcon_paper_epoch_runtime_integration_ready"] is transient
                assert not attempts and not price.called
                bot.safe_send_telegram.assert_not_called()
                print("CONFIRM_RESTART", cut, doc["status"], "ready", transient, "writes=0", flush=True)
                return
            barrier = []
            prior = []
            displaced = {}

            def inspect_confirmation(request):
                assert not bot.PAPER_STATE_LOCK._is_owned(), "disk mutex held during HTTP"
                assert json.loads(receipt.read_bytes())["status"] == "VERIFIED"
                assert bot.HEALTH["falcon_paper_epoch_projection_status"].endswith("_PENDING")
                barrier.append(request.content)
                if cut == "confirm-timeout":
                    raise httpx.ReadTimeout("final sample unavailable", request=request)
                if cut == "confirm-local":
                    # Revert just the synthetic receipt during final HTTP.
                    assert json.loads(prior[0])["status"] == "ACKNOWLEDGED"
                    write_paper_bytes_atomically(receipt, prior[0])

            def interfere():
                # The server changes after readback while the local temp file
                # is already synced but not yet published. No real Redis here.
                assert applied == [tuple(keys)] and not changed
                key = keys[int(lost)]
                changed.append(key)
                displaced[key] = records[key]
                put(key, "[]")

            def publish(path, content, **kwargs):
                nonlocal confirmation_hook
                if path == receipt and json.loads(content)["status"] == "VERIFIED":
                    prior.append(path.read_bytes())
                    if cut in CONFIRMATION_CRASHES:
                        write_paper_bytes_atomically(path, content, **kwargs)
                        assert path.read_bytes() == content and applied == [tuple(keys)] and len(attempts) == 1
                        assert not bot.safe_send_telegram.called
                        write_paper_bytes_atomically(ROOT / "fixture-only.displaced", records[keys[1]].encode())
                        events = json.loads(records[keys[1]])
                        if cut == "confirm-prefix":
                            assert [e["event_type"] for e in events] == ["TRADE_BLOCKED", "TRADE_BLOCKED", "SIGNAL"]
                        put(keys[1], json.dumps(events[1:]))
                        print("CRASH_VERIFIED published=1 confirmed=0 writes=1 notify=0", flush=True)
                        os._exit(INTERRUPTED)
                    confirmation_hook = inspect_confirmation
                    if not transient:
                        check = kwargs["after_temp_fsync"]

                        def change_then_check():
                            interfere()
                            check()

                        kwargs["after_temp_fsync"] = change_then_check
                return write_paper_bytes_atomically(path, content, **kwargs)

            def open_position(symbol):
                entry = signal(symbol)
                with patch("falcon_paper_epoch_sizing.time", wraps=time) as clock:
                    clock.time_ns.return_value = (entry["signal_ts"] + 900_001) * 1_000_000
                    return bot._falcon_process_paper_entry_serialized(entry, {})

            assert health()["falcon_paper_epoch_runtime_integration_ready"]
            if cut == "confirm-prefix":
                refusal = dict(event_type="TRADE_BLOCKED", result="DENY", execution_mode="PAPER",
                               paper_epoch_id=ctx.epoch_id, reasons=["FALCON_POSITION_ALREADY_OPEN"], warnings=[])
                refusal["execution_decision"] = dict(
                    allowed=False, decision="DENY", status="FALCON_PAPER_ADMISSION_STATE_CHANGED",
                    reasons=refusal["reasons"], warnings=[], sent=False, send_attempted=False,
                    exchange_executor_called=False,
                )
                put(keys[1], json.dumps([refusal, dict(refusal, symbol="ETHUSDT")]))
            with patch.object(executor, "write_paper_bytes_atomically", publish):
                ok, decision = open_position(symbols[0])
                if lost:
                    assert not ok and json.loads(receipt.read_bytes())["status"] == "ATTEMPTED"
                    run_cycle()
            confirmation_hook = None
            view = health()
            print("CONFIRM_RACE", cut, "changed", len(changed), "accepted", ok,
                  "notified", bot.safe_send_telegram.called, "status", json.loads(receipt.read_bytes())["status"],
                  "admission", view["falcon_paper_epoch_admission_ready"],
                  "runtime", view["falcon_paper_epoch_runtime_integration_ready"], flush=True)
            assert len(barrier) == (2 if cut == "confirm-timeout" else 1)
            assert changed == ([] if transient else [keys[int(lost)]])
            if cut == "confirm-local":
                assert receipt.read_bytes() == prior[0]
            else:
                assert json.loads(receipt.read_bytes())["status"] == ("VERIFIED" if transient else "CONFLICT")
            assert not ok and decision["position_persisted"] and decision["reconciliation_required"]
            assert not view["falcon_paper_epoch_admission_ready"]
            assert not view["falcon_paper_epoch_runtime_integration_ready"]
            bot.safe_send_telegram.assert_not_called()
            before = {path: path.read_bytes() for path in ctx.epoch_dir.iterdir()}
            again, denied = open_position(symbols[1])
            assert not again and not denied.get("paper_executor_called")
            assert before == {path: path.read_bytes() for path in ctx.epoch_dir.iterdir()}
            run_cycle()
            run_cycle()
            row, = json.loads(ctx.state_path("paper_positions").read_bytes())
            assert row["status"] == "CLOSED" and row["close_reason"] == "PAPER_DISASTER_STOP"
            assert row["outcome_evaluated"] and len(ctx.state_path("outcome_log").read_bytes().splitlines()) == 1
            assert len(attempts) == 1 and len(prior) == 1
            assert transient or records[changed[0]] == "[]"
            final = health()
            assert final["falcon_paper_epoch_admission_ready"] is transient
            assert final["falcon_paper_epoch_runtime_integration_ready"] is transient
            assert json.loads(receipt.read_bytes())["status"] == ("VERIFIED" if transient else "CONFLICT")
            bot.safe_send_telegram.assert_not_called()
            print("CONFIRM_REPLAY writes=1 closed=1 outcomes=1 second_entry=0 ready=", transient, flush=True)
            for key, value in displaced.items():
                put(key, value)  # Synthetic server restoration only, before a fresh process.
            return
        if cut == "normal-race":
            assert health()["falcon_paper_epoch_runtime_integration_ready"]
            entry = signal(symbols[0])
            with patch("falcon_paper_epoch_sizing.time", wraps=time) as clock:
                clock.time_ns.return_value = (entry["signal_ts"] + 900_001) * 1_000_000
                ok, decision = bot._falcon_process_paper_entry_serialized(entry, {})
            print("NORMAL_RACE preserved=", records.get(keys[0]) == foreign, "accepted=", ok,
                  "attempts=", len(attempts), "notified=", bot.safe_send_telegram.called, flush=True)
            assert records.get(keys[0]) == foreign and keys[1] not in records
            assert not ok and decision["position_persisted"] and decision["reconciliation_required"]
            bot.safe_send_telegram.assert_not_called()
            assert not health()["falcon_paper_epoch_admission_ready"]
            run_cycle()
            run_cycle()
            row, = json.loads(ctx.state_path("paper_positions").read_bytes())
            assert row["status"] == "CLOSED" and row["close_reason"] == "PAPER_DISASTER_STOP"
            assert len(attempts) == len(rejected) == 1 and not applied
            assert records.get(keys[0]) == foreign and keys[1] not in records
            assert not health()["falcon_paper_epoch_admission_ready"]
            return
        if phase == "open" and scanner:
            assert health()["falcon_paper_epoch_runtime_integration_ready"]
            if cut == "integrity":
                before = {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()}
                with patch.object(bot, "FALCON_EVENTS_MAX_SERIALIZED_BYTES", 2), patch.object(
                    bot, "exchange", cycles.public_feed()
                ):
                    assert cycles.scan_once(bot, ROOT, ctx.signal_candle_cutoff_ms + 86_400_000) == 0
                status = bot.HEALTH["last_execution_decision"]["status"]
                print("SCAN_FULL", status, "history", [k in records for k in keys], flush=True)
                assert status == "FALCON_PAPER_EPOCH_HISTORY_FULL" and not any(k in records for k in keys)
                assert before == {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()}
                bot.safe_send_telegram.assert_not_called()
                check_unpaired(SYMBOLS[0])
                check_observation_scope()
                # Losing the candle memo may resubmit a rejected observation.
                # A newly discovered conflict never authorizes another append.
                conflict = json.dumps([dict(event_type="UNKNOWN", execution_mode="PAPER",
                                            paper_epoch_id=ctx.epoch_id)])
                with patch.object(bot, "get_last_candles_by_symbol", return_value={}), projection_response(
                    bot, return_value=["", -2, conflict, -1]
                ) as sample, patch.object(bot, "exchange", cycles.public_feed()):
                    assert cycles.scan_once(bot, ROOT, ctx.signal_candle_cutoff_ms + 86_400_000) == 0
                assert sample.called and not health()["falcon_paper_epoch_runtime_integration_ready"]
                print("SCAN_CONFLICT", bot.HEALTH["falcon_paper_epoch_projection_status"],
                      "history", [k in records for k in keys], flush=True)
                assert not any(k in records for k in keys)
                assert before == {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()}
                bot.safe_send_telegram.assert_not_called()
                run_cycle()
                assert health()["falcon_paper_epoch_runtime_integration_ready"]
            if cut in CAPTURES:
                capture_entry(bot, ctx, cycles, records, cut)
            open_from_scanner(bot, ctx, cycles, cut, symbols)
        elif phase == "open":
            assert health()["falcon_paper_epoch_runtime_integration_ready"]
            for symbol in symbols:
                if cut == "entry" and symbol == SYMBOLS[1]:
                    check_unpaired(symbol)
                    # No remaining room for this fill's evidence. The first
                    # position, receipt and both streams must survive intact.
                    def snapshot():
                        return {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()}, redis.read_bytes()

                    before = snapshot()
                    assert len(json.loads(records[keys[1]])) == 1
                    for limit, value in (("FALCON_EVENTS_MAX_COUNT", 1),
                                         ("FALCON_EVENTS_MAX_SERIALIZED_BYTES", len(records[keys[1]].encode()))):
                        trial = signal(symbol)
                        with patch.object(bot, limit, value), patch(
                            "falcon_paper_epoch_sizing.time", wraps=time
                        ) as clock, patch.object(bot, "safe_send_telegram") as notify:
                            clock.time_ns.return_value = (trial["signal_ts"] + 900_001) * 1_000_000
                            ok, denied = bot._falcon_process_paper_entry_serialized(trial, {})
                            print("PREFILL", limit, denied["status"], "changed", before != snapshot(), flush=True)
                            assert not ok and denied["status"] == "FALCON_PAPER_EPOCH_HISTORY_FULL"
                            assert not denied.get("position_persisted") and before == snapshot()
                            notify.assert_not_called()
                barrier = nullcontext()
                if symbol == symbols[-1] and cut in ENTRY_CUTS:
                    barrier = interrupt_after(ctx, cut, symbols)
                first_only = sys.argv[1] == "first-receipt"
                if cut == "receipt-only" and symbol == (symbols[0] if first_only else symbols[-1]):
                    import paper_executor_integrated as executor

                    def before_position(path, rows, *, before_publish):
                        assert path == ctx.state_path("paper_positions") and len(rows) == (1 if first_only else 2)
                        assert executor._read_receipt(ctx)["trade_id"] == rows[-1]["trade_id"]
                        print("CRASH_AFTER receipt before position", flush=True)
                        os._exit(INTERRUPTED)

                    if sys.argv[1] == "receipt-unconfirmed":
                        import stat

                        sync = os.fsync
                        lost = []

                        def lose_receipt_ack(fd):
                            if not lost and stat.S_ISDIR(os.fstat(fd).st_mode):
                                doc = executor._read_receipt(ctx)
                                if doc["status"] == "PENDING":
                                    lost.append(doc)
                                    raise OSError("offline receipt directory fsync")
                            return sync(fd)

                        barrier = patch.object(os, "fsync", lose_receipt_ack)
                    else:
                        barrier = patch.object(executor, "_write_json", before_position)
                with barrier:
                    entry = signal(symbol)
                    with patch("falcon_paper_epoch_sizing.time", wraps=time) as clock:
                        clock.time_ns.return_value = (entry["signal_ts"] + 900_001) * 1_000_000
                        if cut == "quotes" and symbol == SYMBOLS[0]:
                            ok, decision = delayed_open(bot, entry)
                        elif cut in OVERLAP and symbol == symbols[-1]:
                            ok, decision = overlapping_entry(bot, ctx, entry, cut)
                        elif cut == "split-parallel" and symbol == symbols[-1]:
                            ok, decision = split_trial(
                                ctx, cut, lambda: bot._falcon_process_paper_entry_serialized(entry, {})
                            )
                        else:
                            ok, decision = bot._falcon_process_paper_entry_serialized(entry, {})
                    if symbol == symbols[-1] and sys.argv[1] == "receipt-unconfirmed":
                        assert not ok and decision["status"] == "FALCON_PAPER_EPOCH_OPENING_NOT_PREPARED"
                        assert lost == [executor._read_receipt(ctx)]
                        assert decision["reconciliation_required"] is True
                        assert decision["position_persisted"] is None
                        assert not bot.HEALTH["falcon_paper_epoch_runtime_integration_ready"]
                        assert not health()["falcon_paper_epoch_admission_ready"]
                        assert not decision["sent"] and not decision["exchange_executor_called"]
                        print("UNCONFIRMED_RECEIPT_NO_SECOND_FILL", flush=True)
                        os._exit(INTERRUPTED)
                    assert ok and decision["status"] == "PAPER_OPENED", decision["status"]
                    assert decision["exchange_executor_called"] is False
            if cut == "selectors":
                check_manual_selectors(ctx, client, auth)
        if phase == "replay" and scanner:
            replay_from_scanner(bot, ctx, cycles, records, health)
        elif phase == "replay":
            for symbol in symbols:
                entry = signal(symbol)
                if len(symbols) == 1:
                    # Replay the original, still-eligible candle, not an expired substitute.
                    with patch("falcon_paper_epoch_sizing.time", wraps=time) as clock:
                        clock.time_ns.return_value = (entry["signal_ts"] + 900_001) * 1_000_000
                        ok, decision = bot._falcon_process_paper_entry_serialized(entry, {})
                    print("SOLO_REPLAY", decision["status"], flush=True)
                else:
                    ok, decision = bot._falcon_process_paper_entry_serialized(entry, {})
                assert not ok and not decision.get("exchange_executor_called")
        if phase == "replay":
            if cut == "framing-http":
                check_http_record_boundary(ctx, client, auth)
            elif scanner and cut == "integrity":
                check_projection_samples(bot, ctx, records, health, client, auth)
            elif cut in ("integrity", "proof"):
                verify_result_identity(ctx, health, client, auth, proof_only=cut == "proof")
        h = health()
        if cut == "capacity-http" or cut in ("jsonl-denial-limit", "jsonl-denial-over"):
            check_capacity_http(ctx, h, phase)
            if cut == "capacity-http" and phase == "replay":
                check_capacity_aliases(ctx, client, auth)
        if cut in ("missing-readers", "mixed-readers"):
            check_reader_scope(ctx, client, auth, phase, cut == "mixed-readers")
        print("CYCLE", phase, "quotes", price.call_count, "pending", h["falcon_paper_epoch_pending_outcome"],
              "ready", h["falcon_paper_epoch_runtime_integration_ready"], "admission",
              h["falcon_paper_epoch_admission_status"], flush=True)
        if cut in OVERLAP:
            log = [json.loads(s) for s in ctx.state_path("paper_log").read_bytes().splitlines()]
            denied = sum(e["event"] == "PAPER_INVALID_PLAN" for e in log)
            print("OVERLAP", phase, "audit", denied, "records", len(log), flush=True)
            complete = check_append_recovery(ctx, records, h, phase, price.call_count)
            if phase == "open":
                if not complete:
                    assert cut == "overlap-last"
                else:
                    assert len(log) == 2 + denied
            if phase == "replay":
                assert denied == 1, "lost rejection during concurrent opening"
            if phase != "open":
                return complete
        if cut in SPLIT:
            audit_complete = check_split(ctx, phase, cut, h, price.call_count)
            assert check_append_recovery(ctx, records, h, phase, price.call_count)
            return audit_complete
        if cut in JSONL_CUTS:
            complete = check_append_recovery(ctx, records, h, phase, price.call_count)
            if phase == "open":
                assert complete
            return complete
        if phase in ("recover", "replay") and len(symbols) == 2 and cut in ("control", *ENTRY_CUTS):
            rows = json.loads(ctx.state_path("paper_positions").read_bytes())
            by_symbol = {r["symbol"]: r for r in rows}
            assert len(rows) == len(by_symbol) == len(symbols)
            for name in symbols:
                pair = name.removesuffix("USDT") + "/USDT:USDT"
                calls = sum(c.args == (pair,) for c in price.call_args_list)
                print("PROTECTION", phase, name, "quotes", calls, by_symbol[name]["status"],
                      by_symbol[name]["close_reason"], flush=True)
        if phase == "idle":
            assert price.call_count == h["falcon_paper_epoch_open_positions"] == 1
            assert h["falcon_paper_epoch_simulated_disaster_closes"] == 1
        if cut == "quotes":
            assert h["falcon_paper_epoch_runtime_integration_ready"]
            assert price.call_count == (1 if phase == "recover" else 0)
        if cut == "ordering":
            assert h["falcon_paper_epoch_runtime_integration_ready"]
            assert price.call_count == {"mark": 2, "recover": 1}.get(phase, 0)
            if phase == "recover":
                rows = json.loads(ctx.state_path("paper_positions").read_bytes())
                assert all(r["management_cycles"] == 2 and r["last_ticker_ms"] > int(
                    stamp_record.read_text(encoding="ascii")) for r in rows)
        if untrusted:
            rows = json.loads(ctx.state_path("paper_positions").read_bytes())
            print("INDICATOR", phase, [(r["side"], r["status"], r["sl_current"]) for r in rows],
                  "ready", h["falcon_paper_epoch_runtime_integration_ready"], flush=True)
            assert price.call_count == feed.fetch_ohlcv.call_count == 2
            assert all(r["status"] == "OPEN" and r["tp50_hit"] and r["breakeven"] for r in rows)
            expected = {"LONG": 100., "SHORT": 100.} if phase == "untrusted" else {"LONG": 117., "SHORT": 83.}
            assert {r["side"]: r["sl_current"] for r in rows} == expected
            assert not h["falcon_paper_epoch_runtime_integration_ready"]
            assert "PAPER_TRAILING_STOP_CALCULATION_FAILED" in h["falcon_paper_epoch_manager_status"]
            assert all("_epoch_quote_ms" not in row for row in rows)
            before = ctx.state_path("paper_positions").read_bytes()
            ok, decision = bot._falcon_process_paper_entry_serialized(signal_for(ctx, "SOLUSDT"), {})
            assert not ok and decision["status"] == h["falcon_paper_epoch_runtime_integration_status"]
            assert not decision.get("paper_executor_called") and not decision["exchange_executor_called"]
            assert ctx.state_path("paper_positions").read_bytes() == before
            return
        if trailing:
            assert price.call_count == (2 if phase in ("advance", "recover") else 0)
            assert feed.fetch_ohlcv.call_count == (2 if phase == "advance" else 0)
            assert h["falcon_paper_epoch_runtime_integration_ready"]
            assert h["falcon_paper_epoch_open_positions"] == (2 if phase in ("open", "advance") else 0)
            assert h["falcon_paper_epoch_pending_outcome"] == h["falcon_paper_epoch_lifecycle_outbox_pending"] == 0
            if phase == "advance":
                rows = json.loads(ctx.state_path("paper_positions").read_bytes())
                assert {r["side"]: r["sl_current"] for r in rows} == {"LONG": 117., "SHORT": 83.}
                assert all(r["tp50_hit"] and r["breakeven"] and r["trailing_active"] for r in rows)
        else:
            feed.fetch_ohlcv.assert_not_called()
        if not h["falcon_paper_epoch_admission_ready"]:
            assert h["falcon_paper_epoch_runtime_integration_ready"] is False
        if recovery and phase != "open":
            receipt = json.loads((ctx.epoch_dir / "paper_opening_receipt.json").read_bytes())
            status = receipt["status"]
            recovering = phase == "recover"
            uncertain = recovery in ("scan-redis-denied", "scan-redis-save-failed", "scan-redis-crash")
            timeout = recovery in ("scan-redis-timeout", "scan-redis-late-loss")
            retained = recovery in ("scan-redis-timeout", "scan-redis-save-failed")
            restored = not recovering and retained
            print("ACK_PROOF", phase, status, "writes", len(attempts), "retained", len(applied),
                  "read_timeouts", len(read_failures), flush=True)
            assert price.call_count == int(recovering)
            row, = json.loads(ctx.state_path("paper_positions").read_bytes())
            assert row["status"] == "CLOSED" and row["close_reason"] == "PAPER_DISASTER_STOP"
            assert row["outcome_evaluated"] is True and receipt["trade_id"] == row["trade_id"]
            assert len(attempts) == int(recovering)
            assert len(applied) == int(recovering and retained)
            assert len(read_failures) == (2 if recovering and timeout else 0)
            bot.safe_send_telegram.assert_not_called()
            if restored:
                assert status == "VERIFIED"
                return solo_recovered(ctx, client, auth, phase, h)
            expected = "ATTEMPTED" if uncertain else "ACKNOWLEDGED" if recovering and timeout else "CONFLICT"
            assert status == expected, (status, expected)
            assert h["falcon_paper_epoch_runtime_integration_ready"] is False
            assert h["falcon_paper_epoch_admission_ready"] is False
            return True
        if len(symbols) == 1 and phase in ("recover", "observe", "replay"):
            return solo_recovered(ctx, client, auth, phase, h)
        if len(symbols) == 2 and phase in ("recover", "replay") and cut in ("control", *ENTRY_CUTS):
            from falcon_paper_epoch_sizing import epoch_entry_projections_match
            rows = json.loads(ctx.state_path("paper_positions").read_bytes())
            signals = json.loads(records.get(ctx.redis_key("falcon:signals"), "[]"))
            events = json.loads(records.get(ctx.redis_key("falcon:events"), "[]"))
            matched = epoch_entry_projections_match(ctx, rows, signals, events)
            return (matched and h["falcon_paper_epoch_runtime_integration_ready"] is True
                    and h["falcon_paper_epoch_admission_ready"] is True
                    and h["falcon_paper_epoch_pending_outcome"] == h["falcon_paper_epoch_open_positions"] == 0)


def check_capacity_http(ctx, data, phase):
    import paper_lifecycle as lifecycle
    import outcome_evaluator as results

    limit = 16 * 1024 * 1024
    assert lifecycle._PAPER_LIFECYCLE_LOG_MAX_BYTES == results._FALCON_PAPER_EPOCH_OUTCOME_LOG_MAX_BYTES == limit
    counts = data.get("falcon_paper_epoch_log_capacity")
    assert counts and set(counts) == {"paper_log", "lifecycle_log", "outcome_log"}, "log capacity unknown"
    for key, item in counts.items():
        used = ctx.state_path(key).stat().st_size
        assert item == {"bytes": used, "read_limit_bytes": limit, "remaining_bytes": max(0, limit - used),
                        "status": "EXCEEDED" if used > limit else "AT_LIMIT" if used == limit else "BELOW_LIMIT"}
    print("CAPACITY", phase, counts["paper_log"], flush=True)


def check_capacity_aliases(ctx, client, auth):
    import paper_executor_integrated as executor

    field = "falcon_paper_epoch_log_capacity"
    assert field not in executor.paper_integrated_health()
    stat = executor.paper_file_stat
    missing = None

    def view(path, **kwargs):
        if path == missing:
            raise FileNotFoundError
        return stat(path, **kwargs)

    for url in ("/paper_integrated/health", "/paper/integrated/health", "/paperintegratedhealth"):
        assert client.get(url).status_code == 401
        reply = client.get(url, auth=auth)
        assert reply.status_code == 200 and reply.cache_control.no_store
        check_capacity_http(ctx, reply.get_json(), url)
        for name in ("paper_log", "lifecycle_log", "outcome_log"):
            missing = ctx.state_path(name)
            with patch.object(executor, "paper_file_stat", view):
                missing_reply = client.get(url, auth=auth)
                assert missing_reply.status_code == 200 and missing_reply.cache_control.no_store
                assert missing_reply.get_json()[field][name] is None
    for url in ("/paper_integrated/log", "/paper_integrated/open", "/paper_integrated/falcon_epoch/state"):
        assert field not in client.get(url, auth=auth).get_json()


def check_http_record_boundary(ctx, client, auth):
    from contextlib import ExitStack
    import paper_executor_integrated as executor
    import paper_lifecycle as lifecycle
    import outcome_evaluator as results
    from paper_state_storage import read_paper_text

    before = {p: p.read_bytes() for p in ROOT.rglob("*") if p.is_file()}
    failures = []
    for key, urls in (
        ("paper_log", ("/paper_integrated/log", "/paper/integrated/log", "/paperintegratedlog")),
        ("lifecycle_log", ("/paper_lifecycle/log", "/paper/lifecycle/log", "/paperlifecyclelog", "/paperlog")),
        ("outcome_log", ("/outcome/log", "/outcome_evaluator/log", "/outcome/stats", "/outcome_evaluator/stats",
                         "/outcome/health", "/outcome_evaluator/health")),
    ):
        target = ctx.state_path(key)
        assert before[target].endswith(b"}\n")
        observed = []

        def view(path, *args, **kwargs):
            text = read_paper_text(path, *args, **kwargs)
            if path == target:
                observed.append(path)
                return text[:-1] if broken else text
            return text

        with ExitStack() as stack:
            for module in (executor, lifecycle, results):
                stack.enter_context(patch.object(module, "read_paper_text", view))
            for broken in (False, True):
                observed.clear()
                assert executor.paper_integrated_health()["falcon_paper_epoch_admission_ready"] is (not broken)
                assert observed
                for path in (*urls, "/paper_integrated/health", "/paper/integrated/health", "/paperintegratedhealth",
                             "/paper_integrated/falcon_epoch/state", "/paper/integrated/falcon-epoch/state"):
                    assert client.get(path).status_code == 401
                    observed.clear()
                    reply = client.get(path, auth=auth)
                    assert observed and reply.status_code == 200 and reply.cache_control.no_store, (key, path)
                    data = reply.get_json()
                    if path in urls:
                        if path.endswith("/health"):
                            accepted = data["falcon_paper_epoch_routing_ready"]
                        else:
                            accepted = data["ok"]
                        if broken and accepted is False:
                            assert data.get("items") is data.get("count") is data.get("stats") is None
                    elif path.endswith("/state"):
                        accepted = data.get("outcome_confirmed", False)
                        if key != "paper_log" or not broken:
                            assert data["ok"] and data["count"] == 2
                        if broken and accepted is False:
                            assert data["pending_outcome"] is None
                    else:
                        accepted = data["falcon_paper_epoch_admission_ready"]
                        if broken and accepted is False:
                            assert data["falcon_paper_epoch_runtime_integration_ready"] is False
                            assert data["falcon_paper_epoch_pending_outcome"] is None
                    if accepted is not (not broken):
                        failures.append((key, broken, path))
                print("FRAMING", key, "unterminated", broken,
                      "wrong", sum(f[:2] == (key, broken) for f in failures), "of", len(urls) + 5, flush=True)
    assert {p: p.read_bytes() for p in ROOT.rglob("*") if p.is_file()} == before
    assert not failures, ("log framing unverified", len(failures), failures[:2])


def check_append_recovery(ctx, records, health, phase, quotes):
    from falcon_paper_epoch_sizing import epoch_entry_projections_match

    rows = json.loads(ctx.state_path("paper_positions").read_bytes())
    assert len(rows) == 2 and {r["symbol"] for r in rows} == set(SYMBOLS)
    ids = {r["trade_id"] for r in rows}
    assert len(ids) == 2 and all(r["simulated_fill"]["exchange_order_sent"] is False for r in rows)
    signals, events = (json.loads(records[ctx.redis_key("falcon:" + k)]) for k in REDIS_CUTS)
    projected = epoch_entry_projections_match(ctx, rows, signals, events)
    streams = {}
    issues = []
    for key in ("paper_log", "lifecycle_log", "outcome_log"):
        raw = ctx.state_path(key).read_bytes()
        if raw and not raw.endswith(b"\n"):
            issues.append(key + ":unterminated")
        parsed = []
        for line in raw.split(b"\n"):
            if line:
                try:
                    parsed.append(json.loads(line))
                except ValueError:
                    issues.append(key + ":malformed")
        streams[key] = parsed
    entries = [e["trade_id"] for e in streams["paper_log"] if e["event"] == "PAPER_TRADE_OPENED"]
    if set(entries) != ids or len(entries) != 2:
        issues.append("paper_log:opening_mismatch")
    if phase == "open":
        assert projected and quotes == 0
        assert all(r["status"] == "OPEN" for r in rows)
        if issues:
            assert issues == ["paper_log:opening_mismatch"] and len(entries) == 1
            assert health["falcon_paper_epoch_runtime_integration_ready"] is False
            return False
        assert health["falcon_paper_epoch_runtime_integration_ready"] is True
        return True
    closed = [r for r in rows if r["status"] == "CLOSED" and r["close_reason"] == "PAPER_DISASTER_STOP"
              and r["exit_price"] == 94.]
    pending = sum(len(r.get("_lifecycle_pending_events", [])) for r in rows)
    stats = json.loads(ctx.state_path("outcome_stats").read_bytes())
    settled = result_evidence(ctx.epoch_id, rows, streams["outcome_log"], stats)
    print("FRAMING", phase, "defects", issues, "stops", len(closed), "queued", pending,
          "transitions", len(streams["lifecycle_log"]), "outcomes", len(streams["outcome_log"]),
          "markers", len(stats.get("evaluated_trade_ids", [])), "settled", settled, flush=True)
    return (not issues and len(closed) == 2 and pending == 0 and projected and settled
            and health["falcon_paper_epoch_admission_ready"] is True
            and health["falcon_paper_epoch_runtime_integration_ready"] is True
            and health["falcon_paper_epoch_pending_outcome"] == health["falcon_paper_epoch_open_positions"] == 0)


def configure_worker(fixture):
    """Install the same offline guards and synthetic PAPER settings in each process."""
    guards = runpy.run_path(str(HERE.with_name("run_falcon_pilot_minimal_offline.py")))
    assert guards["socket"].create_connection is guards["forbidden"]
    assert not guards["_LOOPBACK_SERVER_ONLY"]
    auth = ("synthetic", "offline-only")
    os.environ.update(
        CENTRAL_DATA_DIR=str(ROOT), DATA_DIR=str(ROOT),
        TRADE_REGISTRY_FILE=str(ROOT / "trade_registry.json"), TRADE_LIFECYCLE_SHADOW_DATA_DIR=str(ROOT),
        CENTRAL_FALCON_PAPER_EPOCH_ID=fixture.EPOCH, CENTRAL_FALCON_PAPER_EPOCH_SOURCE_COMMIT=fixture.COMMIT,
        CENTRAL_PAPER_EXECUTION_ENABLED="true", ENABLE_REAL_TRADING="false", FALCON_MODE="PAPER",
        BROKER_DRY_RUN="true", CENTRAL_REAL_EXECUTION_ENABLED="false", CENTRAL_REAL_PILOT_ENABLED="false",
        ENABLE_FALCON="true", CENTRAL_DEFER_BOT_STARTUP="1", FALCON_PAPER_NOTIONAL_USDT="10",
        RENDER="true", RENDER_SERVICE_ID="synthetic", RENDER_GIT_COMMIT=fixture.COMMIT,
        CENTRAL_PERSONAL_HTTP_USER=auth[0], CENTRAL_PERSONAL_HTTP_PASSWORD=auth[1],
        UPSTASH_REDIS_REST_URL="https://example.invalid", UPSTASH_REDIS_REST_TOKEN="fake",
    )
    return auth


def capture_result(ctx, phase, cycle):
    """Compare complete proposed writes with independent evaluation of the same close."""
    from datetime import datetime
    import outcome_evaluator as evaluator

    paths = {ctx.state_path(k): k for k in ("paper_positions", "outcome_log", "outcome_stats")}
    proposals = {}

    def collect(path, item):
        assert path == tuple(paths)[len(proposals)]
        proposals[paths[path]] = json.loads(json.dumps(item, allow_nan=False))
        if len(proposals) == 3:
            row, = json.loads(ctx.state_path("paper_positions").read_bytes())
            assert row["status"] == "CLOSED" and row["outcome_evaluated"] is False
            assert not ctx.state_path("outcome_log").read_bytes()
            assert not json.loads(ctx.state_path("outcome_stats").read_bytes())["evaluated_trade_ids"]
            assert result_evidence(ctx.epoch_id, proposals["paper_positions"],
                                   [proposals["outcome_log"]], proposals["outcome_stats"])
            cut_proposals(ctx, proposals, "capture-result")
        return True

    # Derive the comparison clock from the closed position, never the witness.
    def timestamp():
        row, = json.loads(ctx.state_path("paper_positions").read_bytes())
        return row["closed_epoch"] + 0.125 if row["status"] == "CLOSED" else time.time()

    def stamp():
        return datetime.fromtimestamp(timestamp()).strftime("%d/%m/%Y %H:%M:%S")

    with patch.object(evaluator, "time", wraps=time) as clock, patch.object(evaluator, "_now_br", stamp):
        clock.time.side_effect = timestamp
        if phase == "capture":
            with patch.object(evaluator, "_write_json", collect), patch.object(evaluator, "_append_jsonl", collect):
                cycle()
            raise AssertionError("incomplete evaluator proposal")
        return cycle()


def worker(fixture, phase, case, symbols, *, scanner=False):
    auth = configure_worker(fixture)
    import falcon_epoch_runtime_fixture as cycles
    if case in BOOT_PROOFS:
        import falcon_paper_epoch_registry as registry
        try:
            ctx = registry.load_configured_active_falcon_paper_epoch_context(data_root=ROOT)
        except ValueError as exc:
            assert str(exc) in ("FALCON_PAPER_EPOCH_SOURCE_COMMIT_MISMATCH",
                                "FALCON_PAPER_EPOCH_MANIFEST_INVALID")
            shutdown = cycles.runtime_cycle("unbound", None, None, ROOT, None)
            shutdown()
            print("BOOT refused", case, str(exc), "legacy fallback blocked", flush=True)
            return True
        assert ctx is not None
        print("BOOT accepted", case, "checking scanner", flush=True)
        case = "control"
    import exchange_manager
    with patch.object(exchange_manager, "get_exchange", return_value=object()):
        import central_wsgi
        client = central_wsgi.app.test_client()
        bot, shutdown = cycles.start_falcon(central_wsgi.central_main, client)
    assert bot.FALCON_PAPER_EPOCH_CONTEXT.epoch_id == fixture.EPOCH
    try:
        if case == "capture-result" and phase in ("capture", "recover"):
            def cycle():
                return exercise(bot, client, auth, "recover", "control", cycles, symbols, scanner=True)
            return capture_result(bot.FALCON_PAPER_EPOCH_CONTEXT, phase, cycle)
        if case in CAPTURES:
            # Both processes see the same clock inputs, not each other's proposals.
            from datetime import datetime
            import paper_executor_integrated as executor
            ts = (bot.FALCON_PAPER_EPOCH_CONTEXT.signal_candle_cutoff_ms + 173_701_000) / 1000
            sp = datetime.fromtimestamp(ts, bot.TIMEZONE_BR)
            with patch.object(executor, "time", wraps=time) as clock, patch.object(
                executor, "_now_br", return_value=datetime.fromtimestamp(ts).strftime("%d/%m/%Y %H:%M:%S")
            ), patch.object(bot, "agora_sp", return_value=sp), patch.object(
                bot.cq_framework, "agora_sp", return_value=sp
            ):
                clock.time.return_value = ts
                cut = case if phase == "capture" else "control"
                return exercise(bot, client, auth, "open", cut, cycles, symbols, scanner=True)
        return exercise(bot, client, auth, phase, case, cycles, symbols, scanner=scanner)
    finally:
        shutdown()


def scanner_evidence(epoch_dir, signal, phase):
    """Parent only. Observe the originals; never repair from this witness."""
    import hashlib

    def lines(name):
        return [json.loads(line) for line in (epoch_dir / name).read_bytes().splitlines()]

    row, = json.loads((epoch_dir / "paper_integrated_positions.json").read_bytes())
    seen = json.loads((epoch_dir / "paper_integrated_seen.json").read_bytes())
    logs = [e for e in lines("paper_integrated_executor_log.jsonl") if e["event"] == "PAPER_TRADE_OPENED"]
    redis = json.loads((ROOT / "fake-redis.json").read_bytes())
    prefix = "falcon:paper_epochs:" + epoch_dir.name + ":"
    assert all(key.startswith(prefix) for key in redis)
    signals = json.loads(redis.get(prefix + "signals", "[]"))
    events = [e for e in json.loads(redis.get(prefix + "events", "[]")) if e["event_type"] == "SIGNAL"]
    assert row["paper_epoch_id"] == epoch_dir.name and row["mode"] == "PAPER"
    assert row["real_exchange_order_id"] is None and row["exchange_executor_called"] is False
    plan = row["raw_plan"]
    payload = plan["payload"]
    trade, key = row["trade_id"], row["idempotency_key"]
    assert key == plan["idempotency_key"] == "FALCON-PAPER-EPOCH:" + epoch_dir.name + ":" + signal["signal_id"]
    assert payload["signal_id"] == signal["signal_id"]
    birth = signal["signal_identity_provenance"]["canonical_material_json"]
    assert payload["signal_birth_json"] == birth
    assert hashlib.sha256(birth.encode()).hexdigest().upper() == payload["signal_identity_receipt"]["sha256"]
    assert row["sl_initial"] == signal["stop"] == row["simulated_disaster_stop"]["trigger_price"]
    assert 94 < signal["stop"] < 98 and signal["entry"] == row["simulated_fill"]["price"] == 100
    assert row["simulated_fill"]["filled_quantity"] == row["simulated_disaster_stop"]["quantity"] == 0.1
    if seen:
        assert list(seen) == [key] and seen[key]["trade_id"] == trade
    if logs:
        opening, = logs
        assert opening["trade_id"] == trade and opening["idempotency_key"] == key
        origin = opening["result"]["position"]
        assert origin["raw_plan"] == plan and origin["simulated_fill"] == row["simulated_fill"]
        assert origin["simulated_disaster_stop"] == row["simulated_disaster_stop"]
    if signals:
        stored, = signals
        assert stored == dict(signal, paper_epoch_id=epoch_dir.name, execution_mode="PAPER",
                              paper_executor_trade_id=trade)
    if events:
        event, = events
        assert event["trade_id"] == signal["id"] and event["paper_executor_trade_id"] == trade
        assert event["execution_decision"]["idempotency_key"] == key
        assert event["execution_decision"]["trade_id"] == trade
        assert event["created_at"] and event["score"] == signal["score_falcon"]
    counts = tuple(map(len, (seen, logs, signals, events)))
    missing = [k for k in ("score_falcon", "atr", "volume_rel", "adx", "created_at")
               if k in signal and k not in row and k not in payload]
    print("EVIDENCE", phase, "seen/log/signals/events", counts, "absent from plan+position", missing, flush=True)
    return counts


def verify(epoch_dir, opened, *, trailing, scanner_stop=None):
    def lines(filename):
        return [json.loads(row) for row in (epoch_dir / filename).read_bytes().splitlines()]

    rows = json.loads((epoch_dir / "paper_integrated_positions.json").read_bytes())
    assert len(rows) == len(opened) > 0
    assert {r["trade_id"]: r["symbol"] for r in rows} == opened
    events = lines("paper_lifecycle_log.jsonl")
    outcomes = lines("outcome_evaluator_log.jsonl")
    stats = json.loads((epoch_dir / "outcome_stats.json").read_bytes())
    print("FINAL", [row["status"] for row in rows], "transitions", len(events), "outcomes", len(outcomes))
    for r in rows:
        assert r["simulated_fill"]["exchange_order_sent"] is False
        assert r["simulated_fill"]["filled_quantity"] == 0.1
        short = trailing and r["symbol"] == SYMBOLS[1]
        assert r["side"] == ("SHORT" if short else "LONG")
        expected_stop = scanner_stop if scanner_stop is not None else (105. if short else 95.)
        assert r["simulated_disaster_stop"]["trigger_price"] == expected_stop
        assert r["status"] == "CLOSED" and r["outcome_evaluated"] is True
        expected_exit = {"LONG": 115., "SHORT": 85.}[r["side"]] if trailing else 94.
        assert r["exit_price"] == expected_exit
        assert r["close_reason"] == ("STOP_HIT" if trailing else "PAPER_DISASTER_STOP")
        if trailing:
            assert [e["paper_event"] for e in events if e["trade_id"] == r["trade_id"]] == [
                "PAPER_TP50_HIT", "PAPER_BREAKEVEN_SET", "PAPER_TRAILING_STOP_SET", "PAPER_TRADE_CLOSED",
            ]
            result, = [e["outcome"] for e in outcomes if e["outcome"]["trade_id"] == r["trade_id"]]
            assert result["pnl_pct"] == r["pnl_pct"] == 15. and result["r_result"] == r["r_result"] == 3.
            assert result["side"] == r["side"] and result["exit_price"] == r["exit_price"]
            assert stats["by_side"][r["side"]]["trades"] == 1
    entries = [e for e in lines("paper_integrated_executor_log.jsonl") if e["event"] == "PAPER_TRADE_OPENED"]
    trades = stats.get("global", {}).get("trades")
    assert len(entries) == len(outcomes) == trades == len(opened), (
        "entry/event/stat/position counts", len(entries), len(outcomes), trades, len(opened))
    assert len(events) == len(opened) * (4 if trailing else 1)
    for stream in (entries, events, outcomes):
        assert all(e["paper_epoch_id"] == epoch_dir.name for e in stream)
    assert {e["trade_id"] for e in entries} == {e["trade_id"] for e in events} == set(opened)
    assert {e["outcome"]["trade_id"] for e in outcomes} == set(opened)
    assert len(stats["evaluated_trade_ids"]) == len(opened) and set(stats["evaluated_trade_ids"]) == set(opened)


def forbid_proposal_read(event, args):
    if event == "open" and isinstance(args[0], (str, bytes)):
        if "fixture-only.proposal" in os.fsdecode(args[0]):
            os._exit(75)  # A swallowed exception must not allow a successful test.


def verify_capture(fixture, epoch_dir, witness, case):
    assert json.loads((epoch_dir / "paper_integrated_positions.json").read_bytes()) == []
    assert json.loads((epoch_dir / "paper_integrated_seen.json").read_bytes()) == {}
    assert not (epoch_dir / "paper_integrated_executor_log.jsonl").read_bytes()
    records = json.loads((ROOT / "fake-redis.json").read_bytes())
    assert all(not k.endswith((":signals", ":events")) for k in records)
    target = ROOT / "fixture-only.proposal"
    if case == "capture-staged":
        assert not target.exists() and len(list(ROOT.glob(".fixture-only.proposal.*.tmp"))) == 1
        print("CAPTURE staged: only temporary bytes; zero destinations", flush=True)
        return
    payload = proposal_from_disk(fixture, epoch_dir)
    row, = payload["paper_positions"]
    assert payload["paper_log"]["result"]["position"] == row
    assert list(payload["paper_seen"]) == [row["idempotency_key"]]
    assert payload["signals"] == dict(witness, paper_epoch_id=epoch_dir.name, execution_mode="PAPER",
                                      paper_executor_trade_id=row["trade_id"])
    assert payload["events"]["trade_id"] == witness["id"]
    print("CAPTURE saved: five proposals; zero destinations", flush=True)
    return payload


def proposal_from_disk(fixture, epoch_dir):
    import hashlib
    payload = json.loads((ROOT / "fixture-only.proposal").read_bytes())
    assert payload["fixture"] == "synthetic-only-v1"
    assert payload["epoch"] == epoch_dir.name and payload["source"] == fixture.COMMIT
    assert payload["cutoff"] == json.loads((epoch_dir / "manifest.json").read_bytes())["signal_candle_cutoff_ms"]
    assert payload["latch"] == hashlib.sha256(fixture.LATCH).hexdigest()
    return payload


def compare_proposals(expected, actual, conflicts):
    """Independently serialized values, including numeric types and display fields."""
    def changed(other):
        def dump(value):
            return json.dumps(value, sort_keys=True, allow_nan=False)
        return [k for k in actual if dump(other[k]) != dump(expected[k])]

    assert not changed(actual), changed(actual)
    for path, replacement in conflicts:
        altered = json.loads(json.dumps(actual, allow_nan=False))
        obj = altered
        for field in path[:-1]:
            obj = obj[field]
        assert path[-1] in obj
        obj[path[-1]] = replacement
        assert changed(altered) == [path[0]], path
    print("CAPTURE exact", len(actual), "independent projections, conflicts detected", len(conflicts), flush=True)


def compare_capture(epoch_dir, witness, proposal):
    assert scanner_evidence(epoch_dir, witness, "control") == (1, 1, 1, 1)
    actual = {
        "paper_positions": json.loads((epoch_dir / "paper_integrated_positions.json").read_bytes()),
        "paper_seen": json.loads((epoch_dir / "paper_integrated_seen.json").read_bytes()),
        "paper_log": json.loads((epoch_dir / "paper_integrated_executor_log.jsonl").read_bytes()),
    }
    redis = json.loads((ROOT / "fake-redis.json").read_bytes())
    for key in REDIS_CUTS:
        actual[key], = json.loads(redis["falcon:paper_epochs:" + epoch_dir.name + ":" + key])
    compare_proposals(proposal, actual, [
        (("signals", "volume_rel"), 0.),
        (("events", "score"), -1),
        (("events", "trade_id"), "another-display-alias"),
        (("events", "execution_decision", "sent"), 0),
        (("paper_positions", 0, "simulated_disaster_stop", "quantity"), 0.2),
        (("paper_log", "result", "position", "trade_id"), "another-trade"),
        (("paper_seen", next(iter(actual["paper_seen"])), "trade_id"), "another-trade"),
    ])


def check_prepared_proofs(fixture, controls):
    """Inspect only, before any activation. Synthetic files on fresh tmpfs."""
    from types import SimpleNamespace

    assert not list(ROOT.iterdir())
    configure_worker(fixture)
    import falcon_paper_epoch_activation as activation
    import falcon_paper_epoch_registry as registry
    import falcon_paper_epoch_staging as staging

    legacy = ROOT / registry.LEGACY_LATCH_FILENAME
    with legacy.open("xb") as f:
        f.write(fixture.LATCH)
    args = dict(data_root=ROOT, epoch_id=fixture.EPOCH, source_commit=fixture.COMMIT)
    stage = staging.prepare_falcon_paper_epoch(**args, signal_candle_cutoff_ms=1)
    assert stage["ok"] and stage["activation_performed"] is False
    directory = ROOT / registry.EPOCHS_DIRECTORY / fixture.EPOCH
    manifest = directory / registry.MANIFEST_FILENAME
    ledger = directory / registry.REGISTRY_FILENAME
    latch = directory / registry.EPOCH_STATE_FILES["reconciliation_latch"]
    stats = directory / registry.EPOCH_STATE_FILES["outcome_stats"]
    fake = SimpleNamespace(scan=lambda cursor, match, count: (0, []),
                           eval_ro=lambda script, keys: ["", -2, "", -2])

    def snapshot():
        return {p: p.read_bytes() for p in ROOT.rglob("*") if p.is_file()}

    def inspect():
        before = snapshot()
        try:
            from falcon_epoch_runtime_fixture import synthetic_reader
            with patch.object(activation, "_redis_client_from_env", return_value=synthetic_reader(fake)):
                result = activation.inspect_falcon_paper_epoch_activation(**args)
        except (activation.EpochActivationError, ValueError) as exc:
            assert str(exc).startswith("FALCON_PAPER_EPOCH_"), type(exc).__name__
            return False
        finally:
            assert snapshot() == before
        assert result["ok"] and result["registry_valid_and_empty"] and result["state_files_valid_and_empty"]
        assert result["activation_performed"] is result["writes_performed"] is False
        return True

    clean = snapshot()
    assert inspect()
    failures = []
    for label, path, field, wrong in (
        ("source", manifest, "source_commit", fixture.OTHER_COMMIT),
        ("position", ledger, "open_trades", {"previous": {"status": "OPEN"}}),
        ("pending", latch, "reconciliation_required", True),
        ("result", stats, "evaluated_trade_ids", ["previous"]),
        ("totals", stats, "global", {"trades": 1}),
    ):
        doc = json.loads(clean[path])
        if field not in doc:
            assert label == "totals"
            if controls:
                continue
        if controls:
            doc[field] = wrong
            challenge = json.dumps(doc)
        else:
            # Keep the original field last (except absent global totals).
            challenge = "{" + json.dumps(field) + ":" + json.dumps(wrong) + "," + json.dumps(doc)[1:]
        assert path.is_file() and not path.is_symlink() and path.read_bytes() == clean[path]
        path.write_bytes(challenge.encode())
        accepted = inspect()
        print("PREFLIGHT", label, "accepted", accepted, flush=True)
        if accepted:
            failures.append(label)
        path.write_bytes(clean[path])
    assert snapshot() == clean and legacy.read_bytes() == fixture.LATCH and inspect()
    assert not failures, ("non-empty or ambiguous PREPARED evidence accepted", failures)


def challenge_boot(fixture, case, epoch_dir, command, env):
    """Only after a verified empty tmpfs, preparation and exit of the preparer."""
    import tempfile

    fixture.require_disposable_mount(ROOT)
    manifest = epoch_dir / "manifest.json"
    assert manifest.is_file() and not manifest.is_symlink()
    source = manifest.read_bytes()
    with (ROOT / "original-activation.fixture").open("xb") as f:
        f.write(source)
    doc = json.loads(source)
    assert doc["source_commit"] == fixture.COMMIT and doc["status"] == "ACTIVE"
    field = '"source_commit": '
    correct = field + json.dumps(fixture.COMMIT)
    incorrect = field + json.dumps(fixture.OTHER_COMMIT)
    if case == "manifest-boot":
        incorrect += ", " + correct
    raw = json.dumps(doc)
    assert raw.count(correct) == 1
    challenged = raw.replace(correct, incorrect).encode()
    manifest.write_bytes(challenged)
    before = {p: p.read_bytes() for p in epoch_dir.rglob("*") if p.is_file()}
    assert not (ROOT / "fake-redis.json").exists()
    with tempfile.TemporaryFile() as f:
        child = subprocess.run(command, pass_fds=(f.fileno(),), timeout=75,
                               env=dict(env, CQ_SCAN_WITNESS=str(f.fileno())))
        assert manifest.read_bytes() == challenged
        assert (ROOT / "original-activation.fixture").read_bytes() == source
        assert child.returncode == 0, (case, child.returncode)
        f.seek(0)
        data = f.read()
        if data:
            assert scanner_evidence(epoch_dir, json.loads(data), case) == (1, 1, 1, 1)
            print("BOOT unsafe simulated fill with inconsistent proof", case, flush=True)
            return False
        assert not (ROOT / "fake-redis.json").exists()
        assert before == {p: p.read_bytes() for p in epoch_dir.rglob("*") if p.is_file()}
        return True


def main():
    if not __debug__ or not sys.flags.isolated or not sys.dont_write_bytecode:
        raise SystemExit("Requires python -I -B and an isolated Linux bwrap export")
    if len(sys.argv) not in (2, 3) or sys.argv[1] not in CASES:
        raise SystemExit("Specify one disposable case: " + ", ".join(CASES))
    sys.path.insert(0, str(HERE.parent))
    import run_falcon_epoch_cold_start_offline as fixture

    fixture.require_disposable_mount(ROOT)
    if sys.argv[1] in ("prepared-controls", "prepared"):
        assert len(sys.argv) == 2
        check_prepared_proofs(fixture, controls=sys.argv[1] == "prepared-controls")
        return
    capture = sys.argv[1] in CAPTURES
    result_capture = sys.argv[1] == "capture-result"
    boot = sys.argv[1] in BOOT_PROOFS
    scanner = boot or capture or result_capture or sys.argv[1].startswith("scan-")
    probe = sys.argv[1] in PROBES
    solo = scanner or probe or sys.argv[1].startswith("solo-")
    symbols = SYMBOLS[:1] if solo else SYMBOLS
    case = sys.argv[1]
    if not (boot or capture or result_capture) and (solo or case.startswith("idle-")):
        case = case.split("-", 1)[1]
    recovery = sys.argv[1] if sys.argv[1] in RECOVERY_PROOFS else None
    if case == "position-unconfirmed":
        case = "position"
    if case in ("reply-lost", "reply-mutated"):
        case = "entry"
    if case in ("receipt-unconfirmed", "first-receipt"):
        case = "receipt-only"
    if case == "redis-race" or recovery:
        case = "entry"
    phases = ["open", "recover", "replay"]
    if case in EVIDENCE_GAPS:
        phases = ["open", "recover", "observe", "settle", "replay"]
    if solo:
        phases.insert(2, "observe")
    if case == "trail-data":
        phases[1:1] = ["untrusted", "advance", "recheck", "rollover"]
    if case == "trailing" or case in TRAIL_CUTS:
        phases.insert(1, "advance")
    if case == "quotes":
        phases.insert(1, "gap")
    if case == "ordering":
        phases[1:1] = ["mark", "rewind"]
    if sys.argv[1].startswith("idle-"):
        phases.insert(1, "idle")
    if case in (*CLOSE_CUTS, "lifecycle", *JSONL_CUTS, "split-staged", "split-saved", "split-over", *WITNESS):
        phases.insert(1, "interrupt")
    if probe:
        phases = ["open", "interrupt", "probe"]
    if case in ("opening-proof", "opening-http"):
        phases = ["open", "probe"]
    if case in ("manifest-controls", "manifest"):
        phases = ["probe"]
    if boot or case == "normal-race":
        phases = ["open"]
    if case in CONFIRMATION_RACES:
        phases = ["open", "recover", "replay"] if case in CONFIRMATION_CRASHES else ["open", "replay"]
    if capture:
        phases = ["capture", "open"]
    if result_capture:
        phases = ["open", "capture", "recover", "replay"]
    if len(sys.argv) == 3:
        assert sys.argv[2] in phases
        if (capture or result_capture) and sys.argv[2] != "capture":
            sys.addaudithook(forbid_proposal_read)
        if result_capture and sys.argv[2] in ("open", "replay"):
            case = "control"
        if worker(fixture, sys.argv[2], case, symbols, scanner=scanner) is False:
            raise SystemExit(INCOMPLETE)
        return
    assert not list(ROOT.iterdir())
    shared = ROOT / "trade_registry.json"
    original = fixture.synthetic_registry()
    with shared.open("xb") as f:
        f.write(original)
    env = {k: os.environ[k] for k in ("PATH", "LANG", "OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS") if k in os.environ}
    py = [sys.executable, "-I", "-B"]
    subprocess.run([*py, str(fixture.HERE), "prepare", str(ROOT)], check=True, timeout=75,
                   env=dict(env, CQ_OFFLINE_RESTART_ROOT=str(ROOT), CQ_OFFLINE_RUNTIME="--mounted"))
    epoch_dir = ROOT / "paper_epochs" / fixture.EPOCH
    idle_complete = True
    incomplete = []
    baseline = None
    queued = []
    witness = None
    for phase in phases:
        interrupted = phase in ("capture", "interrupt") or (phase == "open" and case in ENTRY_CUTS + REDIS_CUTS)
        interrupted = interrupted or (case in (*CONFIRMATION_CRASHES, "receipt-only") and phase == "open")
        interrupted = interrupted or (phase == "advance" and case in TRAIL_CUTS)
        interrupted = interrupted or (phase == "recover" and recovery == "scan-redis-crash")
        command = [*py, str(HERE), sys.argv[1], phase]
        if boot:
            blocked = challenge_boot(fixture, case, epoch_dir, command, env)
            assert shared.read_bytes() == original
            assert (ROOT / "falcon_paper_persistence_reconciliation.json").read_bytes() == fixture.LATCH
            assert blocked, "inconsistent activation evidence reached simulated fill"
            return
        if (scanner and phase == "open") or (capture and phase == "capture"):
            import tempfile
            with tempfile.TemporaryFile() as f:
                child = subprocess.run(command, pass_fds=(f.fileno(),), timeout=75,
                                       env=dict(env, CQ_SCAN_WITNESS=str(f.fileno())))
                assert child.returncode == (INTERRUPTED if interrupted else 0), (case, phase, child.returncode)
                f.seek(0)
                witness = json.load(f)
        else:
            child = subprocess.run(command, env=env, timeout=75)
        if case in ("manifest-controls", "manifest"):
            assert child.returncode in (0, INCOMPLETE)
        elif phase in ("recover", "observe", "replay") and child.returncode == INCOMPLETE:
            incomplete.append(phase)
        else:
            assert child.returncode == (INTERRUPTED if interrupted else 0), (case, phase, child.returncode)
        assert shared.read_bytes() == original
        assert (ROOT / "falcon_paper_persistence_reconciliation.json").read_bytes() == fixture.LATCH
        if case == "receipt-only":
            assert child.returncode == (INTERRUPTED if phase == "open" else 0)
            snapshot = {f.name: f.read_bytes() for f in epoch_dir.iterdir() if f.is_file()}
            if sys.argv[1] == "first-receipt":
                assert json.loads(snapshot["paper_integrated_positions.json"]) == []
                assert json.loads(snapshot["paper_integrated_seen.json"]) == {}
                assert not snapshot["paper_integrated_executor_log.jsonl"]
                assert not snapshot["paper_lifecycle_log.jsonl"] and not snapshot["outcome_evaluator_log.jsonl"]
                redis = ROOT / "fake-redis.json"
                snapshot["redis"] = redis.read_bytes() if redis.exists() else None
                if phase == "open":
                    baseline = snapshot
                assert snapshot == baseline
                if phase == "replay":
                    return
                continue
            snapshot["redis"] = (ROOT / "fake-redis.json").read_bytes()
            if phase == "open":
                row, = json.loads(snapshot["paper_integrated_positions.json"])
                assert row["status"] == "OPEN" and row["symbol"] == symbols[0]
                assert set(json.loads(snapshot["paper_integrated_seen.json"])) == {row["idempotency_key"]}
                entry, = snapshot["paper_integrated_executor_log.jsonl"].splitlines()
                assert json.loads(entry)["result"]["position"] == row
                pending = json.loads(snapshot["paper_opening_receipt.json"])
                assert pending["status"] == "PENDING" and pending["trade_id"] != row["trade_id"]
                for stream in REDIS_CUTS:
                    item, = json.loads(json.loads(snapshot["redis"])["falcon:paper_epochs:" + fixture.EPOCH + ":" + stream])
                    assert item["paper_executor_trade_id"] == row["trade_id"]
            elif phase == "recover":
                changes = {k for k in snapshot.keys() | baseline.keys() if snapshot.get(k) != baseline.get(k)}
                assert changes == {"paper_integrated_positions.json", "paper_lifecycle_log.jsonl"}, changes
                transition, = snapshot["paper_lifecycle_log.jsonl"].splitlines()
                assert json.loads(transition)["trade_id"] == row["trade_id"]
            else:
                assert snapshot == baseline
                return
            baseline = snapshot
            continue
        if case in EVIDENCE_GAPS:
            assert child.returncode == 0
            evidence_path = epoch_dir / EVIDENCE_GAPS[case]
            if phase == "open":
                # Fault injection in the disposable lab, never an application repair.
                intact = evidence_path.read_bytes()
                first, last = json.loads((epoch_dir / "paper_integrated_positions.json").read_bytes())
                if case == "receipt-gap":
                    import hashlib

                    def encode_body(obj):
                        return json.dumps(obj, ensure_ascii=False, sort_keys=True, allow_nan=False,
                                          separators=(",", ":")).encode("utf-8")

                    body = json.loads(intact)
                    digest = body.pop("sha256")
                    assert digest == hashlib.sha256(encode_body(body)).hexdigest()
                    assert body["marker"]["symbol"] == last["symbol"]
                    body["marker"]["symbol"] = "OFFLINE-MISMATCH"
                    damaged = encode_body(dict(body, sha256=hashlib.sha256(encode_body(body)).hexdigest()))
                elif case == "marker-gap":
                    markers = json.loads(intact)
                    assert set(markers) == {first["idempotency_key"], last["idempotency_key"]}
                    damaged = json.dumps({last["idempotency_key"]: markers[last["idempotency_key"]]}).encode()
                else:
                    head, tail = intact.splitlines(keepends=True)
                    entry = json.loads(head)
                    assert entry["result"]["position"] == first and first["outcome_evaluated"] is False
                    entry["result"]["position"]["outcome_evaluated"] = True
                    damaged = json.dumps(entry).encode() + b"\n" + tail
                evidence_path.write_bytes(damaged)
            elif phase in ("recover", "observe"):
                assert evidence_path.read_bytes() == damaged
                if phase == "observe":
                    evidence_path.write_bytes(intact)
            else:
                assert evidence_path.read_bytes() == intact
                verify(epoch_dir, opened, trailing=False)
        if case in CONFIRMATION_RACES:
            if case in CONFIRMATION_CRASHES and phase == "open":
                assert child.returncode == INTERRUPTED
                row, = json.loads((epoch_dir / "paper_integrated_positions.json").read_bytes())
                assert row["status"] == "OPEN"
                assert json.loads((epoch_dir / "paper_opening_receipt.json").read_bytes())["status"] == "VERIFIED"
                continue
            assert child.returncode == 0
            if phase != "replay":
                baseline = {p: p.read_bytes() for p in epoch_dir.iterdir()}
                continue
            assert baseline == {p: p.read_bytes() for p in epoch_dir.iterdir()}
            return
        if case == "normal-race":
            return
        if case in ("manifest-controls", "manifest"):
            assert child.returncode == 0, "inconsistent activation evidence accepted"
            return
        if result_capture and phase == "capture":
            result_before = (ROOT / "fixture-only.proposal").read_bytes()
            expected = proposal_from_disk(fixture, epoch_dir)
            position, = json.loads((epoch_dir / "paper_integrated_positions.json").read_bytes())
            assert position["status"] == "CLOSED" and not position["outcome_evaluated"]
            assert not (epoch_dir / "outcome_evaluator_log.jsonl").read_bytes()
            continue
        if result_capture and phase in ("recover", "replay"):
            assert (ROOT / "fixture-only.proposal").read_bytes() == result_before
            actual = {}
            for stream, filename in (("paper_positions", "paper_integrated_positions.json"),
                                     ("outcome_log", "outcome_evaluator_log.jsonl"),
                                     ("outcome_stats", "outcome_stats.json")):
                actual[stream] = json.loads((epoch_dir / filename).read_bytes())
            compare_proposals(expected, actual, [
                (("outcome_stats", "global", "trades"), True),
                (("outcome_stats", "evaluated_closed_executions", 0, "canonical_key"), "other"),
                (("outcome_log", "outcome", "exit_price"), 93.),
                (("paper_positions", 0, "outcome_execution_key"), "other"),
            ])
            print("CAPTURE exact 3 evaluator streams", phase, flush=True)
        if phase == "capture":
            captured = verify_capture(fixture, epoch_dir, witness, case)
            captured_signal = witness
            continue
        if capture:
            assert captured_signal == witness
            if case == "capture-staged":
                assert not (ROOT / "fixture-only.proposal").exists()
                assert scanner_evidence(epoch_dir, witness, "control") == (1, 1, 1, 1)
                print("CAPTURE temporary not promoted; clean independent entry", flush=True)
                return
            assert captured == proposal_from_disk(fixture, epoch_dir)
            compare_capture(epoch_dir, witness, captured)
            return
        if scanner:
            counts = scanner_evidence(epoch_dir, witness, phase)
            if phase == "open":
                persisted = 4 if case in ("control", "integrity", "capture-result") else SCAN_CUTS.index(case) - 1
                assert counts == (1,) * persisted + (0,) * (4 - persisted)
            elif recovery:
                retained = recovery in ("scan-redis-timeout", "scan-redis-save-failed")
                assert counts == (1, 1, int(retained), int(retained))
            elif counts != (1, 1, 1, 1) and phase not in incomplete:
                incomplete.append(phase)
        if solo and phase in ("recover", "observe", "replay"):
            redis = ROOT / "fake-redis.json"
            projections = json.loads(redis.read_bytes()) if redis.exists() else {}
            snapshot = {f.name: f.read_bytes() for f in epoch_dir.iterdir() if f.is_file()}
            # A refusal can change only audit diagnostics, never settled data.
            snapshot["projections"] = {k: v for k, v in projections.items() if not k.endswith(":funnel")
                                       and not (scanner and k.endswith(":last_scanned_candles_by_symbol"))}
            if baseline is not None:
                changes = sorted(k for k in snapshot.keys() | baseline.keys() if snapshot.get(k) != baseline.get(k))
                print("SOLO_CHANGES", phase, changes, flush=True)
                if recovery and phase == "observe":
                    expected = ["paper_opening_receipt.json"] if recovery in (
                        "scan-redis-late-loss", "scan-redis-timeout", "scan-redis-save-failed") else []
                    assert changes == expected, changes
                elif changes:
                    name = "paper_integrated_executor_log.jsonl"
                    assert phase == "replay" and changes == [name], changes
                    assert snapshot[name].startswith(baseline[name])
                    assert all(json.loads(r).get("event") != "PAPER_TRADE_OPENED"
                               for r in snapshot[name][len(baseline[name]):].splitlines())
            baseline = snapshot
        if phase == "open":
            positions = json.loads((epoch_dir / "paper_integrated_positions.json").read_bytes())
            opened = {p["trade_id"]: p["symbol"] for p in positions}
            assert len(opened) == len(positions) == len(symbols) and set(opened.values()) == set(symbols)
            assert all(p["status"] == "OPEN" for p in positions)
        if phase == "advance" and case in TRAIL_CUTS:
            positions = json.loads((epoch_dir / "paper_integrated_positions.json").read_bytes())
            queued = [e for p in positions for e in p.get("_lifecycle_pending_events", [])]
            assert len(queued) == 3
        if queued and phase in ("recover", "replay"):
            positions = json.loads((epoch_dir / "paper_integrated_positions.json").read_bytes())
            logged = [json.loads(e) for e in (epoch_dir / "paper_lifecycle_log.jsonl").read_bytes().splitlines()]
            assert all(not r.get("_lifecycle_pending_events") for r in positions)
            assert len({e["event_id"] for e in logged}) == len(logged) == 8
            assert all(logged.count(e) == 1 for e in queued)
        if phase == "idle":
            # A later close must not conceal failure to settle the first one.
            positions = json.loads((epoch_dir / "paper_integrated_positions.json").read_bytes())
            closed, = [p for p in positions if p["status"] == "CLOSED"]
            stats = json.loads((epoch_dir / "outcome_stats.json").read_bytes())
            markers = stats.get("evaluated_trade_ids", [])
            events = (epoch_dir / "outcome_evaluator_log.jsonl").read_bytes().splitlines()
            print("IDLE evaluated", closed.get("outcome_evaluated"), "events", len(events),
                  "stats", len(markers), flush=True)
            idle_complete = (closed.get("outcome_evaluated") is True and markers == [closed["trade_id"]]
                             and len(events) == 1 and json.loads(events[0])["outcome"]["trade_id"] == closed["trade_id"])
    if probe or case in ("opening-proof", "opening-http"):
        return
    if case in JSONL_CUTS or case in OVERLAP:
        assert not incomplete, ("append recovery incomplete", case, incomplete)
    verify(epoch_dir, opened, trailing=case in ("trailing", "trail-data") or case in TRAIL_CUTS,
           scanner_stop=witness["stop"] if scanner else None)
    if case in SPLIT:
        assert not incomplete, ("denial audit incomplete", case, incomplete)
    assert not incomplete, ("recovery incomplete", incomplete)
    assert idle_complete, "first outcome incomplete until another close"


if __name__ == "__main__":
    main()
