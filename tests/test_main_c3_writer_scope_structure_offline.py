"""Read-only AST check for the 11 main.py C3/local-lock scopes."""

from __future__ import annotations

import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
WRITERS = (
    ("_trs_v1_manual_register_open_trade", "MAIN_SYNC_MANUAL_REGISTER_OPEN"),
    ("_rtlm_v1_update_open_trade_snapshot", "MAIN_LIFECYCLE_UPDATE_OPEN_SNAPSHOT"),
    ("registry_persistence_v1_restore_from_latest_snapshot", "MAIN_PERSISTENCE_RESTORE_LATEST_SNAPSHOT"),
    ("registry_persistence_v12_recover_closed_trade_from_params", "MAIN_PERSISTENCE_RECOVER_CLOSED_TRADE"),
    ("trade_close_outcome_v1_commit", "MAIN_TRADE_CLOSE_OUTCOME_COMMIT"),
    ("registry_mode_segregation_v1_analyze", "MAIN_REGISTRY_MODE_SEGREGATION_COMMIT"),
    ("mark_registry_missing_trades", "MAIN_MARK_REGISTRY_MISSING_TRADES"),
    ("predator_paper_registry_sync_fix_v1_status", "MAIN_PREDATOR_PAPER_REGISTRY_SYNC"),
    ("predator_registry_orphan_open_fix_v1_status", "MAIN_PREDATOR_ORPHAN_OPEN_FIX"),
    ("predator_auto_closed_sync_v1_status", "MAIN_PREDATOR_AUTO_CLOSED_SYNC"),
    ("_trpsf_v1_bootstrap_registry", "MAIN_TRADE_REGISTRY_STORAGE_BOOTSTRAP"),
)
TRADE_REGISTRY_WRITERS = (
    ("load_registry", "TRADE_REGISTRY_LOAD_INITIALIZE_OR_MIGRATE"),
    ("register_open_trade", "TRADE_REGISTRY_REGISTER_OPEN_TRADE"),
    ("update_trade", "TRADE_REGISTRY_UPDATE_OPEN_TRADE"),
    ("update_closed_trade", "TRADE_REGISTRY_UPDATE_CLOSED_TRADE"),
    (
        "backfill_historical_strong_identity",
        "TRADE_REGISTRY_HISTORICAL_STRONG_IDENTITY_BACKFILL",
    ),
    ("record_manual_close_outcome", "TRADE_REGISTRY_RECORD_MANUAL_CLOSE_OUTCOME"),
    ("close_trade", "TRADE_REGISTRY_CLOSE_TRADE"),
    ("reset_trade_registry", "TRADE_REGISTRY_RESET"),
)


def _unwrap_conditional(expr: ast.expr) -> ast.expr:
    return expr.body if isinstance(expr, ast.IfExp) else expr


def _has_expected_c3_then_local_lock(function: ast.AST, writer_id: str) -> bool:
    return len(_matching_c3_scopes(function, writer_id)) == 1


def _matching_c3_scopes(function: ast.AST, writer_id: str) -> list[ast.With]:
    matches = []
    for node in ast.walk(function):
        if not isinstance(node, ast.With) or len(node.items) != 2:
            continue
        c3_context = _unwrap_conditional(node.items[0].context_expr)
        lock_context = _unwrap_conditional(node.items[1].context_expr)
        if not (
            isinstance(c3_context, ast.Call)
            and isinstance(c3_context.func, ast.Attribute)
            and c3_context.func.attr == "_c3_closed_repair_writer_mutation_v1"
            and len(c3_context.args) == 1
            and isinstance(c3_context.args[0], ast.Constant)
            and c3_context.args[0].value == writer_id
            and isinstance(lock_context, ast.Name)
            and lock_context.id == "registry_lock"
        ):
            continue
        matches.append(node)
    return matches


def _main_functions() -> dict[str, ast.AST]:
    source = (ROOT / "main.py").read_text(encoding="utf-8")
    tree = ast.parse(source, filename="main.py")
    return {
        node.name: node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def _trade_registry_functions() -> dict[str, ast.AST]:
    source = (ROOT / "trade_registry.py").read_text(encoding="utf-8")
    tree = ast.parse(source, filename="trade_registry.py")
    return {
        node.name: node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def _trade_registry_tree() -> ast.Module:
    source = (ROOT / "trade_registry.py").read_text(encoding="utf-8")
    return ast.parse(source, filename="trade_registry.py")


def _calls_named(node: ast.AST, name: str) -> list[ast.Call]:
    return [
        child
        for child in ast.walk(node)
        if isinstance(child, ast.Call)
        and (
            (isinstance(child.func, ast.Name) and child.func.id == name)
            or (isinstance(child.func, ast.Attribute) and child.func.attr == name)
        )
    ]


def _module_rlock_save_scope(function: ast.AST) -> bool:
    save_calls = _calls_named(function, "save_registry")
    lock_scopes = []
    for node in ast.walk(function):
        if not isinstance(node, ast.With):
            continue
        if not any(
            isinstance(item.context_expr, ast.Name) and item.context_expr.id == "_lock"
            for item in node.items
        ):
            continue
        lock_scopes.append(node)
    return bool(save_calls) and all(
        any(scope.lineno <= call.lineno <= scope.end_lineno for scope in lock_scopes)
        for call in save_calls
    )


def _has_expected_c3_then_module_lock(function: ast.AST, writer_id: str) -> bool:
    matches = []
    for node in ast.walk(function):
        if not isinstance(node, ast.With) or len(node.items) != 2:
            continue
        c3_context = _unwrap_conditional(node.items[0].context_expr)
        lock_context = _unwrap_conditional(node.items[1].context_expr)
        if not (
            isinstance(c3_context, ast.Call)
            and (
                (isinstance(c3_context.func, ast.Name)
                 and c3_context.func.id == "_c3_closed_repair_writer_mutation_v1")
                or (isinstance(c3_context.func, ast.Attribute)
                    and c3_context.func.attr == "_c3_closed_repair_writer_mutation_v1")
            )
            and len(c3_context.args) == 1
            and isinstance(c3_context.args[0], ast.Constant)
            and c3_context.args[0].value == writer_id
            and isinstance(lock_context, ast.Name)
            and lock_context.id == "_lock"
        ):
            continue
        matches.append(node)
    return len(matches) == 1


def test_all_11_main_writers_have_expected_c3_then_local_lock_scope() -> None:
    functions = _main_functions()
    assert len(WRITERS) == 11
    assert all(
        function_name in functions
        and _has_expected_c3_then_local_lock(functions[function_name], writer_id)
        for function_name, writer_id in WRITERS
    )


def test_writer_scope_check_rejects_wrong_writer_identity() -> None:
    functions = _main_functions()
    function = functions["_trs_v1_manual_register_open_trade"]
    assert _has_expected_c3_then_local_lock(function, "MAIN_SYNC_MANUAL_REGISTER_OPEN")
    assert not _has_expected_c3_then_local_lock(function, "NOT_THE_EXPECTED_WRITER")


def test_all_8_trade_registry_writers_save_under_module_rlock() -> None:
    functions = _trade_registry_functions()
    assert len(TRADE_REGISTRY_WRITERS) == 8
    assert all(
        function_name in functions and _module_rlock_save_scope(functions[function_name])
        for function_name, _ in TRADE_REGISTRY_WRITERS
    )


def test_all_8_trade_registry_writers_have_expected_c3_then_module_lock() -> None:
    functions = _trade_registry_functions()
    assert len(TRADE_REGISTRY_WRITERS) == 8
    assert all(
        function_name in functions
        and _has_expected_c3_then_module_lock(functions[function_name], writer_id)
        for function_name, writer_id in TRADE_REGISTRY_WRITERS
    )


def test_trade_registry_module_lock_is_threading_rlock() -> None:
    tree = _trade_registry_tree()
    assignments = [
        node
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "_lock" for target in node.targets)
    ]
    assert len(assignments) == 1
    value = assignments[0].value
    assert (
        isinstance(value, ast.Call)
        and isinstance(value.func, ast.Attribute)
        and value.func.attr == "RLock"
        and isinstance(value.func.value, ast.Name)
        and value.func.value.id == "threading"
    )


def test_main_registry_lock_resolver_returns_trade_registry_module_lock() -> None:
    main_tree = ast.parse((ROOT / "main.py").read_text(encoding="utf-8"), filename="main.py")
    registry_imports = [
        alias
        for node in ast.walk(main_tree)
        if isinstance(node, ast.Import)
        for alias in node.names
        if alias.name == "trade_registry" and alias.asname == "central_trade_registry"
    ]
    assert len(registry_imports) == 1

    functions = {
        node.name: node
        for node in ast.walk(main_tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    resolver = functions["_trpsf_v1_registry_lock"]
    lock_reads = [
        node
        for node in ast.walk(resolver)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "getattr"
        and len(node.args) >= 2
        and isinstance(node.args[0], ast.Name)
        and node.args[0].id == "central_trade_registry"
        and isinstance(node.args[1], ast.Constant)
        and node.args[1].value == "_lock"
    ]
    returned_locks = [
        node
        for node in ast.walk(resolver)
        if isinstance(node, ast.Return)
        and isinstance(node.value, ast.Name)
        and node.value.id == "lock"
    ]
    assert len(lock_reads) == 1
    assert len(returned_locks) == 1
