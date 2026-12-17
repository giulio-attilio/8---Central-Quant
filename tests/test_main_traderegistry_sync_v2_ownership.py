import ast
import copy
import threading
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from registry_execution_identity import is_v2_execution_id


ROOT = Path(__file__).resolve().parents[1]
MAIN_SOURCE = (ROOT / "main.py").read_text(encoding="utf-8")
MAIN_TREE = ast.parse(MAIN_SOURCE)

_IDENTITY_ONE = "exec_00000000-0000-4000-8000-000000000001"
_IDENTITY_TWO = "exec_00000000-0000-4000-8000-000000000002"
_SOURCE_KEY = (
    'turtle-paper-register-occurrence:v1:{"setup":"TURTLE20","side":"LONG",'
    '"signal_ts":1700000000,"symbol":"BTCUSDT"}'
)

_SYNC_FUNCTIONS = {
    "_falcon_paper_epoch_selected",
    "get_open_positions_from_module",
    "_trpsf_v1_registry_lock",
    "_trade_registry_sync_symbol",
    "normalize_registry_symbol",
    "normalize_registry_bot",
    "_trade_registry_sync_side",
    "_trade_registry_sync_setup",
    "_trade_registry_sync_entry",
    "_trade_registry_sync_sl",
    "_trade_registry_sync_qty",
    "_trade_registry_sync_v2_register_source_key_valid",
    "_trade_registry_sync_v2_ownership",
    "_trade_registry_sync_protected_signature",
    "_trade_registry_existing_trade_ids",
    "_trade_registry_sync_candidate",
    "_trade_registry_signature_from_items",
    "_trade_registry_signature_map",
    "mark_registry_missing_trades",
    "sync_trade_registry_from_open_positions",
    "autosync_trade_registry",
}


class _BotModule:
    def __init__(self, positions, loader_error=None):
        self.positions = copy.deepcopy(positions)
        self.loader_error = loader_error

    def carregar_posicoes(self):
        if self.loader_error is not None:
            raise self.loader_error
        return copy.deepcopy(self.positions)


class _FakeTradeRegistry:
    def __init__(self, open_trades=None):
        self._lock = threading.RLock()
        self.registry = {"open_trades": copy.deepcopy(open_trades or {})}
        self.load_calls = 0
        self.read_only_load_calls = 0
        self.register_calls = []
        self.save_calls = []

    def load_registry(self):
        self.load_calls += 1
        return self.registry

    def load_registry_read_only(self):
        self.read_only_load_calls += 1
        return self.registry

    def get_trade_registry_snapshot(self):
        return {"open_trades": list(self.registry["open_trades"].values())}

    @staticmethod
    def make_trade_id(bot, symbol, side, setup):
        return f"{bot}:{setup}:{symbol}:{side}"

    def register_open_trade(self, **kwargs):
        self.register_calls.append(copy.deepcopy(kwargs))
        trade_id = self.make_trade_id(
            kwargs["bot"],
            kwargs["symbol"],
            kwargs["side"],
            kwargs["setup"],
        )
        self.registry["open_trades"][trade_id] = {
            "trade_id": trade_id,
            "bot": kwargs["bot"],
            "symbol": kwargs["symbol"],
            "side": kwargs["side"],
            "setup": kwargs["setup"],
            "status": "OPEN",
            "source": kwargs["source"],
        }
        return {"ok": True, "trade_id": trade_id}

    def save_registry(self, registry):
        self.save_calls.append(copy.deepcopy(registry))
        self.registry = registry
        return True


def _compile_sync_functions(namespace):
    nodes = [
        node
        for node in MAIN_TREE.body
        if isinstance(node, ast.FunctionDef) and node.name in _SYNC_FUNCTIONS
    ]
    assert {node.name for node in nodes} == _SYNC_FUNCTIONS
    module = ast.Module(body=nodes, type_ignores=[])
    ast.fix_missing_locations(module)
    namespace.setdefault(
        "c3_runtime_seam_v1",
        SimpleNamespace(
            _c3_closed_repair_writer_mutation_v1=(
                lambda _writer_id: nullcontext()
            )
        ),
    )
    namespace.setdefault("os", SimpleNamespace(environ={}))
    exec(compile(module, "<main-traderegistry-v2-ownership>", "exec"), namespace)
    return namespace


def _position(**overrides):
    position = {
        "id": "TURTLE20:BTCUSDT:LONG",
        "symbol": "BTCUSDT",
        "side": "LONG",
        "setup": "TURTLE20",
        "entry": 100.0,
        "stop": 95.0,
        "tp50": 105.0,
        "status": "OPEN",
    }
    position.update(overrides)
    return position


def _v2_owned_position(**overrides):
    position = _position()
    position.update(
        {
            "execution_id": _IDENTITY_ONE,
            "lifecycle_id": _IDENTITY_ONE,
            "registry_v2_routed": True,
            "registry_v2_register_idempotency_key": _SOURCE_KEY,
        }
    )
    position.update(overrides)
    return position


def _v1_trade(position, *, bot="TURTLE"):
    trade_id = f"{bot}:{position['setup']}:{position['symbol']}:{position['side']}"
    return {
        trade_id: {
            "trade_id": trade_id,
            "bot": bot,
            "symbol": position["symbol"],
            "side": position["side"],
            "setup": position["setup"],
            "status": "OPEN",
        }
    }


def _sync(
    registry,
    bot_positions,
    *,
    commit=True,
    write_gate=False,
    include_after_snapshot=True,
    include_position_snapshots=False,
    snapshot_calls=None,
    falcon_epoch_env=None,
):
    namespace = {
        "central_trade_registry": registry,
        "TRADE_REGISTRY_IMPORT_ERROR": None,
        "LOADED_BOTS": {
            bot: _BotModule(positions) for bot, positions in bot_positions.items()
        },
        "REGISTRY_V2_PAPER_WRITE_ENABLED": write_gate,
        "_TRADE_REGISTRY_V2_TURTLE_REGISTER_OCCURRENCE_PREFIX": (
            "turtle-paper-register-occurrence:v1:"
        ),
        "is_v2_execution_id": is_v2_execution_id,
        "json": __import__("json"),
        "os": SimpleNamespace(environ=dict(falcon_epoch_env or {})),
        "data_hora_sp_str": lambda: "2026-08-11T12:00:00-03:00",
        "_position_runner_r": lambda _position: None,
        "_position_runner_pct": lambda _position: None,
        "central_trade_registry_snapshot": lambda include_trades=False: (
            snapshot_calls.append(include_trades)
            if snapshot_calls is not None
            else None
        ) or {},
        "memory_profile_step": lambda _label: None,
    }
    _compile_sync_functions(namespace)
    return namespace["sync_trade_registry_from_open_positions"](
        commit=commit,
        include_after_snapshot=include_after_snapshot,
        include_position_snapshots=include_position_snapshots,
    )


def _mark_missing(registry, removed, *, timestamp="2026-09-06T01:00:00-03:00"):
    namespace = {
        "central_trade_registry": registry,
        "data_hora_sp_str": lambda: timestamp,
    }
    _compile_sync_functions(namespace)
    return namespace["mark_registry_missing_trades"](copy.deepcopy(removed))


def test_registry_sync_preview_reports_missing_without_mutating_registry():
    existing_position = _position()
    initial_registry = _v1_trade(existing_position)
    registry = _FakeTradeRegistry(initial_registry)

    result = _sync(registry, {"TURTLE": []}, commit=False)

    assert result["ok"] is True
    assert result["commit"] is False
    assert result["removed_count"] == 1
    assert result["removed"][0]["status"] == "OPEN"
    assert result["missing_mark_result"] is None
    assert registry.register_calls == []
    assert registry.save_calls == []
    assert registry.registry["open_trades"] == initial_registry


@pytest.mark.parametrize("bot", ("TURTLE", "PREDATOR"))
def test_plain_legacy_candidates_still_sync_to_v1(bot):
    registry = _FakeTradeRegistry()
    position = _position(setup="TURTLE20" if bot == "TURTLE" else "PREDATOR")

    result = _sync(registry, {bot: [position]})

    assert result["ok"] is True
    assert len(registry.register_calls) == 1
    assert registry.register_calls[0]["source"] == "main_traderegistry_sync"


@pytest.mark.parametrize("commit", (False, True))
@pytest.mark.parametrize(
    "epoch_env",
    (
        {"CENTRAL_FALCON_PAPER_EPOCH_ID": "   "},
        {"CENTRAL_FALCON_PAPER_EPOCH_ID": "paper-epoch-a"},
        {"CENTRAL_FALCON_PAPER_EPOCH_SOURCE_COMMIT": "a" * 40},
        {
            "CENTRAL_FALCON_PAPER_EPOCH_ID": "paper-epoch-a",
            "CENTRAL_FALCON_PAPER_EPOCH_SOURCE_COMMIT": "a" * 40,
        },
    ),
)
def test_falcon_epoch_sync_excludes_falcon_and_preserves_legacy_rows(commit, epoch_env):
    legacy_falcon = _v1_trade(_position(), bot="FALCON")
    registry = _FakeTradeRegistry(legacy_falcon)
    original_falcon = copy.deepcopy(legacy_falcon)
    turtle_position = _position()

    result = _sync(
        registry,
        {"FALCON": [_position()], "TURTLE": [turtle_position]},
        commit=commit,
        falcon_epoch_env=epoch_env,
        include_position_snapshots=True,
    )

    assert result["ok"] is True
    assert result["commit"] is commit
    assert result["falcon_paper_epoch_sync_status"] == (
        "FALCON_EXCLUDED_FROM_LEGACY_REGISTRY_SYNC"
    )
    assert result["falcon_paper_epoch_excluded_from_legacy_registry"] is True
    assert registry.load_calls == 0
    assert registry.read_only_load_calls == 1
    assert result["removed_count"] == 0
    assert result["missing_mutation_blocked"] is False
    assert result["_position_snapshots_internal"] == {"TURTLE": [turtle_position]}
    falcon_trade_id = next(iter(original_falcon))
    assert registry.registry["open_trades"][falcon_trade_id] == (
        original_falcon[falcon_trade_id]
    )
    assert [item["bot"] for item in registry.register_calls] == (
        ["TURTLE"] if commit else []
    )
    assert registry.save_calls == []


def test_falcon_epoch_sync_fails_closed_without_read_only_registry_reader():
    class LegacyOnlyRegistry:
        def __init__(self):
            self.load_calls = 0

        def load_registry(self):
            self.load_calls += 1
            raise AssertionError("mutating Registry reader must not be called")

    registry = LegacyOnlyRegistry()
    result = _sync(
        registry,
        {"TURTLE": []},
        falcon_epoch_env={"CENTRAL_FALCON_PAPER_EPOCH_ID": "paper-epoch-a"},
    )

    assert result["ok"] is False
    assert result["missing_mutation_blocked"] is True
    assert result["errors"][0]["error"] == "REGISTRY_READ_FAILED:RuntimeError"
    assert registry.load_calls == 0


@pytest.mark.parametrize("write_gate", (True, False))
def test_exact_v2_owned_candidate_never_registers_v1(write_gate):
    registry = _FakeTradeRegistry()

    result = _sync(
        registry,
        {"TURTLE": [_v2_owned_position()]},
        write_gate=write_gate,
    )

    assert result["ok"] is True
    assert registry.register_calls == []
    assert registry.save_calls == []
    assert result["skipped"] == [
        {
            "bot": "TURTLE",
            "reason": "EXACT_V2_OWNED",
            "execution_id": _IDENTITY_ONE,
            "lifecycle_id": _IDENTITY_ONE,
        }
    ]


def test_exact_v2_owned_candidate_protects_existing_v1_row_from_missing_mutation():
    position = _v2_owned_position()
    registry = _FakeTradeRegistry(_v1_trade(position))

    result = _sync(registry, {"TURTLE": [position]})

    trade = next(iter(registry.registry["open_trades"].values()))
    assert registry.register_calls == []
    assert registry.save_calls == []
    assert trade["status"] == "OPEN"
    assert "missing_from_bots" not in trade
    assert result["removed_count"] == 0


@pytest.mark.parametrize(
    "overrides",
    (
        {"execution_id": None},
        {"lifecycle_id": None},
        {"lifecycle_id": _IDENTITY_TWO},
        {"execution_id": "exec_not_canonical"},
        {"registry_v2_register_idempotency_key": "not-a-v2-source-key"},
        {
            "registry_v2_register_idempotency_key": (
                "turtle-paper-register-occurrence:v1:not-json"
            )
        },
    ),
)
def test_malformed_explicit_v2_claim_fails_closed_for_new_v1_materialization(overrides):
    registry = _FakeTradeRegistry()

    result = _sync(registry, {"TURTLE": [_v2_owned_position(**overrides)]})

    assert result["ok"] is False
    assert registry.register_calls == []
    assert registry.save_calls == []
    assert result["skipped"][0]["reason"] == "MALFORMED_V2_CLAIM"
    assert any(
        item["error"] == "REGISTRY_V2_OWNERSHIP_IDENTITY_INVALID"
        for item in result["errors"]
    )


def test_malformed_v2_claim_with_known_legacy_signature_cannot_mark_v1_missing():
    position = _v2_owned_position(lifecycle_id=_IDENTITY_TWO)
    registry = _FakeTradeRegistry(_v1_trade(position))

    result = _sync(registry, {"TURTLE": [position]})

    trade = next(iter(registry.registry["open_trades"].values()))
    assert registry.register_calls == []
    assert registry.save_calls == []
    assert trade["status"] == "OPEN"
    assert result["v2_ownership_missing_mutation_blocked"] is True
    assert result["missing_mark_result"]["error"] == (
        "REGISTRY_V2_OWNERSHIP_MISSING_MUTATION_BLOCKED"
    )


@pytest.mark.parametrize(
    "overrides",
    (
        {"logical_trade_id": "TURTLE:TURTLE20:BTCUSDT:LONG"},
        {"execution_id": _IDENTITY_ONE, "lifecycle_id": _IDENTITY_ONE},
        {"execution_mode": "PAPER", "registry_mode": "PAPER"},
    ),
)
def test_non_v2_legacy_fields_do_not_suppress_v1_materialization(overrides):
    registry = _FakeTradeRegistry()

    result = _sync(registry, {"TURTLE": [_position(**overrides)]})

    assert result["ok"] is True
    assert len(registry.register_calls) == 1


def test_ordinary_legacy_absence_still_marks_existing_v1_record_missing():
    position = _position()
    registry = _FakeTradeRegistry(_v1_trade(position))

    # A confirmed empty position source is different from having no bot
    # position source loaded at all.
    result = _sync(registry, {"TURTLE": []})

    trade = next(iter(registry.registry["open_trades"].values()))
    assert result["ok"] is True
    assert registry.save_calls
    assert trade["status"] == "MISSING_FROM_BOTS"
    assert trade["missing_from_bots"] is True


def test_any_position_loader_failure_aborts_sync_before_registry_mutations():
    existing_position = _position()
    registry = _FakeTradeRegistry(_v1_trade(existing_position))
    new_position = _position(symbol="ETHUSDT", id="TURTLE20:ETHUSDT:LONG")
    namespace = {
        "central_trade_registry": registry,
        "TRADE_REGISTRY_IMPORT_ERROR": None,
        "LOADED_BOTS": {
            "TURTLE": _BotModule([new_position]),
            "PREDATOR": _BotModule([], loader_error=OSError("disk temporarily unavailable")),
        },
        "REGISTRY_V2_PAPER_WRITE_ENABLED": False,
        "_TRADE_REGISTRY_V2_TURTLE_REGISTER_OCCURRENCE_PREFIX": (
            "turtle-paper-register-occurrence:v1:"
        ),
        "is_v2_execution_id": is_v2_execution_id,
        "json": __import__("json"),
        "data_hora_sp_str": lambda: "2026-11-04T12:00:00-03:00",
        "_position_runner_r": lambda _position: None,
        "_position_runner_pct": lambda _position: None,
        "central_trade_registry_snapshot": lambda include_trades=False: {},
        "memory_profile_step": lambda _label: None,
    }
    _compile_sync_functions(namespace)

    result = namespace["sync_trade_registry_from_open_positions"](commit=True)

    assert result["ok"] is False
    assert result["errors"] == [
        {"bot": "PREDATOR", "error": "POSITION_LOADER_FAILED:OSError"}
    ]
    assert result["missing_mark_result"]["error"] == (
        "REGISTRY_POSITION_READ_FAILED_NO_MUTATION"
    )
    assert result["removed_count"] == 0
    assert registry.register_calls == []
    assert registry.save_calls == []
    assert registry.registry["open_trades"] == _v1_trade(existing_position)


def test_enabled_bot_missing_from_loaded_set_aborts_sync_before_registry_mutations():
    existing_position = _position()
    registry = _FakeTradeRegistry(_v1_trade(existing_position))
    namespace = {
        "central_trade_registry": registry,
        "TRADE_REGISTRY_IMPORT_ERROR": None,
        "LOADED_BOTS": {"TURTLE": _BotModule([])},
        "BOT_CONFIGS": {
            "TURTLE": {"enabled_env": "ENABLE_TURTLE"},
            "PREDATOR": {"enabled_env": "ENABLE_PREDATOR"},
        },
        "env_bool": lambda name, default=False: name == "ENABLE_PREDATOR",
        "REGISTRY_V2_PAPER_WRITE_ENABLED": False,
        "_TRADE_REGISTRY_V2_TURTLE_REGISTER_OCCURRENCE_PREFIX": (
            "turtle-paper-register-occurrence:v1:"
        ),
        "is_v2_execution_id": is_v2_execution_id,
        "json": __import__("json"),
        "data_hora_sp_str": lambda: "2026-11-04T12:00:00-03:00",
        "_position_runner_r": lambda _position: None,
        "_position_runner_pct": lambda _position: None,
        "central_trade_registry_snapshot": lambda include_trades=False: {},
        "memory_profile_step": lambda _label: None,
    }
    _compile_sync_functions(namespace)

    result = namespace["sync_trade_registry_from_open_positions"](commit=True)

    assert result["ok"] is False
    assert result["errors"] == [
        {"bot": "PREDATOR", "error": "BOT_POSITION_SOURCE_UNAVAILABLE"}
    ]
    assert result["missing_mark_result"]["error"] == (
        "REGISTRY_BOT_SET_INCOMPLETE_NO_MUTATION"
    )
    assert result["missing_mutation_blocked"] is True
    assert registry.register_calls == []
    assert registry.save_calls == []
    assert registry.registry["open_trades"] == _v1_trade(existing_position)


def test_existing_registry_owner_not_loaded_aborts_sync_before_mutations():
    existing_position = _position()
    registry = _FakeTradeRegistry(_v1_trade(existing_position, bot="PREDATOR"))
    namespace = {
        "central_trade_registry": registry,
        "TRADE_REGISTRY_IMPORT_ERROR": None,
        "LOADED_BOTS": {"TURTLE": _BotModule([])},
        "BOT_CONFIGS": {"TURTLE": {"enabled_env": "ENABLE_TURTLE"}},
        "env_bool": lambda _name, default=False: default,
        "REGISTRY_V2_PAPER_WRITE_ENABLED": False,
        "_TRADE_REGISTRY_V2_TURTLE_REGISTER_OCCURRENCE_PREFIX": (
            "turtle-paper-register-occurrence:v1:"
        ),
        "is_v2_execution_id": is_v2_execution_id,
        "json": __import__("json"),
        "data_hora_sp_str": lambda: "2026-11-04T12:00:00-03:00",
        "_position_runner_r": lambda _position: None,
        "_position_runner_pct": lambda _position: None,
        "central_trade_registry_snapshot": lambda include_trades=False: {},
        "memory_profile_step": lambda _label: None,
    }
    _compile_sync_functions(namespace)

    result = namespace["sync_trade_registry_from_open_positions"](commit=True)

    assert result["ok"] is False
    assert result["errors"] == [
        {"bot": "PREDATOR", "error": "BOT_POSITION_SOURCE_UNAVAILABLE"}
    ]
    assert result["missing_mutation_blocked"] is True
    assert registry.register_calls == []
    assert registry.save_calls == []
    assert registry.registry["open_trades"] == _v1_trade(
        existing_position, bot="PREDATOR"
    )


def test_registry_read_failure_aborts_sync_before_registry_mutations():
    class _UnreadableRegistry(_FakeTradeRegistry):
        def load_registry(self):
            raise OSError("temporary disk read failure")

    position = _position()
    registry = _UnreadableRegistry()

    result = _sync(registry, {"TURTLE": [position]}, commit=True)

    assert result["ok"] is False
    assert result["errors"] == [{"error": "REGISTRY_READ_FAILED:OSError"}]
    assert result["missing_mark_result"]["error"] == (
        "REGISTRY_READ_FAILED_NO_MUTATION"
    )
    assert result["missing_mutation_blocked"] is True
    assert registry.register_calls == []
    assert registry.save_calls == []
    assert registry.registry["open_trades"] == {}


def test_malformed_registry_open_trades_aborts_sync_before_registry_mutations():
    position = _position()
    registry = _FakeTradeRegistry()
    registry.registry["open_trades"] = None

    result = _sync(registry, {"TURTLE": [position]}, commit=True)

    assert result["ok"] is False
    assert result["errors"] == [{"error": "REGISTRY_READ_FAILED:TypeError"}]
    assert result["missing_mark_result"]["error"] == (
        "REGISTRY_READ_FAILED_NO_MUTATION"
    )
    assert registry.register_calls == []
    assert registry.save_calls == []
    assert registry.registry["open_trades"] is None


def test_failed_missing_mark_persistence_makes_sync_unsuccessful():
    class _RejectingRegistry(_FakeTradeRegistry):
        def save_registry(self, registry):
            self.save_calls.append(copy.deepcopy(registry))
            return False

    position = _position()
    registry = _RejectingRegistry(_v1_trade(position))

    result = _sync(registry, {"TURTLE": []}, commit=True)

    assert result["ok"] is False
    assert result["missing_mark_result"] == {
        "ok": False,
        "error": "REGISTRY_SAVE_NOT_CONFIRMED",
        "registry_write": False,
    }


def test_registry_registration_failure_does_not_return_exception_details():
    class _RaisingRegistry(_FakeTradeRegistry):
        def register_open_trade(self, **kwargs):
            raise RuntimeError("sensitive diagnostic fixture")

    registry = _RaisingRegistry()
    result = _sync(registry, {"TURTLE": [_position()]}, commit=True)

    assert result["ok"] is False
    assert result["errors"] == [
        {
            "trade_id": "TURTLE:TURTLE20:BTCUSDT:LONG",
            "bot": "TURTLE",
            "symbol": "BTCUSDT",
            "error": "REGISTRY_REGISTER_FAILED",
        }
    ]
    assert "sensitive diagnostic fixture" not in repr(result)


def test_strict_position_loader_rejects_malformed_rows():
    namespace = {
        "memory_profile_step": lambda _label: None,
    }
    _compile_sync_functions(namespace)

    with pytest.raises(TypeError, match="LOCAL_POSITION_LOADER_ITEM_INVALID_TYPE"):
        namespace["get_open_positions_from_module"](
            SimpleNamespace(carregar_posicoes=lambda: {"trade-1": None}),
            key="TURTLE",
            raise_on_error=True,
        )


def test_invalid_position_fields_block_missing_mutation_for_existing_registry_trade():
    invalid_position = _position(entry=None)
    registry = _FakeTradeRegistry(_v1_trade(invalid_position))

    result = _sync(registry, {"TURTLE": [invalid_position]}, commit=True)

    trade = next(iter(registry.registry["open_trades"].values()))
    assert result["ok"] is False
    assert result["missing_mutation_blocked"] is True
    assert result["v2_ownership_missing_mutation_blocked"] is False
    assert result["missing_mark_result"]["error"] == (
        "REGISTRY_POSITION_DATA_MISSING_MUTATION_BLOCKED"
    )
    assert result["errors"] == [
        {"bot": "TURTLE", "error": "REGISTRY_POSITION_FIELDS_INVALID"}
    ]
    assert trade["status"] == "OPEN"
    assert "missing_from_bots" not in trade
    assert registry.save_calls == []


def test_sync_can_skip_after_snapshot_without_changing_commit_result():
    registry = _FakeTradeRegistry()
    snapshot_calls = []

    result = _sync(
        registry,
        {"TURTLE": [_position()]},
        include_after_snapshot=False,
        snapshot_calls=snapshot_calls,
    )

    assert result["ok"] is True
    assert result["commit"] is True
    assert result["imported_count"] == 1
    assert result["after"] is None
    assert result["after_snapshot_skipped"] is True
    assert snapshot_calls == []
    assert len(registry.register_calls) == 1


def test_sync_keeps_after_snapshot_by_default_for_commit_callers():
    registry = _FakeTradeRegistry()
    snapshot_calls = []

    result = _sync(
        registry,
        {"TURTLE": [_position()]},
        snapshot_calls=snapshot_calls,
    )

    assert result["ok"] is True
    assert result["after"] == {}
    assert result["after_snapshot_skipped"] is False
    assert snapshot_calls == [False]


def test_successful_sync_can_return_request_local_position_snapshot_on_opt_in():
    current_position = _position()
    registry = _FakeTradeRegistry(_v1_trade(current_position))

    result = _sync(
        registry,
        {"TURTLE": [current_position]},
        include_position_snapshots=True,
    )

    assert result["ok"] is True
    assert result["_position_snapshots_internal"] == {
        "TURTLE": [current_position]
    }


def test_failed_sync_never_returns_partial_position_snapshot():
    current_position = _position()
    registry = _FakeTradeRegistry(_v1_trade(current_position))
    namespace = {
        "central_trade_registry": registry,
        "TRADE_REGISTRY_IMPORT_ERROR": None,
        "LOADED_BOTS": {
            "TURTLE": _BotModule([current_position]),
            "PREDATOR": _BotModule([], loader_error=OSError("offline fixture")),
        },
        "REGISTRY_V2_PAPER_WRITE_ENABLED": False,
        "_TRADE_REGISTRY_V2_TURTLE_REGISTER_OCCURRENCE_PREFIX": (
            "turtle-paper-register-occurrence:v1:"
        ),
        "is_v2_execution_id": is_v2_execution_id,
        "json": __import__("json"),
        "data_hora_sp_str": lambda: "2026-11-04T12:00:00-03:00",
        "_position_runner_r": lambda _position: None,
        "_position_runner_pct": lambda _position: None,
        "central_trade_registry_snapshot": lambda include_trades=False: {},
        "memory_profile_step": lambda _label: None,
    }
    _compile_sync_functions(namespace)

    result = namespace["sync_trade_registry_from_open_positions"](
        commit=True,
        include_position_snapshots=True,
    )

    assert result["ok"] is False
    assert "_position_snapshots_internal" not in result
    assert registry.register_calls == []
    assert registry.save_calls == []


def test_autosync_skips_after_snapshot_only_for_can_open_hot_path():
    calls = []

    def sync(*, commit, include_after_snapshot=True):
        calls.append((commit, include_after_snapshot))
        return {
            "ok": True,
            "candidates_count": 0,
            "imported_count": 0,
            "skipped_count": 0,
            "errors_count": 0,
            "removed_count": 0,
            "removed": [],
            "missing_mark_result": None,
            "after": None,
            "after_snapshot_skipped": not include_after_snapshot,
        }

    namespace = {
        "TRADE_REGISTRY_AUTOSYNC_STATUS": {},
        "data_hora_sp_str": lambda: "2026-11-15T12:00:00-03:00",
        "sync_trade_registry_from_open_positions": sync,
    }
    _compile_sync_functions(namespace)
    namespace["sync_trade_registry_from_open_positions"] = sync

    namespace["autosync_trade_registry"]("can_open_trade")
    assert namespace["TRADE_REGISTRY_AUTOSYNC_STATUS"]["last_result"][
        "after_snapshot_skipped"
    ] is True
    namespace["autosync_trade_registry"]("manual")

    assert calls == [(True, False), (True, True)]
    assert namespace["TRADE_REGISTRY_AUTOSYNC_STATUS"]["last_ok"] is True
    assert namespace["TRADE_REGISTRY_AUTOSYNC_STATUS"]["last_result"][
        "after_snapshot_skipped"
    ] is False


def test_autosync_keeps_internal_positions_out_of_global_status():
    position_snapshot = {"TURTLE": [_position()]}
    calls = []

    def sync(*, commit, include_after_snapshot=True, **kwargs):
        calls.append((commit, include_after_snapshot, kwargs))
        return {
            "ok": True,
            "candidates_count": 0,
            "imported_count": 0,
            "skipped_count": 0,
            "errors_count": 0,
            "removed_count": 0,
            "removed": [],
            "missing_mark_result": None,
            "after": None,
            "after_snapshot_skipped": not include_after_snapshot,
            "_position_snapshots_internal": position_snapshot,
        }

    namespace = {
        "TRADE_REGISTRY_AUTOSYNC_STATUS": {},
        "data_hora_sp_str": lambda: "2026-11-15T12:00:00-03:00",
        "sync_trade_registry_from_open_positions": sync,
    }
    _compile_sync_functions(namespace)
    namespace["sync_trade_registry_from_open_positions"] = sync

    result = namespace["autosync_trade_registry"](
        "can_open_trade",
        include_position_snapshots=True,
    )

    assert result["_position_snapshots_internal"] is position_snapshot
    assert calls == [(True, False, {"include_position_snapshots": True})]
    assert "_position_snapshots_internal" not in repr(
        namespace["TRADE_REGISTRY_AUTOSYNC_STATUS"]
    )


def test_autosync_status_surfaces_unsuccessful_sync_without_error_details():
    namespace = {
        "TRADE_REGISTRY_AUTOSYNC_STATUS": {},
        "data_hora_sp_str": lambda: "2026-11-04T12:00:00-03:00",
        "sync_trade_registry_from_open_positions": lambda *, commit, **_kwargs: {
            "ok": False,
            "commit": commit,
            "errors_count": 1,
            "errors": [{"bot": "PREDATOR", "error": "POSITION_LOADER_FAILED:OSError"}],
            "candidates_count": 0,
            "imported_count": 0,
            "skipped_count": 0,
            "removed_count": 0,
            "removed": [],
            "missing_mark_result": {"ok": False},
            "after": None,
        },
    }
    _compile_sync_functions(namespace)
    namespace["sync_trade_registry_from_open_positions"] = lambda *, commit, **_kwargs: {
        "ok": False,
        "commit": commit,
        "errors_count": 1,
        "errors": [{"bot": "PREDATOR", "error": "POSITION_LOADER_FAILED:OSError"}],
        "candidates_count": 0,
        "imported_count": 0,
        "skipped_count": 0,
        "removed_count": 0,
        "removed": [],
        "missing_mark_result": {"ok": False},
        "after": None,
    }

    namespace["autosync_trade_registry"]("can_open_trade")

    assert namespace["TRADE_REGISTRY_AUTOSYNC_STATUS"]["last_ok"] is False
    assert namespace["TRADE_REGISTRY_AUTOSYNC_STATUS"]["last_error"] == (
        "TRADE_REGISTRY_AUTOSYNC_FAILED"
    )


def test_autosync_status_sanitizes_unexpected_exception_details():
    namespace = {
        "TRADE_REGISTRY_AUTOSYNC_STATUS": {},
        "data_hora_sp_str": lambda: "2026-11-04T12:00:00-03:00",
        "sync_trade_registry_from_open_positions": lambda *, commit, **_kwargs: (
            _ for _ in ()
        ).throw(RuntimeError("sensitive diagnostic fixture")),
    }
    _compile_sync_functions(namespace)
    namespace["sync_trade_registry_from_open_positions"] = lambda *, commit, **_kwargs: (
        _ for _ in ()
    ).throw(RuntimeError("sensitive diagnostic fixture"))

    with pytest.raises(RuntimeError, match="sensitive diagnostic fixture"):
        namespace["autosync_trade_registry"]("can_open_trade")

    assert namespace["TRADE_REGISTRY_AUTOSYNC_STATUS"]["last_error"] == (
        "TRADE_REGISTRY_AUTOSYNC_FAILED"
    )
    assert "sensitive diagnostic fixture" not in repr(
        namespace["TRADE_REGISTRY_AUTOSYNC_STATUS"]
    )


def test_missing_mark_is_persisted_once_then_becomes_idempotent():
    position = _position()
    open_trades = _v1_trade(position)
    trade_id = next(iter(open_trades))
    registry = _FakeTradeRegistry(open_trades)
    removed = [{"trade_id": trade_id}]

    first = _mark_missing(registry, removed)
    after_first = copy.deepcopy(registry.registry)
    second = _mark_missing(
        registry,
        removed,
        timestamp="2026-09-06T02:00:00-03:00",
    )

    assert first["ok"] is True
    assert first["marked_count"] == 1
    assert first["registry_write"] is True
    assert second == {
        "ok": True,
        "marked_count": 0,
        "marked": [],
        "already_marked": [trade_id],
        "registry_write": False,
    }
    assert len(registry.save_calls) == 1
    assert registry.registry == after_first


def test_existing_equivalent_missing_mark_preserves_timestamps_without_save():
    position = _position()
    open_trades = _v1_trade(position)
    trade_id = next(iter(open_trades))
    open_trades[trade_id].update(
        {
            "status": "MISSING_FROM_BOTS",
            "missing_from_bots": True,
            "missing_detected_at": "2026-09-05T20:00:00-03:00",
            "last_update": "2026-09-05T20:00:01-03:00",
        }
    )
    registry = _FakeTradeRegistry(open_trades)
    before = copy.deepcopy(registry.registry)

    result = _mark_missing(registry, [{"trade_id": trade_id}])

    assert result["marked_count"] == 0
    assert result["registry_write"] is False
    assert registry.save_calls == []
    assert registry.registry == before


def test_mixed_missing_batch_saves_only_the_effective_change():
    first = _position()
    second = _position(symbol="ETHUSDT", id="TURTLE20:ETHUSDT:LONG")
    open_trades = _v1_trade(first)
    open_trades.update(_v1_trade(second))
    first_id, second_id = tuple(open_trades)
    open_trades[first_id].update(
        {
            "status": "MISSING_FROM_BOTS",
            "missing_from_bots": True,
            "missing_detected_at": "2026-09-05T20:00:00-03:00",
            "last_update": "2026-09-05T20:00:01-03:00",
        }
    )
    registry = _FakeTradeRegistry(open_trades)

    result = _mark_missing(
        registry,
        [{"trade_id": first_id}, {"trade_id": second_id}],
    )

    assert result["marked_count"] == 1
    assert result["already_marked"] == [first_id]
    assert len(registry.save_calls) == 1
    assert registry.registry["open_trades"][first_id]["last_update"] == (
        "2026-09-05T20:00:01-03:00"
    )
    assert registry.registry["open_trades"][second_id]["last_update"] == (
        "2026-09-06T01:00:00-03:00"
    )


def test_missing_mark_fails_closed_when_persistence_is_not_confirmed():
    class _RejectingRegistry(_FakeTradeRegistry):
        def save_registry(self, registry):
            self.save_calls.append(copy.deepcopy(registry))
            return False

    position = _position()
    open_trades = _v1_trade(position)
    trade_id = next(iter(open_trades))
    registry = _RejectingRegistry(open_trades)
    before = copy.deepcopy(registry.registry)

    result = _mark_missing(registry, [{"trade_id": trade_id}])

    assert result == {
        "ok": False,
        "error": "REGISTRY_SAVE_NOT_CONFIRMED",
        "registry_write": False,
    }
    assert len(registry.save_calls) == 1
    assert registry.registry == before


def test_exact_v2_claim_without_a_legacy_signature_blocks_missing_mutation():
    position = _v2_owned_position(symbol=None, side=None, setup=None)
    registry = _FakeTradeRegistry(_v1_trade(_position()))

    result = _sync(registry, {"TURTLE": [position]})

    trade = next(iter(registry.registry["open_trades"].values()))
    assert registry.register_calls == []
    assert registry.save_calls == []
    assert trade["status"] == "OPEN"
    assert result["v2_ownership_missing_mutation_blocked"] is True
    assert result["missing_mark_result"]["error"] == (
        "REGISTRY_V2_OWNERSHIP_MISSING_MUTATION_BLOCKED"
    )
