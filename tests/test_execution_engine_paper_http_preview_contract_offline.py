"""The generic Execution Engine HTTP route must remain preview-only."""

import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "main.py"
TREE = ast.parse(SOURCE.read_text(encoding="utf-8"))


def _function(name):
    return next(
        node
        for node in TREE.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == name
    )


def _function_nodes(name):
    return [
        node
        for node in TREE.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == name
    ]


def test_generic_http_execution_route_forces_dry_run():
    route = _function("execution_engine_run_route")
    calls = [
        node
        for node in ast.walk(route)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "run_execution_engine"
    ]

    assert len(calls) == 1
    dry_run = next(
        keyword.value
        for keyword in calls[0].keywords
        if keyword.arg == "dry_run"
    )
    assert isinstance(dry_run, ast.Constant) and dry_run.value is True


def test_hard_kill_returns_preview_before_delegating_to_runner():
    wrapper = next(
        function
        for function in _function_nodes("run_execution_engine")
        if any(
            isinstance(node, ast.If)
            and isinstance(node.test, ast.Name)
            and node.test.id == "dry"
            and len(node.body) == 1
            and isinstance(node.body[0], ast.Return)
            and isinstance(node.body[0].value, ast.Call)
            and isinstance(node.body[0].value.func, ast.Name)
            and node.body[0].value.func.id
            == "_dry_run_hard_kill_v1_safe_preview"
            for node in function.body
        )
    )
    dry_branch = next(
        node
        for node in wrapper.body
        if isinstance(node, ast.If)
        and isinstance(node.test, ast.Name)
        and node.test.id == "dry"
    )
    assert len(dry_branch.body) == 1
    preview_return = dry_branch.body[0]
    assert isinstance(preview_return, ast.Return)
    assert isinstance(preview_return.value, ast.Call)
    assert isinstance(preview_return.value.func, ast.Name)
    assert preview_return.value.func.id == "_dry_run_hard_kill_v1_safe_preview"

    preview = _function("_dry_run_hard_kill_v1_safe_preview")
    calls = {
        node.func.id
        for node in ast.walk(preview)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    assert not calls.intersection(
        {
            "execute_paper_from_engine",
            "place_market_order",
            "create_disaster_stop_order",
            "close_position_market",
        }
    )
