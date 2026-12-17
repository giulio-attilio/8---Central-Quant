import ast
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from falcon_paper_epoch_registry import falcon_paper_epoch_isolation_required


SOURCE = Path(__file__).resolve().parents[1] / "bots" / "falcon.py"


def _load_position_read_helpers(
    *, read_result=None, read_error=None, epoch_configured=False
):
    source = SOURCE.read_text(encoding="utf-8")
    tree = ast.parse(source)
    wanted = {"redis_get_json", "get_positions"}
    nodes = [
        node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name in wanted
    ]
    assert {node.name for node in nodes} == wanted
    module = ast.Module(body=nodes, type_ignores=[])
    ast.fix_missing_locations(module)

    class RedisReadLock:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    redis_reads = []

    def bandwidth_redis_get(_redis, _key, *, caller):
        assert caller == "central_bots.falcon"
        redis_reads.append(_key)
        if read_error is not None:
            raise read_error
        return read_result

    namespace = {
        "threading": threading,
        "redis_lock": RedisReadLock(),
        "position_mutation_lock": threading.RLock(),
        "redis": object(),
        "POSITIONS_KEY": "falcon:positions",
        "FALCON_PAPER_EPOCH_CONFIGURED": epoch_configured,
        "falcon_paper_epoch_isolation_required": falcon_paper_epoch_isolation_required,
        "FALCON_PAPER_EPOCH_CONTEXT": None,
        "_FALCON_PAPER_EPOCH_LEGACY_STATE_KEYS": frozenset(
            {"falcon:positions", "falcon:signals", "falcon:trades", "falcon:events"}
        ),
        "FALCON_PAPER_GLOBAL_EVENTS_KEY": "falcon:events",
        "__name__": "central_bots.falcon",
        "HEALTH": {},
        "bandwidth_redis_get": bandwidth_redis_get,
        "redis_reads": redis_reads,
    }
    exec(compile(module, str(SOURCE), "exec"), namespace)
    return namespace


def test_get_positions_returns_valid_persisted_mapping():
    positions = {"trade-1": {"symbol": "BTC/USDT"}}
    namespace = _load_position_read_helpers(read_result=positions)

    assert namespace["get_positions"]() == positions


def test_get_positions_fails_closed_on_redis_read_error():
    namespace = _load_position_read_helpers(read_error=OSError("offline"))

    with pytest.raises(RuntimeError, match="FALCON_POSITIONS_READ_FAILED|redis get falcon:positions failed"):
        namespace["get_positions"]()


@pytest.mark.parametrize("invalid_value", [[], 0])
def test_get_positions_rejects_non_mapping_persisted_values(invalid_value):
    namespace = _load_position_read_helpers(read_result=invalid_value)

    with pytest.raises(RuntimeError, match="FALCON_POSITIONS_READ_INVALID"):
        namespace["get_positions"]()


def test_get_positions_fails_closed_on_malformed_json():
    namespace = _load_position_read_helpers(read_result="not-json")

    with pytest.raises(RuntimeError, match="redis get falcon:positions failed"):
        namespace["get_positions"]()


def test_other_redis_json_reads_keep_the_existing_default_fallback():
    namespace = _load_position_read_helpers(read_error=OSError("offline"))

    assert namespace["redis_get_json"]("falcon:other", ["fallback"]) == ["fallback"]


def test_invalid_epoch_authority_blocks_legacy_position_read_before_redis():
    namespace = _load_position_read_helpers(
        read_result={"legacy": {"symbol": "BTC/USDT"}},
        epoch_configured=True,
    )

    with pytest.raises(
        RuntimeError, match="FALCON_PAPER_EPOCH_LEGACY_STATE_READ_BLOCKED"
    ):
        namespace["get_positions"]()

    assert namespace["redis_reads"] == []
    assert namespace["HEALTH"]["falcon_paper_epoch_routing_status"] == (
        "FALCON_PAPER_EPOCH_CONFIGURATION_INVALID"
    )


def test_configured_epoch_positions_route_from_integrated_ledger_only():
    namespace = _load_position_read_helpers(epoch_configured=True)
    epoch_id = "epoch-read-test"
    rows = [
        {
            "trade_id": "paper-1",
            "bot": "FALCON",
            "mode": "PAPER",
            "paper_epoch_id": epoch_id,
            "status": "OPEN",
            "symbol": "BTCUSDT",
        }
    ]
    namespace["FALCON_PAPER_EPOCH_CONTEXT"] = SimpleNamespace(epoch_id=epoch_id)
    namespace["get_falcon_paper_epoch_positions"] = lambda: {
        "ok": True,
        "falcon_paper_epoch_id": epoch_id,
        "positions": rows,
    }

    assert namespace["get_positions"]() == {"paper-1": rows[0]}
    assert namespace["redis_reads"] == []
    assert namespace["HEALTH"]["falcon_paper_epoch_positions_source"] == (
        "falcon_paper_epoch_ledger"
    )


def test_epoch_positions_reader_failure_never_falls_back_to_redis():
    namespace = _load_position_read_helpers(epoch_configured=True)
    epoch_id = "epoch-read-test"
    namespace["FALCON_PAPER_EPOCH_CONTEXT"] = SimpleNamespace(epoch_id=epoch_id)

    def fail_reader():
        raise OSError("epoch state unavailable")

    namespace["get_falcon_paper_epoch_positions"] = fail_reader
    with pytest.raises(RuntimeError, match="FALCON_PAPER_EPOCH_STATE_READ_FAILED"):
        namespace["get_positions"]()
    assert namespace["redis_reads"] == []
