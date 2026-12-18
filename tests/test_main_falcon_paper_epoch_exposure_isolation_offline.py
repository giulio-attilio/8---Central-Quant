"""Offline contracts for composing isolated Falcon epoch positions in risk views."""

import ast
import copy
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from flask import Flask, request


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "main.py"
TREE = ast.parse(SOURCE.read_text(encoding="utf-8"))
FALCON_SOURCE = ROOT / "bots" / "falcon.py"
EVIDENCE = next(
    node for node in ast.parse(FALCON_SOURCE.read_text(encoding="utf-8")).body
    if isinstance(node, ast.FunctionDef)
    and node.name == "falcon_position_has_live_order_evidence"
)


class _Registry:
    def __init__(self, rows=None, error=None, read_only_error=None):
        self.rows = rows or []
        self.error = error
        self.read_only_error = read_only_error
        self.load_calls = 0
        self.read_only_calls = 0

    def load_registry(self):
        self.load_calls += 1
        if self.error:
            raise self.error
        return {"open_trades": copy.deepcopy(self.rows)}

    def load_registry_raw_read_only(self):
        self.read_only_calls += 1
        if self.read_only_error:
            raise self.read_only_error
        return {
            "ok": True,
            "version": "fixture",
            "updated_at": "fixture",
            "open_trades": copy.deepcopy(self.rows),
            "closed_trades": [],
        }


def _position(*, bot, trade_id, epoch_id=None, mode=None):
    row = {
        "bot": bot,
        "trade_id": trade_id,
        "symbol": "BTCUSDT",
        "side": "LONG",
        "status": "OPEN",
    }
    if epoch_id is not None:
        row.update({"mode": "PAPER", "paper_epoch_id": epoch_id})
    elif mode is not None:
        row["mode"] = mode
    return row


def _namespace(*, epoch=False, registry=None, snapshot=None, state=None):
    evidence = {}
    exec(compile(ast.Module(body=[EVIDENCE], type_ignores=[]), str(FALCON_SOURCE), "exec"), evidence)
    environ = {}
    if epoch:
        environ.update({
            "CENTRAL_FALCON_PAPER_EPOCH_ID": "paper-20261210-a",
            "CENTRAL_FALCON_PAPER_EPOCH_SOURCE_COMMIT": "a" * 40,
        })
    namespace = {
        "os": type("_OS", (), {"environ": environ}),
        "central_trade_registry": registry,
        "central_trade_registry_snapshot": lambda **_kwargs: copy.deepcopy(
            snapshot or {"open_trades": []}
        ),
        "LOADED_BOTS": {"FALCON": SimpleNamespace(
            falcon_position_has_live_order_evidence=evidence[EVIDENCE.name]
        )},
        "get_falcon_paper_epoch_state": lambda *, for_http=False: copy.deepcopy(state),
        "paper_integrated_health": lambda: {},
        "normalize_registry_symbol": lambda value: str(value or "").upper().strip(),
        "TRADE_REGISTRY_IMPORT_ERROR": None,
        "memory_profile_step": lambda *_args: None,
    }
    selected_names = {
        "normalize_registry_bot",
        "get_open_positions_from_module",
        "_falcon_paper_epoch_selected",
        "_falcon_paper_epoch_modes_are_paper",
        "_is_unbound_falcon_paper_trade",
        "central_trade_registry_snapshot",
        "_central_trade_registry_scope_metadata",
        "_falcon_paper_epoch_open_positions",
        "_falcon_paper_epoch_entry_gate_status",
        "get_open_positions_central",
        "central_exposure_snapshot",
        "central_positions_route",
        "trade_registry_route",
        "trade_registry_reset_route",
        "trade_registry_health_route",
        "risk_registry_check_route",
        "build_trade_registry_report",
        "falcon_paper_epoch_state_route",
        "falcon_paper_epoch_events_route",
    }
    selected = [
        copy.deepcopy(node)
        for node in TREE.body
        if isinstance(node, ast.FunctionDef)
        and node.name in selected_names
        and node.name != "central_trade_registry_snapshot"
    ]
    snapshot_definitions = [
        node
        for node in TREE.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "central_trade_registry_snapshot"
    ]
    if snapshot_definitions:
        selected.append(copy.deepcopy(snapshot_definitions[0]))
    for node in selected:
        node.decorator_list = []
    module = ast.Module(body=sorted(selected, key=lambda node: node.lineno), type_ignores=[])
    ast.fix_missing_locations(module)
    exec(compile(module, str(SOURCE), "exec"), namespace)
    return namespace


def _epoch_state(rows):
    return {
        "ok": True,
        "status": "FALCON_PAPER_EPOCH_STATE_READY",
        "falcon_paper_epoch_id": "paper-20261210-a",
        "open_positions": copy.deepcopy(rows),
    }


@pytest.mark.parametrize("selector", ("", "  "))
def test_missing_selectors_do_not_expose_legacy_or_report_zero(tmp_path, selector):
    legacy = _position(bot="FALCON", trade_id="legacy", mode="PAPER")
    ns = _namespace(registry=_Registry([legacy]))
    ns["CENTRAL_DATA_DIR"] = tmp_path
    ns["os"].environ["CENTRAL_FALCON_PAPER_EPOCH_ID"] = selector
    if not selector:
        (tmp_path / "paper_epochs").mkdir()
    with pytest.raises(RuntimeError, match="CONFIGURATION_INCOMPLETE"):
        ns["_falcon_paper_epoch_open_positions"]()
    result = ns["central_exposure_snapshot"]()
    assert result["ok"] is False
    assert result["total_positions_open"] is None


def test_epoch_composes_active_falcon_with_nonfalcon_legacy_and_excludes_legacy_falcon():
    legacy_falcon = _position(bot="FALCON", trade_id="legacy-paper", mode="PAPER")
    turtle = _position(bot="TURTLE", trade_id="turtle-1")
    epoch_falcon = _position(
        bot="FALCON", trade_id="paper-20261210-a:trade-1", epoch_id="paper-20261210-a"
    )
    namespace = _namespace(
        epoch=True,
        registry=_Registry([legacy_falcon, turtle]),
        state=_epoch_state([epoch_falcon]),
    )

    positions = namespace["get_open_positions_central"]()

    assert [(row["bot"], row["trade_id"]) for row in positions] == [
        ("TURTLE", "turtle-1"),
        ("FALCON", "paper-20261210-a:trade-1"),
    ]


def test_epoch_uses_read_only_registry_when_mutating_reader_fails():
    turtle = _position(bot="TURTLE", trade_id="turtle-1")
    snapshot = {
        "open_trades": [
            _position(bot="FALCON", trade_id="legacy-paper", mode="PAPER"),
            turtle,
        ]
    }
    epoch_falcon = _position(
        bot="FALCON", trade_id="paper-20261210-a:trade-1", epoch_id="paper-20261210-a"
    )
    namespace = _namespace(
        epoch=True,
        registry=_Registry(rows=snapshot["open_trades"], error=OSError("fixture")),
        snapshot=snapshot,
        state=_epoch_state([epoch_falcon]),
    )

    positions = namespace["get_open_positions_central"]()

    assert [(row["bot"], row["trade_id"]) for row in positions] == [
        ("TURTLE", "turtle-1"),
        ("FALCON", "paper-20261210-a:trade-1"),
    ]


def test_epoch_fails_closed_if_read_only_registry_cannot_be_read():
    epoch_falcon = _position(
        bot="FALCON", trade_id="paper-20261210-a:trade-1", epoch_id="paper-20261210-a"
    )
    snapshot_calls = []
    namespace = _namespace(
        epoch=True,
        registry=_Registry(read_only_error=OSError("fixture")),
        state=_epoch_state([epoch_falcon]),
    )
    namespace["central_trade_registry_snapshot"] = lambda **_kwargs: (
        snapshot_calls.append(True) or {"open_trades": []}
    )

    result = namespace["central_exposure_snapshot"]()

    assert result["ok"] is False
    assert result["total_positions_open"] is None
    assert snapshot_calls == []


def test_central_exposure_counts_epoch_positions_and_not_quarantined_legacy_rows():
    epoch_falcon = _position(
        bot="FALCON", trade_id="paper-20261210-a:trade-1", epoch_id="paper-20261210-a"
    )
    namespace = _namespace(
        epoch=True,
        registry=_Registry([
            _position(bot="FALCON", trade_id="legacy-paper", mode="PAPER"),
            _position(bot="TURTLE", trade_id="turtle-1"),
        ]),
        state=_epoch_state([epoch_falcon]),
    )
    namespace.update({
        "_empty_runner_buckets": lambda: {
            "runners_1r_open": 0,
            "runners_2r_open": 0,
            "runners_3r_open": 0,
            "runners_5r_open": 0,
            "runners_10r_open": 0,
        },
        "_position_runner_r": lambda _row: 0.0,
        "_position_runner_pct": lambda _row: 0.0,
        "_update_runner_buckets": lambda *_args: None,
        "normalize_registry_symbol": lambda value: str(value or ""),
    })

    result = namespace["central_exposure_snapshot"]()

    assert result["ok"] is True
    assert result["source"] == "trade_registry_plus_falcon_paper_epoch"
    assert result["falcon_paper_epoch_included"] is True
    assert result["total_positions_open"] == 2
    assert result["long_positions_open"] == 2
    assert result["by_bot"]["FALCON"]["total"] == 1


def test_epoch_exposure_preserves_nonpaper_and_unknown_legacy_falcon_rows():
    live_falcon = _position(bot="FALCON", trade_id="legacy-live", mode="LIVE")
    unknown_falcon = _position(bot="FALCON", trade_id="legacy-unknown-mode")
    legacy_paper = _position(bot="FALCON", trade_id="legacy-paper", mode="PAPER")
    epoch_falcon = _position(
        bot="FALCON", trade_id="paper-20261210-a:trade-1", epoch_id="paper-20261210-a"
    )
    namespace = _namespace(
        epoch=True,
        registry=_Registry([live_falcon, unknown_falcon, legacy_paper]),
        state=_epoch_state([epoch_falcon]),
    )

    rows = namespace["get_open_positions_central"]()

    assert [row["trade_id"] for row in rows] == [
        "legacy-live",
        "legacy-unknown-mode",
        "paper-20261210-a:trade-1",
    ]


def test_epoch_exposure_does_not_quarantine_conflicting_mode_fields():
    conflict_registry_mode = _position(
        bot="FALCON", trade_id="legacy-conflict-registry-mode", mode="PAPER"
    )
    conflict_registry_mode.update({"execution_mode": "PAPER", "registry_mode": "REAL"})
    conflict_metadata_mode = _position(
        bot="FALCON", trade_id="legacy-conflict-metadata-mode", mode="PAPER"
    )
    conflict_metadata_mode["metadata"] = {"execution_mode": "LIVE"}
    registry = _Registry([conflict_registry_mode, conflict_metadata_mode])
    namespace = _namespace(
        epoch=True,
        registry=registry,
        state=_epoch_state([]),
    )

    rows = namespace["get_open_positions_central"]()
    snapshot = namespace["central_trade_registry_snapshot"](include_trades=False)

    assert [row["trade_id"] for row in rows] == [
        "legacy-conflict-registry-mode",
        "legacy-conflict-metadata-mode",
    ]
    assert snapshot["falcon_paper_legacy_quarantined_open_count"] == 0


@pytest.mark.parametrize("fields", [
    {"execution_sent": True},
    {"entry_sent": None},
    {"entry_order_snapshot": {}},
    {"metadata": {"order_id": "fixture"}},
    {"metadata": {"live_order": {"info": {"orderId": "fixture"}}}},
    {"metadata": {"terminal_stop_emergency_sent": False}},
    {"metadata": "unreadable"},
])
def test_epoch_preserves_contradictory_paper_rows_in_shared_exposure(fields):
    paper = _position(bot="FALCON", trade_id="paper", mode="PAPER")
    paper["execution_sent"] = False
    ambiguous = {**paper, "trade_id": "review", **fields}
    registry = _Registry([paper, ambiguous])
    ns = _namespace(epoch=True, registry=registry, state=_epoch_state([]))
    assert ns["get_open_positions_central"]() == [ambiguous]
    snapshot = ns["central_trade_registry_snapshot"](include_trades=False)
    assert snapshot["falcon_paper_legacy_quarantined_open_count"] == 1
    assert ns["_falcon_paper_epoch_open_positions"]() == []
    assert registry.load_calls == 0


def test_epoch_does_not_hide_registry_rows_if_falcon_detector_unavailable():
    paper = _position(bot="FALCON", trade_id="paper", mode="PAPER")
    ns = _namespace(epoch=True, registry=_Registry([paper]), state=_epoch_state([]))
    ns["LOADED_BOTS"].clear()
    assert ns["get_open_positions_central"]() == [paper]
    assert ns["central_trade_registry_snapshot"]()["falcon_paper_legacy_quarantined_open_count"] == 0


def test_epoch_position_does_not_disable_other_bots_empty_registry_fallback():
    active = _position(bot="FALCON", trade_id="active", epoch_id="paper-20261210-a")
    other = _position(bot="DONKEY H4", trade_id="other")
    ns = _namespace(epoch=True, registry=_Registry(), state=_epoch_state([active]))
    ns["LOADED_BOTS"]["DONKEY"] = SimpleNamespace(carregar_posicoes=lambda: [other])
    rows, count = ns["get_open_positions_central"](include_epoch_open_count=True)
    assert count == 1
    assert rows == [active, other]


@pytest.mark.parametrize("setup,side", [("TURTLE20", "LONG"), ("TURTLE55", "SHORT")])
def test_epoch_exposure_reads_turtle_display_card_without_rewriting_it(setup, side):
    active = _position(bot="FALCON", trade_id="active", epoch_id="paper-20261210-a")
    row = dict(bot="Turtle Breakout PRO 2.0", setup=setup, side=side, symbol="BTCUSDT",
               id=f"{setup}:BTCUSDT:{side}", status="OPEN")
    original = copy.deepcopy(row)
    ns = _namespace(epoch=True, registry=_Registry(), state=_epoch_state([active]))
    ns["LOADED_BOTS"]["TURTLE"] = SimpleNamespace(get_positions=lambda: {row["id"]: row})
    result = ns["central_positions_route"]()
    assert result["by_bot"] == {"FALCON": 1, "TURTLE": 1}
    assert result["positions"] == [active, dict(original, bot="TURTLE")]
    assert row == original and ns["_falcon_paper_epoch_open_positions"]() == [active]


@pytest.mark.parametrize("source,change", [
    ("DONKEY", {}), ("TURTLE", {"bot": "Turtle Breakout PRO 2.0 copy"}),
    ("TURTLE", {"setup": "FALCON15", "id": "FALCON15:BTCUSDT:LONG"}),
    ("TURTLE", {"id": "unbound"}), ("TURTLE", {"symbol": "ETHUSDT"}),
    ("TURTLE", {"side": "SHORT"}), ("TURTLE", {"status": "UNKNOWN"}),
    ("TURTLE", {"symbol": None, "id": "TURTLE20:None:LONG"}),
    ("TURTLE", {"side": "OTHER", "id": "TURTLE20:BTCUSDT:OTHER"}),
    ("TURTLE", {"paper_epoch_id": "paper-20261210-a"}),
])
def test_epoch_turtle_display_card_requires_consistent_source_and_id(source, change):
    row = dict(bot="Turtle Breakout PRO 2.0", setup="TURTLE20", side="LONG",
               symbol="BTCUSDT", id="TURTLE20:BTCUSDT:LONG", status="OPEN")
    row.update(change)
    ns = _namespace(epoch=True, registry=_Registry(), state=_epoch_state([]))
    ns["LOADED_BOTS"][source] = SimpleNamespace(get_positions=lambda: [row])
    response, status = ns["central_positions_route"]()
    assert status == 503 and response["count"] is None and response["positions"] is None


@pytest.mark.parametrize("items", [
    None,
    ["invalid"],
    [_position(bot="FALCON STRIKE", trade_id="wrong", mode="PAPER")],
])
def test_epoch_nonfalcon_fallback_rejects_unreadable_or_wrong_owner(items):
    ns = _namespace(epoch=True, registry=_Registry(), state=_epoch_state([]))
    ns["LOADED_BOTS"]["TURTLE"] = SimpleNamespace(get_positions=lambda: items)
    with pytest.raises((RuntimeError, TypeError)):
        ns["get_open_positions_central"]()
    snapshot = ns["central_exposure_snapshot"]()
    assert snapshot["ok"] is False
    assert snapshot["total_positions_open"] is None
    payload, status = ns["central_positions_route"]()
    assert status == 503 and payload["positions"] is None and payload["count"] is None


def test_epoch_module_read_exception_is_not_a_flat_portfolio():
    def unavailable():
        raise OSError("sensitive test detail")

    ns = _namespace(epoch=True, registry=_Registry(), state=_epoch_state([]))
    ns["LOADED_BOTS"]["TURTLE"] = SimpleNamespace(get_positions=unavailable)
    payload, status = ns["central_positions_route"]()
    assert status == 503 and payload["error_type"] == "OSError"
    assert payload["count"] is None and "sensitive test detail" not in str(payload)


def test_epoch_registry_snapshot_is_read_only_and_counts_only_proven_legacy_paper():
    registry = _Registry([
        _position(bot="FALCON", trade_id="legacy-paper", mode="PAPER"),
        _position(bot="FALCON", trade_id="legacy-live", mode="LIVE"),
        _position(bot="FALCON", trade_id="legacy-unknown-mode"),
        _position(bot="TURTLE", trade_id="turtle-1"),
    ])
    namespace = _namespace(epoch=True, registry=registry)

    snapshot = namespace["central_trade_registry_snapshot"](include_trades=True)

    assert snapshot["ok"] is True
    assert snapshot["open_count"] == 4
    assert snapshot["falcon_paper_legacy_quarantined_open_count"] == 1
    assert registry.read_only_calls == 1
    assert registry.load_calls == 0


def test_epoch_registry_snapshot_fails_closed_without_read_only_reader():
    class _MutatingOnlyRegistry:
        def __init__(self):
            self.load_calls = 0

        def load_registry(self):
            self.load_calls += 1
            return {"ok": True, "open_trades": []}

    registry = _MutatingOnlyRegistry()
    namespace = _namespace(epoch=True, registry=registry)

    snapshot = namespace["central_trade_registry_snapshot"](include_trades=False)

    assert snapshot["ok"] is False
    assert snapshot["open_count"] is None
    assert registry.load_calls == 0


def test_epoch_registry_snapshot_fails_closed_on_unhealthy_or_malformed_read_only_state():
    invalid_payloads = (
        {"ok": False, "open_trades": {}, "closed_trades": []},
        {"ok": True, "open_trades": None, "closed_trades": []},
        {"ok": True, "open_trades": {"bad": None}, "closed_trades": []},
    )
    for payload in invalid_payloads:
        registry = _Registry()
        registry.load_registry_raw_read_only = lambda payload=payload: copy.deepcopy(payload)
        namespace = _namespace(epoch=True, registry=registry)

        snapshot = namespace["central_trade_registry_snapshot"](
            include_trades=False
        )

        assert snapshot["ok"] is False, payload
        assert snapshot["open_count"] is None, payload
        assert registry.load_calls == 0


def test_epoch_risk_registry_comparison_subtracts_only_quarantined_paper_rows():
    namespace = _namespace(epoch=True)
    namespace.update({
        "request": type("_Request", (), {"method": "GET"})(),
        "central_exposure_snapshot": lambda: {
            "ok": True,
            "source": "trade_registry_plus_falcon_paper_epoch",
            "falcon_paper_epoch_included": True,
            "falcon_paper_epoch_open_count": 1,
            "total_positions_open": 4,
            "long_positions_open": 3,
            "short_positions_open": 1,
            "by_bot": {"FALCON": {"total": 3}},
        },
        "central_trade_registry_snapshot": lambda **_kwargs: {
            "ok": True,
            "loaded": True,
            "open_count": 4,
            "falcon_paper_legacy_quarantined_open_count": 1,
        },
    })

    result = namespace["risk_registry_check_route"]()

    assert result["ok"] is True
    assert result["registry"]["legacy_falcon_quarantined_open_count"] == 1
    assert result["registry"]["comparable_open_count"] == 4


def test_epoch_risk_registry_read_failure_is_not_reported_as_zero_positions():
    namespace = _namespace(epoch=True)
    namespace.update({
        "request": type("_Request", (), {"method": "GET"})(),
        "central_exposure_snapshot": lambda: {
            "ok": True,
            "source": "trade_registry_plus_falcon_paper_epoch",
            "falcon_paper_epoch_included": True,
            "falcon_paper_epoch_open_count": 0,
            "total_positions_open": 0,
            "long_positions_open": 0,
            "short_positions_open": 0,
        },
        "central_trade_registry_snapshot": lambda **_kwargs: {
            "ok": False,
            "loaded": False,
            "open_count": None,
            "falcon_paper_legacy_quarantined_open_count": None,
        },
    })

    result = namespace["risk_registry_check_route"]()

    assert result["ok"] is False
    assert result["status"] == "ALERTA"
    assert "Trade Registry não carregado." in result["issues"]
    assert "Trade Registry retornou ok=False." in result["issues"]
    assert "Contadores de exposição/Registry ausentes ou inválidos." in result["issues"]
    assert result["registry"]["open_count"] is None
    assert result["registry"]["comparable_open_count"] is None


def test_epoch_risk_registry_post_does_not_autosync_shared_registry():
    namespace = _namespace(epoch=True)
    sync_calls = []
    namespace.update({
        "request": type("_Request", (), {"method": "POST"})(),
        "autosync_trade_registry": lambda **kwargs: sync_calls.append(kwargs),
        "central_exposure_snapshot": lambda: {
            "ok": True,
            "source": "trade_registry_plus_falcon_paper_epoch",
            "falcon_paper_epoch_included": True,
            "falcon_paper_epoch_open_count": 0,
            "total_positions_open": 0,
            "long_positions_open": 0,
            "short_positions_open": 0,
            "by_bot": {},
        },
        "central_trade_registry_snapshot": lambda **_kwargs: {
            "ok": True,
            "loaded": True,
            "open_count": 0,
            "falcon_paper_legacy_quarantined_open_count": 0,
        },
    })

    result = namespace["risk_registry_check_route"]()

    assert sync_calls == []
    assert result["registry_sync"] == {
        "attempted": True,
        "error": "FALCON_EPOCH_SHARED_REGISTRY_AUTOSYNC_BLOCKED",
    }


def test_epoch_blocks_reset_of_shared_legacy_registry():
    class _ResettableRegistry:
        def __init__(self):
            self.reset_calls = 0

        def reset_trade_registry(self, **_kwargs):
            self.reset_calls += 1
            return {"ok": True}

    registry = _ResettableRegistry()
    namespace = _namespace(epoch=True, registry=registry)

    result, status = namespace["trade_registry_reset_route"]()

    assert status == 409
    assert result["status"] == "FALCON_EPOCH_SHARED_REGISTRY_RESET_FORBIDDEN"
    assert result["reset_performed"] is False
    assert registry.reset_calls == 0


def test_central_positions_route_labels_epoch_and_legacy_quarantine_separately():
    namespace = _namespace(epoch=True)
    namespace.update({
        "get_open_positions_central": lambda: [
            _position(
                bot="FALCON",
                trade_id="paper-20261210-a:trade-1",
                epoch_id="paper-20261210-a",
            )
        ],
        "normalize_registry_symbol": lambda value: str(value or "").upper(),
    })

    result = namespace["central_positions_route"]()

    assert result["ok"] is True
    assert result["source"] == "trade_registry_plus_falcon_paper_epoch"
    assert result["falcon_paper_epoch_included"] is True
    assert result["falcon_legacy_rows_quarantined"] is True
    assert result["by_bot"] == {"FALCON": 1}


def test_central_positions_route_returns_unknown_counts_when_epoch_read_fails():
    namespace = _namespace(epoch=True)
    namespace.update({
        "get_open_positions_central": lambda: (_ for _ in ()).throw(
            OSError("synthetic fixture")
        ),
    })

    result, status = namespace["central_positions_route"]()

    assert status == 503
    assert result["ok"] is False
    assert result["count"] is None
    assert result["positions"] is None


def test_shared_registry_routes_label_legacy_scope_without_projecting_epoch_rows():
    namespace = _namespace(epoch=True)
    snapshot_calls = []
    namespace.update({
        "request": type("_Request", (), {"args": {"full": "false"}})(),
        "central_trade_registry_snapshot": lambda **kwargs: (
            snapshot_calls.append(kwargs) or {"ok": True, "open_count": 4}
        ),
    })

    trade_registry = namespace["trade_registry_route"]()
    registry_health = namespace["trade_registry_health_route"]()

    for payload in (trade_registry, registry_health):
        assert payload["registry_scope"] == "SHARED_LEGACY_REGISTRY"
        assert payload["falcon_paper_epoch_selector_present"] is True
        assert payload["falcon_paper_epoch_positions_included"] is False
        assert payload["falcon_legacy_rows_quarantined_from_epoch_exposure"] is True
    assert snapshot_calls == [
        {"include_trades": False},
        {"include_trades": False},
    ]


def test_trade_registry_report_discloses_legacy_scope_and_epoch_exclusion():
    namespace = _namespace(epoch=True)
    namespace.update({
        "central_trade_registry_snapshot": lambda **_kwargs: {
            "ok": True,
            "loaded": True,
            "open_count": 1,
            "closed_count": 0,
            "open_trades": [_position(bot="FALCON", trade_id="legacy-historical")],
            "closed_trades": [],
            "trade_registry_file": "/data/trade_registry.json",
            "data_dir": "/data",
        },
        "_trade_registry_report_iter_trades": lambda rows: rows,
        "_trade_registry_report_count": lambda _rows, _key: {},
        "_trade_registry_report_duplicates": lambda *_args, **_kwargs: [],
        "_trade_registry_report_integrity": lambda *_args: {
            "score": 100,
            "problems_count": 0,
        },
        "_trade_registry_report_conflicts": lambda *_args: {
            "opposite_side": [],
            "multi_bot": [],
            "concentration": [],
        },
        "_merge_closed_trade_records_v1": lambda _rows: {"diagnostics": {}},
        "data_hora_sp_str": lambda: "2026-12-10 18:00:00",
    })

    result = namespace["build_trade_registry_report"]()

    assert result["registry_scope"] == "SHARED_LEGACY_REGISTRY"
    assert result["falcon_paper_epoch_selector_present"] is True
    assert result["falcon_paper_epoch_positions_included"] is False
    assert result["falcon_legacy_rows_quarantined_from_epoch_exposure"] is True
    assert "Posições da epoch Falcon PAPER incluídas neste relatório: não" in result["text"]
    assert "linhas Falcon legadas permanecem históricas" in result["text"]
    assert "/positions/central" in result["text"]
    assert "/paper_integrated/falcon_epoch/state" in result["text"]


def test_dedicated_epoch_state_route_reads_isolated_ledger_without_registry_access():
    epoch_position = _position(
        bot="FALCON", trade_id="paper-20261210-a:trade-1", epoch_id="paper-20261210-a"
    )
    epoch_closed = dict(epoch_position, trade_id="paper-20261210-a:trade-closed", status="CLOSED")
    state = _epoch_state([epoch_position])
    state.update({"positions": [epoch_position, epoch_closed], "pending_outcome": 0})
    namespace = _namespace(
        epoch=True,
        registry=_Registry(error=AssertionError("legacy Registry must not be read")),
        state=state,
    )

    response, status, headers = namespace["falcon_paper_epoch_state_route"]()

    assert status == 200
    assert response == {
        **state,
        "read_scope": "PERSISTED_EPOCH_LEDGER_ONLY",
        "runtime_admission_evaluated": False,
    }
    assert headers["Cache-Control"] == "no-store, no-cache, must-revalidate, max-age=0"
    assert headers["Pragma"] == "no-cache"
    assert response["falcon_paper_epoch_id"] == "paper-20261210-a"
    assert [row["status"] for row in response["positions"]] == ["OPEN", "CLOSED"]


def test_dedicated_epoch_state_route_fails_closed_when_ledger_read_raises():
    namespace = _namespace(epoch=True)
    namespace["get_falcon_paper_epoch_state"] = lambda *, for_http: (_ for _ in ()).throw(OSError("fixture"))

    response, status, headers = namespace["falcon_paper_epoch_state_route"]()

    assert status == 503
    assert response["ok"] is False
    assert response["status"] == "FALCON_PAPER_EPOCH_STATE_READ_FAILED:OSError"
    assert response["read_scope"] == "PERSISTED_EPOCH_LEDGER_ONLY"
    assert response["runtime_admission_evaluated"] is False
    assert response["positions"] is None
    assert headers["Cache-Control"] == "no-store, no-cache, must-revalidate, max-age=0"


def test_dedicated_epoch_events_route_exposes_only_valid_active_epoch_events():
    epoch_id = "paper-20261210-a"
    event = {
        "event_type": "TRADE_OPENED",
        "execution_mode": "PAPER",
        "paper_epoch_id": epoch_id,
        "trade_id": f"{epoch_id}:trade-1",
    }
    bot = type("Falcon", (), {})()
    bot.FALCON_PAPER_EPOCH_CONFIGURED = True
    bot.FALCON_PAPER_EPOCH_CONTEXT = type("Context", (), {"epoch_id": epoch_id})()
    bot.HEALTH = {"falcon_paper_epoch_routing_status": "UNRELATED_STALE_ERROR"}
    def forbidden_global_read():
        raise AssertionError("audit route must not consult the global stream")

    bot.get_events = forbidden_global_read
    bot.read_falcon_paper_epoch_events = lambda: ("CONFIGURED", [event])
    route = next(
        node for node in TREE.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "falcon_paper_epoch_events_route"
    )
    mode_helper = next(
        node for node in TREE.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "_falcon_paper_epoch_modes_are_paper"
    )
    app = Flask("falcon_paper_epoch_events_route_test")
    namespace = {
        "app": app,
        "request": request,
        "LOADED_BOTS": {"FALCON": bot},
        "data_hora_sp_str": lambda: "10/12/2026 18:00:00",
    }
    module = ast.Module(
        body=[copy.deepcopy(mode_helper), copy.deepcopy(route)], type_ignores=[]
    )
    exec(compile(ast.fix_missing_locations(module), str(SOURCE), "exec"), namespace)

    response = app.test_client().get("/paper/integrated/falcon-epoch/events?limit=1")

    assert response.status_code == 200
    assert response.headers["Cache-Control"].startswith("no-store")
    assert response.get_json() == {
        "ok": True,
        "status": "FALCON_PAPER_EPOCH_EVENTS_READ_ONLY",
        "generated_at": "10/12/2026 18:00:00",
        "falcon_paper_epoch_id": epoch_id,
        "count": 1,
        "events": [event],
        "read_scope": "ACTIVE_FALCON_PAPER_EPOCH_EVENT_STREAM_ONLY",
        "runtime_admission_evaluated": False,
    }

    bot.read_falcon_paper_epoch_events = lambda: ("CONFIGURED", [dict(event, mode="LIVE")])
    invalid = app.test_client().get("/paper_integrated/falcon_epoch/events")
    assert invalid.status_code == 503
    assert invalid.get_json()["status"] == "FALCON_PAPER_EPOCH_EVENT_IDENTITY_INVALID"
    assert invalid.get_json()["events"] is None

    for wrong_row in (dict(event, paper_epoch_id="other"), {}, None):
        bot.read_falcon_paper_epoch_events = lambda: ("CONFIGURED", [event, wrong_row])
        mixed = app.test_client().get("/paper_integrated/falcon_epoch/events")
        assert mixed.status_code == 503 and mixed.get_json()["events"] is None

    bad_limit = app.test_client().get("/paper_integrated/falcon_epoch/events?limit=501")
    assert bad_limit.status_code == 400


def test_partial_epoch_configuration_fails_closed_in_exposure_snapshot():
    namespace = _namespace()
    namespace["os"].environ["CENTRAL_FALCON_PAPER_EPOCH_ID"] = "paper-20261210-a"

    result = namespace["central_exposure_snapshot"]()

    assert result["ok"] is False
    assert result["status"] == "CENTRAL_EXPOSURE_SNAPSHOT_UNAVAILABLE"
    assert result["total_positions_open"] is None


def test_invalid_or_unavailable_epoch_state_fails_closed_without_legacy_fallback():
    registry = _Registry([_position(bot="FALCON", trade_id="legacy-paper", mode="PAPER")])
    for state in (
        {"ok": False, "falcon_paper_epoch_id": "paper-20261210-a", "open_positions": []},
        {"ok": True, "falcon_paper_epoch_id": "wrong-epoch", "open_positions": []},
        _epoch_state([_position(bot="FALCON", trade_id="bad", epoch_id="wrong-epoch")]),
        _epoch_state([_position(bot="FALCON", trade_id="") | {"mode": "PAPER", "paper_epoch_id": "paper-20261210-a"}]),
        _epoch_state([_position(bot="FALCON", trade_id="conflicting-execution", epoch_id="paper-20261210-a") | {"execution_mode": "LIVE"}]),
        _epoch_state([_position(bot="FALCON", trade_id="conflicting-registry", epoch_id="paper-20261210-a") | {"registry_mode": "REAL"}]),
        _epoch_state([_position(bot="FALCON", trade_id="conflicting-metadata", epoch_id="paper-20261210-a") | {"metadata": {"execution_mode": "LIVE"}}]),
    ):
        namespace = _namespace(epoch=True, registry=registry, state=state)

        result = namespace["central_exposure_snapshot"]()

        assert result["ok"] is False
        assert result["total_positions_open"] is None


def test_legacy_mode_keeps_legacy_falcon_rows_without_reading_epoch():
    registry = _Registry([
        _position(bot="FALCON", trade_id="legacy-1"),
        _position(bot="TURTLE", trade_id="turtle-1"),
    ])
    namespace = _namespace(registry=registry)
    namespace["get_falcon_paper_epoch_state"] = lambda: (_ for _ in ()).throw(
        AssertionError("epoch reader must not run without epoch selectors")
    )

    positions = namespace["get_open_positions_central"]()

    assert [row["bot"] for row in positions] == ["FALCON", "TURTLE"]


def test_generic_falcon_paper_entry_requires_full_epoch_health():
    namespace = _namespace(epoch=True)
    ready_health = {
        "paper_execution_enabled": True,
        "real_execution_enabled": False,
        # Aggregate admission remains blocked when legacy shared PAPER files
        # are absent; the isolated epoch must use its own complete gates.
        "admission_ready": False,
        "admission_status": "PAPER_STATE_FILES_MISSING",
        "falcon_paper_epoch_admission_ready": True,
        "falcon_paper_epoch_runtime_integration_status": "FALCON_PAPER_EPOCH_RUNTIME_INTEGRATED",
        "falcon_paper_epoch_runtime_integration_ready": True,
        "falcon_paper_epoch_id": "paper-20261210-a",
    }
    namespace["paper_integrated_health"] = lambda: copy.deepcopy(ready_health)
    gate = namespace["_falcon_paper_epoch_entry_gate_status"]

    assert gate(
        bot="FALCON", mode="PAPER", intended_live=False, reduce_only=False
    ) is None
    assert gate(
        bot="TURTLE", mode="PAPER", intended_live=False, reduce_only=False
    ) is None

    blocked_health = dict(
        ready_health,
        falcon_paper_epoch_runtime_integration_status="FALCON_PAPER_EPOCH_OUTCOME_PENDING",
        falcon_paper_epoch_runtime_integration_ready=False,
    )
    namespace["paper_integrated_health"] = lambda: blocked_health
    assert gate(
        bot="FALCON", mode="PAPER", intended_live=False, reduce_only=False
    ) == "FALCON_PAPER_EPOCH_OUTCOME_PENDING"


def test_base_risk_decision_uses_epoch_entry_gate_and_blocks_failed_exposure():
    base = next(
        node for node in TREE.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "can_open_trade_decision"
    )
    calls = {
        node.func.id
        for node in ast.walk(base)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    assert "_falcon_paper_epoch_entry_gate_status" in calls
    assert any(
        isinstance(node, ast.Compare)
        and isinstance(node.left, ast.Call)
        and isinstance(node.left.func, ast.Attribute)
        and node.left.func.attr == "get"
        and any(
            isinstance(arg, ast.Constant) and arg.value == "ok"
            for arg in node.left.args
        )
        and any(
            isinstance(comparator, ast.Constant) and comparator.value is False
            for comparator in node.comparators
        )
        for node in ast.walk(base)
    )


def test_final_risk_provider_preserves_epoch_gate_through_wrappers():
    providers = [
        node for node in TREE.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "can_open_trade_decision"
    ]
    assert len(providers) >= 3
    base, bridge_wrapper, final_provider = providers[0], providers[1], providers[-1]
    falcon_audit_wrapper = next(
        node for node in TREE.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "_can_open_trade_decision_v1_final"
    )

    def capture_line(variable):
        lines = [
            node.lineno
            for node in ast.walk(TREE)
            if isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name) and target.id == variable
                for target in node.targets
            )
            and isinstance(node.value, ast.Name)
            and node.value.id == "can_open_trade_decision"
        ]
        assert len(lines) == 1, variable
        return lines[0]

    bridge_capture = capture_line(
        "_ORIGINAL_CAN_OPEN_TRADE_DECISION_FOR_AUTO_REAL_BRIDGE_V1"
    )
    audit_capture = capture_line(
        "_ORIGINAL_CAN_OPEN_TRADE_DECISION_FOR_FALCON_LIVE_AUDIT_GUARD_V1"
    )

    def contains_call(node, name):
        return any(
            isinstance(item, ast.Call)
            and isinstance(item.func, ast.Name)
            and item.func.id == name
            for item in ast.walk(node)
        )

    assert contains_call(base, "_falcon_paper_epoch_entry_gate_status")
    assert base.lineno < bridge_capture < bridge_wrapper.lineno
    assert bridge_wrapper.lineno < audit_capture < falcon_audit_wrapper.lineno
    assert falcon_audit_wrapper.lineno < final_provider.lineno
    assert contains_call(bridge_wrapper, "auto_real_execution_bridge_v1_process")
    assert contains_call(falcon_audit_wrapper, "original")
    assert contains_call(final_provider, "_can_open_trade_decision_v1_final")


def test_falcon_paper_epoch_http_routes_dispatch_and_fail_closed():
    names = {
        "paper_integrated_health_route",
        "paper_integrated_health_alias_route",
        "paper_integrated_open_route",
        "_paper_executor_http_response",
        "falcon_paper_epoch_state_route",
        "falcon_paper_epoch_events_route",
        "paper_integrated_log_route",
    }
    route_nodes = [
        copy.deepcopy(node)
        for node in TREE.body
        if isinstance(node, ast.FunctionDef) and node.name in names
    ]
    assert {node.name for node in route_nodes} == names
    mode_helper = next(
        copy.deepcopy(node)
        for node in TREE.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "_falcon_paper_epoch_modes_are_paper"
    )
    route_nodes.append(mode_helper)
    app = Flask("falcon_paper_epoch_route_smoke")
    calls = []
    namespace = {
        "app": app,
        "request": request,
        "paper_integrated_health": lambda *, for_http: {"ok": for_http, "admission_ready": True},
        "get_paper_integrated_open_positions": lambda *, for_http: {"ok": for_http, "positions": []},
        "get_falcon_paper_epoch_state": lambda *, for_http: {
            "ok": for_http,
            "falcon_paper_epoch_id": "paper-route-test",
            "positions": [],
        },
        "read_paper_integrated_log": lambda *, limit, for_http: calls.append(limit)
        or {"ok": for_http, "items": []},
        "LOADED_BOTS": {},
        "data_hora_sp_str": lambda: "10/12/2026 18:00:00",
    }
    module = ast.Module(body=route_nodes, type_ignores=[])
    exec(compile(ast.fix_missing_locations(module), str(SOURCE), "exec"), namespace)

    client = app.test_client()
    for path in ("/paper_integrated/health", "/paper/integrated/health", "/paperintegratedhealth"):
        health = client.get(path)
        assert health.status_code == 200 and health.cache_control.no_store
        assert health.get_json() == {"ok": True, "admission_ready": True}
    assert client.get("/paper/integrated/open").get_json() == {
        "ok": True,
        "positions": [],
    }
    state_response = client.get("/paper/integrated/falcon-epoch/state")
    assert state_response.status_code == 200
    assert state_response.headers["Cache-Control"].startswith("no-store")
    assert state_response.get_json() == {
        "ok": True,
        "falcon_paper_epoch_id": "paper-route-test",
        "positions": [],
        "read_scope": "PERSISTED_EPOCH_LEDGER_ONLY",
        "runtime_admission_evaluated": False,
    }
    log = client.get("/paper_integrated/log?limit=3")
    assert log.status_code == 200 and log.cache_control.no_store
    assert log.get_json() == {
        "ok": True,
        "items": [],
    }
    assert calls == [3]

    event_bot = type("Falcon", (), {})()
    event_bot.FALCON_PAPER_EPOCH_CONFIGURED = True
    event_bot.FALCON_PAPER_EPOCH_CONTEXT = type(
        "Context", (), {"epoch_id": "paper-route-test"}
    )()
    event_bot.HEALTH = {"falcon_paper_epoch_routing_status": "CONFIGURED"}
    event_bot.read_falcon_paper_epoch_events = lambda: ("CONFIGURED", [{
        "event_type": "TRADE_OPENED",
        "execution_mode": "PAPER",
        "paper_epoch_id": "paper-route-test",
    }])
    namespace["LOADED_BOTS"]["FALCON"] = event_bot
    event_response = client.get("/paper/integrated/falcon-epoch/events")
    assert event_response.status_code == 200
    assert event_response.get_json()["read_scope"] == (
        "ACTIVE_FALCON_PAPER_EPOCH_EVENT_STREAM_ONLY"
    )

    # A concurrent call can have set HEALTH to CONFIGURED after a failed read.
    event_bot.read_falcon_paper_epoch_events = lambda: (
        "FALCON_PAPER_EPOCH_EVENT_READ_FAILED", None
    )
    failed_event_response = client.get("/paper/integrated/falcon-epoch/events")
    assert failed_event_response.status_code == 503
    assert failed_event_response.get_json()["status"] == (
        "FALCON_PAPER_EPOCH_EVENT_READ_FAILED"
    )
    assert failed_event_response.get_json()["events"] is None

    namespace["get_falcon_paper_epoch_state"] = lambda *, for_http: (_ for _ in ()).throw(
        RuntimeError("sensitive test detail")
    )
    failure = client.get("/paper_integrated/falcon_epoch/state")
    assert failure.status_code == 503
    assert failure.get_json()["status"] == (
        "FALCON_PAPER_EPOCH_STATE_READ_FAILED:RuntimeError"
    )
    assert "sensitive test detail" not in failure.get_data(as_text=True)
