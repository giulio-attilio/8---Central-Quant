"""Independent offline audit of an empty Falcon PAPER epoch at activation.

Pass two complete epoch directory snapshots (names -> original bytes), the
expected release and the independently recorded hash of the legacy latch.
No filesystem, broker, environment or network access; no admission decision.
This checks internal consistency, not authenticity, freshness or writer exclusion.
A caller must separately exclude other epochs/guards and verify the real Redis scan.
"""
from datetime import datetime, timezone
from hashlib import sha256
import json
import re


MANIFEST = "manifest.json"
ATTEMPT = "activation_attempt.json"
RECEIPT = "activation_receipt.json"
AUTHORITY = (MANIFEST, ATTEMPT, RECEIPT)
LOGS = ("paper_integrated_executor_log.jsonl", "paper_lifecycle_log.jsonl",
        "outcome_evaluator_log.jsonl")
STATES = ("paper_integrated_positions.json", "paper_integrated_seen.json",
          "outcome_stats.json", "falcon_paper_epoch_reconciliation.json",
          "trade_registry.json")
PREPARED = {MANIFEST, *LOGS, *STATES}
QUARANTINE = "QUARANTINED_UNRECONCILED"
ACTIVATION = "FALCON_PAPER_EPOCH_ACTIVATION_V2"
FORMAT = "FALCON_PAPER_ACTIVATION_EVIDENCE_V1"


class EvidenceError(ValueError):
    """Fixed error codes only. Do not echo source material."""


def _require(condition, code):
    if not condition:
        raise EvidenceError(code)


def _unique(pairs):
    result = {}
    for key, value in pairs:
        _require(key not in result, "DUPLICATE_FIELD")
        result[key] = value
    return result


def _not_integer(_):
    raise EvidenceError("INVALID_NUMBER")


def _document(data):
    _require(type(data) is bytes and 0 < len(data) <= 16384, "INVALID_SIZE")
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=_unique,
                          parse_constant=_not_integer, parse_float=_not_integer)
    except EvidenceError:
        raise
    except (ValueError, RecursionError):
        raise EvidenceError("INVALID_JSON") from None


def _utc(value):
    _require(type(value) is str, "INVALID_CLOCK")
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        raise EvidenceError("INVALID_CLOCK") from None
    _require(moment.tzinfo == timezone.utc and moment.isoformat() == value, "INVALID_CLOCK")
    return moment


def _exact(actual, expected, code):
    # Python's dict equality equates false with 0 and true with 1.
    _require(json.dumps(actual, sort_keys=True) == json.dumps(expected, sort_keys=True), code)


def _mapping(raw):
    doc = _document(raw)
    _require(type(doc) is dict, "EXPECTED_OBJECT")
    return doc


def _digest(raw):
    return sha256(raw).hexdigest()


def _proof_id(snapshot):
    return _digest(json.dumps({name: _digest(data) for name, data in snapshot.items()},
                              sort_keys=True, separators=(",", ":")).encode("ascii"))


def authority_digest(records):
    """Fingerprint only immutable documents, not positions or mutable stats."""
    _require(type(records) is dict and set(records) == set(AUTHORITY)
             and all(type(v) is bytes and 0 < len(v) <= 16384 for v in records.values()),
             "INVALID_AUTHORITY_SET")
    return _proof_id(records)


def audit_activation(before, after, *, epoch_id, source_commit, legacy_latch_sha256):
    """Validate the writer's exact initial schemas, before any PAPER entry."""
    for value, pattern in ((epoch_id, r"[a-z0-9][a-z0-9_-]{2,63}"),
                           (source_commit, r"[0-9a-f]{40}"), (legacy_latch_sha256, r"[0-9a-f]{64}")):
        _require(type(value) is str and re.fullmatch(pattern, value), "INVALID_BINDING")
    _require(type(before) is type(after) is dict and set(before) == PREPARED
             and set(after) == PREPARED.union(AUTHORITY), "UNEXPECTED_INVENTORY")
    _require(all(type(v) is bytes for snapshot in (before, after) for v in snapshot.values()),
             "EXPECTED_BYTES")
    _require(all(before[k] == after[k] for k in LOGS + STATES), "LEDGER_CHANGED")
    _require(all(not before[k] for k in LOGS), "LOG_NOT_EMPTY")
    identity = dict(epoch_id=epoch_id, source_commit=source_commit)
    legacy = dict(legacy_history_status=QUARANTINE, legacy_latch_sha256=legacy_latch_sha256)
    prepared = _mapping(before[MANIFEST])
    initial = prepared.get("signal_candle_cutoff_ms")
    _require(type(initial) is int and initial > 0, "INVALID_INITIAL_CUTOFF")
    prepared_at = prepared.get("prepared_at_utc")
    start = _utc(prepared_at)
    _exact(prepared, dict(**identity, **legacy, version="FALCON_PAPER_EPOCH_AUTHORITY_V2",
                          status="PREPARED", prepared_at_utc=prepared_at,
                          signal_candle_cutoff_ms=initial), "INVALID_PREPARED")
    positions, seen, stats, latch, ledger = (_document(before[k]) for k in STATES)
    _exact(positions, [], "POSITIONS_NOT_EMPTY")
    _exact(seen, {}, "SEEN_NOT_EMPTY")
    _exact(stats, dict(falcon_paper_epoch_id=epoch_id, by_bot={}, evaluated_trade_ids=[],
                       evaluated_closed_execution_keys=[], evaluated_closed_executions=[]),
           "STATS_NOT_EMPTY")
    _exact(latch, dict(**legacy, version="FALCON_PAPER_EPOCH_PERSISTENCE_LATCH_V1",
                       paper_epoch_id=epoch_id, source_commit=source_commit,
                       reconciliation_required=False), "INVALID_NEW_LATCH")
    _require(type(ledger) is dict and _utc(ledger.get("updated_at")) <= start, "INVALID_REGISTRY")
    _exact(ledger, dict(ok=True, version="2026-07-11-TRADE-REGISTRY-V1.2-CLOSED-TRADE-RECONCILIATION",
                        updated_at=ledger["updated_at"], open_trades={}, closed_trades=[]),
           "INVALID_REGISTRY")

    receipt = _mapping(after[RECEIPT])
    activated_at = receipt.get("activated_at_utc")
    end = _utc(activated_at)
    audit = receipt.get("redis_namespace_audit")
    _require(type(audit) is dict, "INVALID_REDIS_AUDIT")
    scans = audit.get("scan_calls")
    completed = audit.get("completed_at_utc")
    _require(type(scans) is int and 1 <= scans <= 64 and start <= _utc(completed) <= end,
             "INVALID_REDIS_AUDIT")
    _exact(audit, dict(version="FALCON_PAPER_EPOCH_REDIS_NAMESPACE_AUDIT_V2", epoch_id=epoch_id,
                       projection_read="SIGNALS_EVENTS_EVAL_RO_ABSENT_V1",
                       key_prefix=f"falcon:paper_epochs:{epoch_id}:", status="EMPTY", key_count=0,
                       scan_calls=scans, completed_at_utc=completed), "INVALID_REDIS_AUDIT")
    since = end - datetime(1970, 1, 1, tzinfo=timezone.utc)
    cutoff = (since.days * 86400 + since.seconds) * 1000 + since.microseconds // 1000
    _require(cutoff > 0, "INVALID_CUTOFF")
    pre_hash = _digest(before[MANIFEST])
    binding = dict(version=ACTIVATION, pre_activation_manifest_sha256=pre_hash)
    proof = dict(**binding, epoch_id_confirmation=epoch_id, source_commit_confirmation=source_commit,
                 redis_namespace_audit=audit, activated_at_utc=activated_at, signal_candle_cutoff_ms=cutoff)
    _exact(receipt, dict(**identity, **proof, legacy_latch_sha256=legacy_latch_sha256), "INVALID_RECEIPT")
    _exact(_mapping(after[ATTEMPT]), dict(**identity, **binding, status="ACTIVE"), "INVALID_ATTEMPT")
    _exact(_mapping(after[MANIFEST]), dict(prepared, status="ACTIVE", activation=proof,
                                         signal_candle_cutoff_ms=cutoff), "INVALID_ACTIVE")
    return dict(version=FORMAT, **identity, **legacy, signal_candle_cutoff_ms=cutoff,
                pre_activation_manifest_sha256=pre_hash, prepared_sha256=_proof_id(before),
                activated_sha256=_proof_id(after),
                authority_sha256=authority_digest({k: after[k] for k in AUTHORITY}))
