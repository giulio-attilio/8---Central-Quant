"""Offline contracts for composing isolated Falcon epoch positions in risk views."""

import ast
import copy
import os
from pathlib import Path

from flask import Flask, request


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "main.py"
TREE = ast.parse(SOURCE.read_text(encoding="utf-8"))


class _Registry:
    def __init__(self, rows=None, error=None, read_only_error=None):
        self.rows = rows or []
        self.error = error
        self.read_only_error = read_only_error

    def load_registry(self):
        if self.error:
            raise self.error
        return {"open_trades": copy.deepcopy(self.rows)}

    def load_registry_read_only(self):
        if self.read_only_error:
            raise self.read_only_error
        return {"ok": True, "open_trades": copy.deepcopy(self.rows)}


def _position(*, bot, trade_id, epoch_id=None):
    row = {
        "bot": bot,
        "trade_id": trade_id,
        "symbol": "BTCUSDT",
        "side": "LONG",
        "status": "OPEN",
    }
    if epoch_id is not None:
        row.update({"mode": "PAPER", "paper_epoch_id": epoch_id})
    return row


def _namespace(*, epoch=False, registry=None, snapshot=None, state=None):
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
        "LOADED_BOTS": {},
        "get_open_positions_from_module": lambda *_args, **_kwargs: [],
        "get_falcon_paper_epoch_state": lambda: copy.deepcopy(state),
        "paper_integrated_health": lambda: {},
        "normalize_registry_bot": lambda value: str(value or "").upper().strip(),
        "memory_profile_step": lambda *_args: None,
    }
    selected_names = {
        "_falcon_paper_epoch_selected",
        "_central_trade_registry_scope_metadata",
        "_falcon_paper_epoch_open_positions",
        "_falcon_paper_epoch_entry_gate_status",
        "get_open_positions_central",
        "central_exposure_snapshot",
        "central_positions_route",
        "trade_registry_route",
        "trade_registry_health_route",
        "build_trade_registry_report",
        "falcon_paper_epoch_state_route",
    }
    selected = [
        copy.deepcopy(node)
        for node in TREE.body
        if isinstance(node, ast.FunctionDef) and node.name in selected_names
    ]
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


def test_epoch_composes_active_falcon_with_nonfalcon_legacy_and_excludes_legacy_falcon():
    legacy_falcon = _position(bot="FALCON", trade_id="legacy-uncertain")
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
            _position(bot="FALCON", trade_id="legacy-uncertain"),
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
            _position(bot="FALCON", trade_id="legacy-uncertain"),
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
    namespace["get_falcon_paper_epoch_state"] = lambda: (_ for _ in ()).throw(OSError("fixture"))

    response, status, headers = namespace["falcon_paper_epoch_state_route"]()

    assert status == 503
    assert response["ok"] is False
    assert response["status"] == "FALCON_PAPER_EPOCH_STATE_READ_FAILED:OSError"
    assert response["read_scope"] == "PERSISTED_EPOCH_LEDGER_ONLY"
    assert response["runtime_admission_evaluated"] is False
    assert response["positions"] is None
    assert headers["Cache-Control"] == "no-store, no-cache, must-revalidate, max-age=0"


def test_partial_epoch_configuration_fails_closed_in_exposure_snapshot():
    namespace = _namespace()
    namespace["os"].environ["CENTRAL_FALCON_PAPER_EPOCH_ID"] = "paper-20261210-a"

    result = namespace["central_exposure_snapshot"]()

    assert result["ok"] is False
    assert result["status"] == "CENTRAL_EXPOSURE_SNAPSHOT_UNAVAILABLE"
    assert result["total_positions_open"] is None


def test_invalid_or_unavailable_epoch_state_fails_closed_without_legacy_fallback():
    registry = _Registry([_position(bot="FALCON", trade_id="legacy-uncertain")])
    for state in (
        {"ok": False, "falcon_paper_epoch_id": "paper-20261210-a", "open_positions": []},
        {"ok": True, "falcon_paper_epoch_id": "wrong-epoch", "open_positions": []},
        _epoch_state([_position(bot="FALCON", trade_id="bad", epoch_id="wrong-epoch")]),
        _epoch_state([_position(bot="FALCON", trade_id="") | {"mode": "PAPER", "paper_epoch_id": "paper-20261210-a"}]),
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


def test_falcon_paper_epoch_http_routes_dispatch_and_fail_closed():
    names = {
        "paper_integrated_health_route",
        "paper_integrated_open_route",
        "falcon_paper_epoch_state_route",
        "paper_integrated_log_route",
    }
    route_nodes = [
        copy.deepcopy(node)
        for node in TREE.body
        if isinstance(node, ast.FunctionDef) and node.name in names
    ]
    assert {node.name for node in route_nodes} == names
    app = Flask("falcon_paper_epoch_route_smoke")
    calls = []
    namespace = {
        "app": app,
        "request": request,
        "paper_integrated_health": lambda: {"ok": True, "admission_ready": True},
        "get_paper_integrated_open_positions": lambda: {"ok": True, "positions": []},
        "get_falcon_paper_epoch_state": lambda: {
            "ok": True,
            "falcon_paper_epoch_id": "paper-route-test",
            "positions": [],
        },
        "read_paper_integrated_log": lambda *, limit: calls.append(limit)
        or {"ok": True, "items": []},
    }
    module = ast.Module(body=route_nodes, type_ignores=[])
    exec(compile(ast.fix_missing_locations(module), str(SOURCE), "exec"), namespace)

    client = app.test_client()
    assert client.get("/paper_integrated/health").get_json() == {
        "ok": True,
        "admission_ready": True,
    }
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
    assert client.get("/paper_integrated/log?limit=3").get_json() == {
        "ok": True,
        "items": [],
    }
    assert calls == [3]

    namespace["get_falcon_paper_epoch_state"] = lambda: (_ for _ in ()).throw(
        RuntimeError("sensitive test detail")
    )
    failure = client.get("/paper_integrated/falcon_epoch/state")
    assert failure.status_code == 503
    assert failure.get_json()["status"] == (
        "FALCON_PAPER_EPOCH_STATE_READ_FAILED:RuntimeError"
    )
    assert "sensitive test detail" not in failure.get_data(as_text=True)
