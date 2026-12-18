"""Offline-only contract tests for Falcon PAPER epoch sizing."""

import hashlib
import json
import socket

import pytest

import falcon_paper_epoch_sizing as sizing
from falcon_signal_identity import attach_falcon_signal_identity


def _deny_network(*_args, **_kwargs):
    raise AssertionError("network access is forbidden in this test")


socket.socket.connect = _deny_network
socket.socket.connect_ex = _deny_network
socket.create_connection = _deny_network


def _signal(**updates):
    signal = {
        "id": "SIG-EXAMPLE-1",
        "bot": "FALCON",
        "symbol": "BTCUSDT",
        "side": "LONG",
        "setup": "FALCON15",
        "entry": 50000.0,
        "stop": 49000.0,
        "tp50": 51000.0,
        "risk_pct": 2.0,
        "ny_date": "2026-12-08",
        "signal_ts": 2,
        "timeframe": "15m",
    }
    signal.update(updates)
    return attach_falcon_signal_identity(
        signal,
        birth_facts={
            "closed_candle_ts": signal.get("signal_ts", 2),
            "closed_candle_high": signal["entry"] + 10,
            "closed_candle_low": signal["entry"] - 10,
            "closed_candle_close": signal["entry"],
            "orb_range_high": signal["entry"] + 5,
            "orb_range_low": signal["entry"] - 5,
            "orb_range_minutes": 15,
            "orb_range_start_ny": "2026-12-08 09:30",
            "orb_range_end_ny": "2026-12-08 09:45",
        },
    )


def test_paper_plan_uses_approved_default_and_does_not_read_live_notional(
    monkeypatch,
):
    monkeypatch.delenv(sizing.PAPER_NOTIONAL_ENV, raising=False)
    monkeypatch.setenv("FALCON_REAL_NOTIONAL_USDT", "999999")

    plan = sizing.build_falcon_paper_epoch_plan(
        _signal(), paper_epoch_id="epoch-test", signal_candle_cutoff_ms=1
    )

    assert plan["capital_allocated"] == 10.0
    assert plan["requested_qty"] == pytest.approx(0.0002)
    assert plan["idempotency_key"].startswith(
        "FALCON-PAPER-EPOCH:epoch-test:FALCON-SIGNAL-V2_7A_1:"
    )
    assert plan["payload"]["paper_notional_usdt"] == 10.0
    assert plan["payload"]["execution_mode"] == "PAPER"
    assert plan["payload"]["paper_epoch_id"] == "epoch-test"
    assert plan["payload"]["signal_identity_receipt"]["version"]
    assert "real_notional_usdt" not in plan["payload"]


def test_paper_notional_can_be_lowered_only_by_dedicated_paper_setting(
    monkeypatch,
):
    monkeypatch.setenv(sizing.PAPER_NOTIONAL_ENV, "5.5")
    monkeypatch.setenv("FALCON_REAL_NOTIONAL_USDT", "1")

    plan = sizing.build_falcon_paper_epoch_plan(
        _signal(side="SHORT", stop=51000.0, tp50=49000.0),
        paper_epoch_id="epoch-test",
        signal_candle_cutoff_ms=1,
    )

    assert plan["capital_allocated"] == 5.5
    assert plan["requested_qty"] == pytest.approx(5.5 / 50000.0)
    assert plan["payload"]["side"] == "SHORT"


def test_paper_notional_environment_cannot_exceed_approved_cap(monkeypatch):
    monkeypatch.setenv(sizing.PAPER_NOTIONAL_ENV, "10.01")
    with pytest.raises(ValueError, match="FALCON_PAPER_NOTIONAL_EXCEEDS_LIMIT"):
        sizing.build_falcon_paper_epoch_plan(
            _signal(), paper_epoch_id="epoch-test", signal_candle_cutoff_ms=1
        )


def test_explicit_paper_notional_cannot_exceed_approved_cap(monkeypatch):
    monkeypatch.delenv(sizing.PAPER_NOTIONAL_ENV, raising=False)
    with pytest.raises(ValueError, match="FALCON_PAPER_NOTIONAL_EXCEEDS_LIMIT"):
        sizing.build_falcon_paper_epoch_plan(
            _signal(),
            paper_epoch_id="epoch-test",
            signal_candle_cutoff_ms=1,
            notional_usdt=10.01,
        )


@pytest.mark.parametrize("raw", ["", "0", "-1", "nan", "inf", "abc"])
def test_invalid_paper_notional_fails_closed(monkeypatch, raw):
    monkeypatch.setenv(sizing.PAPER_NOTIONAL_ENV, raw)
    with pytest.raises(ValueError, match="FALCON_PAPER_NOTIONAL_INVALID"):
        sizing.build_falcon_paper_epoch_plan(
            _signal(), paper_epoch_id="epoch-test", signal_candle_cutoff_ms=1
        )


@pytest.mark.parametrize(
    ("updates", "error"),
    [
        ({"bot": "DONKEY"}, "FALCON_PAPER_SIGNAL_OWNER_INVALID"),
        ({"signal_id": ""}, "FALCON_PAPER_SIGNAL_ID_INVALID"),
        ({"entry": 0}, "FALCON_PAPER_ENTRY_INVALID"),
        ({"side": "LONG", "stop": 50000}, "FALCON_PAPER_STOP_GEOMETRY_INVALID"),
        ({"side": "SHORT", "stop": 49000}, "FALCON_PAPER_STOP_GEOMETRY_INVALID"),
        ({"side": "LONG", "tp50": 50000}, "FALCON_PAPER_TP50_GEOMETRY_INVALID"),
        (
            {"side": "SHORT", "stop": 51000, "tp50": 50000},
            "FALCON_PAPER_TP50_GEOMETRY_INVALID",
        ),
        ({"tp50": float("nan")}, "FALCON_PAPER_TP50_INVALID"),
    ],
)
def test_malformed_signal_fails_closed_without_plan_writes(updates, error):
    signal = _signal(**updates)
    if "signal_id" in updates:
        signal["signal_id"] = updates["signal_id"]
    with pytest.raises(ValueError, match=error):
        sizing.build_falcon_paper_epoch_plan(
            signal, paper_epoch_id="epoch-test", signal_candle_cutoff_ms=1
        )


def test_epoch_plan_rejects_stale_signal_and_invalid_identity():
    with pytest.raises(ValueError, match="FALCON_SIGNAL_CANDLE_PRECEDES_EPOCH_CUTOFF"):
        sizing.build_falcon_paper_epoch_plan(
            _signal(signal_ts=2), paper_epoch_id="epoch-test", signal_candle_cutoff_ms=3
        )

    malformed = _signal()
    malformed["signal_identity_provenance"] = {}
    with pytest.raises(ValueError, match="FALCON_SIGNAL_IDENTITY_INVALID"):
        sizing.build_falcon_paper_epoch_plan(
            malformed, paper_epoch_id="epoch-test", signal_candle_cutoff_ms=1
        )


@pytest.mark.parametrize("key,value", [
    ("signal_ts", 4), ("ny_date", "2026-12-09"), ("timeframe", "1h"),
    ("symbol", "ETHUSDT"), ("entry", 50010.0), ("side", "SHORT"),
    ("setup", "FALCON30"), ("range_high", 50010.0), ("range_minutes", 30),
])
def test_signal_birth_cannot_be_reused_with_altered_fields(key, value):
    signal = _signal()
    signal[key] = value
    with pytest.raises(ValueError, match="FALCON_SIGNAL_BIRTH_MISMATCH"):
        sizing.build_falcon_paper_epoch_plan(
            signal, paper_epoch_id="epoch-test", signal_candle_cutoff_ms=3 if key == "signal_ts" else 1
        )


def test_epoch_requires_unmodified_facts_and_does_not_expand_minimal_receipt():
    signal = _signal(symbol="BTC/USDT:USDT", side="BUY")
    kwargs = dict(paper_epoch_id="epoch-test", signal_candle_cutoff_ms=1)
    plan = sizing.build_falcon_paper_epoch_plan(signal, **kwargs)
    assert set(plan["payload"]["signal_identity_receipt"]) == {"version", "sha256"}
    assert sizing.epoch_plan_error(plan, cutoff_ms=1) is None
    original = signal["signal_identity_provenance"].pop("canonical_material_json")
    for value in (None, original + " ", "{}", 10):
        signal["signal_identity_provenance"]["canonical_material_json"] = value
        with pytest.raises(ValueError, match="FALCON_SIGNAL_BIRTH_MISMATCH"):
            sizing.build_falcon_paper_epoch_plan(signal, **kwargs)
        plan["payload"]["signal_birth_json"] = value
        assert sizing.epoch_plan_error(plan, cutoff_ms=1) == "FALCON_PAPER_EPOCH_PLAN_BIRTH_MISMATCH"


@pytest.mark.parametrize("case", ["missing-high", "empty-orb", "extra-field", "wrong-version", "duplicate"])
def test_digest_over_incomplete_or_ambiguous_birth_material_is_not_authority(case):
    signal = _signal()
    origin = signal["signal_identity_provenance"]
    material = json.loads(origin["canonical_material_json"])
    if case == "missing-high":
        del material["closed_candle"]["high"]
    elif case == "empty-orb":
        material["orb_range"] = {}
    elif case == "extra-field":
        material["unknown"] = True
    elif case == "wrong-version":
        material["version"] = "invalid"
    text = json.dumps(material, sort_keys=True, separators=(",", ":"))
    if case == "duplicate":
        text = '{"version":"invalid",' + text[1:]
    digest = hashlib.sha256(text.encode()).hexdigest().upper()
    origin.update(canonical_material_json=text, canonical_material_sha256=digest)
    signal["signal_id"] = sizing.FALCON_SIGNAL_ID_PREFIX + digest
    with pytest.raises(ValueError, match="FALCON_SIGNAL_BIRTH_MISMATCH"):
        sizing.build_falcon_paper_epoch_plan(
            signal, paper_epoch_id="epoch-test", signal_candle_cutoff_ms=1
        )


@pytest.mark.parametrize("conflict", [
    {"execution_mode": "LIVE"}, {"mode": "REAL"}, {"registry_mode": ""},
    {"paper_epoch_id": "epoch-two"}, {"epoch_id": None}, {"falcon_paper_epoch_id": False},
    {"metadata": {"paper_epoch_id": "epoch-two"}}, {"context": {"execution_mode": "LIVE"}},
    {"execution_decision": {"exchange_executor_called": True}}, {"metadata": []},
    {"real_exchange_order_id": "order"}, {"epoch": "epoch-two"},
    {"direction": "SELL"}, {"initial_stop": 48000.0}, {"status": "CLOSED"},
    {"risk_pct": True}, {"risk_pct": "1"}, {"risk_pct": float("inf")}, {"risk_pct": 0},
    {"context": {"bot": "OTHER"}}, {"metadata": {"real_execution_enabled": True}},
    {"exchange_order_id": "order"}, {"execution_decision": {"allowed": False}},
    {"position_persisted": False}, {"context": {"reconciliation_required": True}},
])
def test_plan_rejects_conflicting_observation_without_rebinding(conflict):
    signal = dict(_signal(), **conflict)
    with pytest.raises(ValueError, match="^FALCON_PAPER_EPOCH_SIGNAL_SCOPE_INVALID$"):
        sizing.build_falcon_paper_epoch_plan(
            signal, paper_epoch_id="epoch-one", signal_candle_cutoff_ms=1
        )
    assert conflict.items() <= signal.items()


@pytest.mark.parametrize("field, value", [
    ("owner_type", "MANUAL_EXTERNAL"), ("positionSide", "SHORT"), ("position_side", "SHORT"),
])
def test_conflicting_plan_provenance_is_not_erased_by_dropping_alias(field, value):
    signal = _signal(**{field: value})
    for original in (True, False):
        if not original:
            del signal[field]
        with pytest.raises(ValueError, match="^FALCON_PAPER_EPOCH_SIGNAL_SCOPE_INVALID$"):
            sizing.build_falcon_paper_epoch_plan(
                signal, paper_epoch_id="epoch-one", signal_candle_cutoff_ms=1
            )


def test_same_signal_has_distinct_idempotency_identity_per_epoch():
    signal = _signal()
    first = sizing.build_falcon_paper_epoch_plan(
        signal, paper_epoch_id="epoch-one", signal_candle_cutoff_ms=1
    )
    second = sizing.build_falcon_paper_epoch_plan(
        signal, paper_epoch_id="epoch-two", signal_candle_cutoff_ms=1
    )

    assert first["payload"]["signal_id"] == second["payload"]["signal_id"]
    assert first["idempotency_key"] != second["idempotency_key"]
    assert first["payload"]["paper_epoch_id"] != second["payload"]["paper_epoch_id"]


@pytest.mark.parametrize("epoch_id", ["", "ab", "Uppercase", "bad/epoch", "x" * 65])
def test_invalid_epoch_id_fails_closed(epoch_id):
    with pytest.raises(ValueError, match="FALCON_PAPER_EPOCH_ID_INVALID"):
        sizing.build_falcon_paper_epoch_plan(
            _signal(), paper_epoch_id=epoch_id, signal_candle_cutoff_ms=1
        )
