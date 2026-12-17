"""Focused offline contract tests for the local PAPER/VERIFY risk dispatch."""

import ast
import sys
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest


ROOT = Path(__file__).resolve().parents[1]


@lru_cache(maxsize=None)
def _parsed_source(path):
    source = (ROOT / path).read_text(encoding="utf-8")
    return source, ast.parse(source)


def _function(path, name, namespace):
    source, tree = _parsed_source(path)
    matches = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == name
    ]
    assert len(matches) == 1
    exec(compile(ast.Module(body=matches, type_ignores=[]), str(path), "exec"), namespace)
    return matches[0], source


def _main_dispatch_enabled(module):
    environ = dict(__import__("os").environ)
    environ["PORT"] = "10000"
    namespace = {"os": SimpleNamespace(environ=environ), "urlsplit": urlsplit}
    _function("main.py", "_central_bot_uses_local_risk_endpoint", namespace)
    return namespace["_central_bot_uses_local_risk_endpoint"]


@pytest.mark.parametrize(
    "key,name,mode,url",
    [
        ("FALCON", "central_bots.falcon", "PAPER", "http://127.0.0.1:10000/can_open_trade"),
        ("FALCON", "central_bots.falcon", "VERIFY", "http://[::1]:10000/can_open_trade"),
        ("PREDATOR", "central_bots.predator", "PAPER", "http://127.0.0.1:10000/can_open_trade"),
        ("COBRA", "central_bots.cobra", "PAPER", "http://127.0.0.1:10000/can_open_trade"),
        ("DONKEY", "central_bots.donkey", "PAPER", "http://127.0.0.1:10000/can_open_trade"),
        ("TRENDPRO", "central_bots.trendpro", "VERIFY", "http://127.0.0.1:10000/can_open_trade"),
        ("MEME", "central_bots.meme", "PAPER", "http://127.0.0.1:10000/can_open_trade"),
    ],
)
def test_only_loaded_paper_or_verify_bot_with_exact_local_endpoint_is_eligible(
    key, name, mode, url
):
    module = SimpleNamespace(__name__=name)
    if key == "FALCON":
        module.FALCON_MODE = mode
        module.CENTRAL_CAN_OPEN_TRADE_URL = url
    elif key == "PREDATOR":
        module.PREDATOR_MODE = mode
        module.CENTRAL_BASE_URL = url.rsplit("/can_open_trade", 1)[0]
    elif key == "MEME":
        module.MEME_EXECUTION_MODE = mode
        module.CENTRAL_BASE_URL = url.rsplit("/can_open_trade", 1)[0]
    else:
        module.EXECUTION_MODE = mode
        module.central_can_open_trade_url = lambda: url
    assert _main_dispatch_enabled(module)(key, module) is True


def test_turtle_local_dispatch_requires_enabled_central_connector_and_self_endpoint(monkeypatch):
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://central.example.onrender.com")
    module = SimpleNamespace(
        __name__="central_bots.turtle",
        TURTLE_RISK_GUARD_CONNECTOR_ENABLED=True,
        TURTLE_RISK_GUARD_URL="http://127.0.0.1:10000/can_open_trade",
        build_turtle_risk_guard_payload=lambda _sig: {},
    )
    assert _main_dispatch_enabled(module)("TURTLE", module) is True
    module.TURTLE_RISK_GUARD_CONNECTOR_ENABLED = False
    assert _main_dispatch_enabled(module)("TURTLE", module) is False


@pytest.mark.parametrize(
    "key,name,mode,url",
    [
        ("FALCON", "central_bots.falcon", "LIVE", "http://127.0.0.1:10000/can_open_trade"),
        ("PREDATOR", "central_bots.predator", "READY", "http://127.0.0.1:10000/can_open_trade"),
        ("FALCON", "untrusted.falcon", "PAPER", "http://127.0.0.1:10000/can_open_trade"),
        ("FALCON", "central_bots.falcon", "PAPER", "https://127.0.0.1:10000/can_open_trade"),
        ("FALCON", "central_bots.falcon", "PAPER", "http://127.0.0.1:10001/can_open_trade"),
        ("FALCON", "central_bots.falcon", "PAPER", "http://127.0.0.1:10000/can_open_trade?mode=LIVE"),
        ("FALCON", "central_bots.falcon", "PAPER", "http://user@127.0.0.1:10000/can_open_trade"),
        ("FALCON", "central_bots.falcon", "PAPER", "http://example.com:10000/can_open_trade"),
    ],
)
def test_dispatch_is_not_bound_for_live_or_non_exact_service_endpoint(key, name, mode, url):
    module = SimpleNamespace(__name__=name)
    if key == "FALCON":
        module.FALCON_MODE = mode
        module.CENTRAL_CAN_OPEN_TRADE_URL = url
    else:
        module.PREDATOR_MODE = mode
        module.CENTRAL_BASE_URL = url.rsplit("/can_open_trade", 1)[0]
    assert _main_dispatch_enabled(module)(key, module) is False


def test_startup_binds_dispatch_before_any_bot_worker_starts():
    _, source = _function(
        "main.py",
        "_central_bot_uses_local_risk_endpoint",
        {"os": SimpleNamespace(environ={"PORT": "10000"}), "urlsplit": urlsplit},
    )
    tree = ast.parse(source)
    startup = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "start_enabled_bots"
    )
    bind_line = next(
        node.lineno
        for node in ast.walk(startup)
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Attribute)
            and target.attr == "CENTRAL_CAN_OPEN_TRADE_DISPATCH"
            for target in node.targets
        )
    )
    launch_line = next(
        node.lineno
        for node in ast.walk(startup)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "starter"
    )
    assert bind_line < launch_line


def test_startup_injects_exact_central_provider_before_worker_launch(monkeypatch):
    _, tree = _parsed_source("main.py")
    startup = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "start_enabled_bots"
    )
    provider = lambda payload: {"allowed": True, "decision": "ALLOW", "payload": payload}
    observations = []
    module = SimpleNamespace(
        __name__="central_bots.falcon",
        FALCON_MODE="PAPER",
        CENTRAL_CAN_OPEN_TRADE_URL="http://127.0.0.1:10000/can_open_trade",
    )

    def start_worker():
        observations.append(
            getattr(module, "CENTRAL_CAN_OPEN_TRADE_DISPATCH", None) is provider
        )

    module.start_central_bot_threads = start_worker
    monkeypatch.setitem(
        sys.modules,
        "history_manager",
        SimpleNamespace(wrap_bot_module=lambda *_args: None),
    )
    namespace = {
        "BOT_CONFIGS": {
            "FALCON": {"enabled_env": "ENABLE_FALCON", "module": "falcon", "name": "Falcon"}
        },
        "LOADED_BOTS": {},
        "BOT_THREADS_STARTED": set(),
        "LOAD_ERRORS": {},
        "env_bool": lambda _key, default=False: True,
        "memory_profile_step": lambda *_args, **_kwargs: None,
        "load_bot": lambda _key, _cfg: module,
        "current_rss_mb": lambda: 0,
        "MEMORY_GC_THRESHOLD_MB": 100,
        "force_gc_if_needed": lambda *_args, **_kwargs: None,
        "_central_missing_enabled_bot_modules": lambda: [],
        "_central_bot_uses_local_risk_endpoint": _main_dispatch_enabled(module),
        "can_open_trade_decision": provider,
    }
    exec(
        compile(ast.Module(body=[startup], type_ignores=[]), "main.py", "exec"),
        namespace,
    )
    namespace["start_enabled_bots"]()
    assert observations == [True]
    assert namespace["BOT_THREADS_STARTED"] == {"FALCON"}
    assert module.CENTRAL_CAN_OPEN_TRADE_DISPATCH is provider


class _Requests:
    def __init__(self, response=None):
        self.calls = []
        self.response = response

    def post(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


class _Response:
    status_code = 200
    text = ""

    def __init__(self, payload):
        self.payload = payload

    def json(self):
        return self.payload


def _run_predator(mode, dispatcher, requests):
    namespace = {
        "PREDATOR_MODE": mode,
        "PREDATOR_REQUIRE_CENTRAL_RISK": True,
        "PREDATOR_REAL_MARGIN_USDT": 20.0,
        "PREDATOR_REAL_LEVERAGE": 3,
        "PREDATOR_REAL_NOTIONAL_USDT": 60.0,
        "CENTRAL_BASE_URL": "http://127.0.0.1:10000",
        "CENTRAL_CAN_OPEN_TRADE_DISPATCH": dispatcher,
        "requests": requests,
        "nome_limpo": lambda value: str(value).upper(),
        "central_personal_http_auth": lambda _url: None,
    }
    _function("bots/predator.py", "central_can_open_trade", namespace)
    return namespace["central_can_open_trade"]({"symbol": "BTCUSDT", "side": "LONG"})


def _run_falcon(mode, dispatcher, requests):
    namespace = {
        "FALCON_MODE": mode,
        "FALCON_SINGLE_LIVE_EXECUTION_PATH_VERSION": "test-v1",
        "FALCON_USE_CENTRAL_RISK": True,
        "FALCON_REAL_NOTIONAL_USDT": 5.0,
        "CENTRAL_CAN_OPEN_TRADE_URL": "http://127.0.0.1:10000/can_open_trade",
        "CENTRAL_CAN_OPEN_TRADE_DISPATCH": dispatcher,
        "requests": requests,
        "safe_float": lambda value, default=0.0: float(value) if value is not None else default,
        "normalize_symbol_for_central": lambda value: str(value).upper(),
        "central_personal_http_auth": lambda _url: None,
    }
    _function("bots/falcon.py", "central_can_open_trade", namespace)
    return namespace["central_can_open_trade"](
        {"symbol": "BTCUSDT", "side": "LONG", "entry": 100.0, "stop": 95.0}
    )


def _run_simple_bot(bot, mode, dispatcher, requests):
    namespace = {
        "EXECUTION_MODE": mode,
        "COBRA_CENTRAL_RISK_ENABLED": True,
        "COBRA_CENTRAL_RISK_FAIL_CLOSED": True,
        "COBRA_CENTRAL_RISK_TIMEOUT": 8,
        "DONKEY_CENTRAL_RISK_ENABLED": True,
        "DONKEY_CENTRAL_RISK_FAIL_CLOSED": True,
        "DONKEY_CENTRAL_RISK_TIMEOUT": 8,
        "TRENDPRO_CENTRAL_RISK_ENABLED": True,
        "TRENDPRO_CENTRAL_RISK_FAIL_CLOSED": True,
        "TRENDPRO_CENTRAL_RISK_TIMEOUT": 8,
        "CENTRAL_CAN_OPEN_TRADE_DISPATCH": dispatcher,
        "CENTRAL_CAN_OPEN_TRADE_URL": "http://127.0.0.1:10000/can_open_trade",
        "requests": requests,
        "nome_limpo": lambda value: str(value).upper(),
        "central_personal_http_auth": lambda _url: None,
        "data_hora_sp_str": lambda: "now",
    }
    namespace["central_can_open_trade_url"] = lambda: namespace[
        "CENTRAL_CAN_OPEN_TRADE_URL"
    ]
    function_path = {"COBRA": "bots/cobra.py", "DONKEY": "bots/donkey.py", "TRENDPRO": "bots/trendpro.py"}[bot]
    _function(function_path, "consultar_central_risk_manager", namespace)
    signal = {"symbol": "BTCUSDT", "side": "LONG", "entry": 100.0, "sl": 95.0}
    return namespace["consultar_central_risk_manager"](signal), signal


def _run_meme(mode, dispatcher, requests):
    namespace = {
        "MEME_EXECUTION_MODE": mode,
        "CENTRAL_BASE_URL": "https://central.example.onrender.com",
        "CENTRAL_RISK_TIMEOUT_SECONDS": 8,
        "CENTRAL_CAN_OPEN_TRADE_DISPATCH": dispatcher,
        "requests": requests,
        "nome_limpo": lambda value: str(value).upper(),
        "central_personal_http_auth": lambda _url: None,
        "data_hora_sp_str": lambda: "now",
        "time": SimpleNamespace(time=lambda: 1),
    }
    _function("bots/meme.py", "normalizar_decisao_risco", namespace)
    _function("bots/meme.py", "consultar_central_risk_manager", namespace)
    return namespace["consultar_central_risk_manager"]({"symbol": "BTCUSDT", "side": "LONG"})


def _run_turtle(dispatcher, requests):
    namespace = {
        "TURTLE_RISK_GUARD_CONNECTOR_ENABLED": True,
        "TURTLE_RISK_GUARD_FAIL_CLOSED": True,
        "TURTLE_RISK_GUARD_TIMEOUT_SECONDS": 8,
        "TURTLE_RISK_GUARD_CONNECTOR_VERSION": "test-v1",
        "TURTLE_RISK_GUARD_URL": "http://127.0.0.1:10000/can_open_trade",
        "CENTRAL_CAN_OPEN_TRADE_DISPATCH": dispatcher,
        "turtle_setup_env_gate": lambda _sig: {"allowed": True},
        "build_turtle_risk_guard_payload": lambda _sig: {"mode": "PAPER", "intended_live": False},
        "requests": requests,
        "central_personal_http_auth": lambda _url: None,
    }
    _function("bots/turtle.py", "call_turtle_risk_guard", namespace)
    return namespace["call_turtle_risk_guard"]({"symbol": "BTCUSDT", "side": "LONG"})


@pytest.mark.parametrize("runner", [_run_predator, _run_falcon])
def test_paper_dispatch_uses_same_provider_and_skips_loopback_http(runner):
    dispatched = []
    requests = _Requests()
    expected = {"allowed": True, "decision": "ALLOW", "status": "RISK_OK"}
    result = runner("PAPER", lambda payload: dispatched.append(payload) or expected, requests)
    assert result["allowed"] is True
    assert result["decision"] == "ALLOW"
    assert result["dispatch_transport"] == "IN_PROCESS"
    assert len(dispatched) == 1
    assert dispatched[0]["mode"] == "PAPER"
    assert requests.calls == []


@pytest.mark.parametrize("runner", [_run_predator, _run_falcon])
def test_live_mode_keeps_authenticated_http_path_even_if_dispatcher_is_present(runner):
    requests = _Requests(_Response({"allowed": True, "decision": "ALLOW"}))
    called = []
    result = runner("LIVE", lambda payload: called.append(payload), requests)
    assert result["allowed"] is True
    assert called == []
    assert len(requests.calls) == 1
    assert requests.calls[0][1]["timeout"] == 8


@pytest.mark.parametrize("runner", [_run_predator, _run_falcon])
def test_invalid_or_raising_direct_provider_fails_closed_without_http_fallback(runner):
    requests = _Requests()
    invalid = runner("PAPER", lambda _payload: {"decision": "ALLOW"}, requests)
    assert invalid["allowed"] is False
    assert invalid["decision"] == "DENY"
    assert requests.calls == []

    def raises(_payload):
        raise RuntimeError("synthetic provider failure")

    failed = runner("PAPER", raises, requests)
    assert failed["allowed"] is False
    assert failed["decision"] == "DENY"
    assert "synthetic provider failure" not in repr(failed)
    assert "CENTRAL_LOCAL_RISK_UNAVAILABLE" in repr(failed)
    assert requests.calls == []


@pytest.mark.parametrize(
    "runner",
    [
        lambda dispatcher, requests: _run_simple_bot("COBRA", "PAPER", dispatcher, requests)[0],
        lambda dispatcher, requests: _run_simple_bot("DONKEY", "PAPER", dispatcher, requests)[0],
        lambda dispatcher, requests: _run_simple_bot("TRENDPRO", "PAPER", dispatcher, requests)[0],
        lambda dispatcher, requests: _run_meme("PAPER", dispatcher, requests),
        _run_turtle,
    ],
)
def test_other_official_paper_bots_use_same_provider_without_http(runner):
    dispatched = []
    requests = _Requests()
    result = runner(
        lambda payload: dispatched.append(payload)
        or {"allowed": True, "decision": "ALLOW", "status": "RISK_OK"},
        requests,
    )
    assert result["allowed"] is True
    assert result["dispatch_transport"] == "IN_PROCESS"
    assert len(dispatched) == 1
    assert requests.calls == []


@pytest.mark.parametrize(
    "runner",
    [
        lambda dispatcher, requests: _run_simple_bot("COBRA", "PAPER", dispatcher, requests)[0],
        lambda dispatcher, requests: _run_simple_bot("DONKEY", "PAPER", dispatcher, requests)[0],
        lambda dispatcher, requests: _run_simple_bot("TRENDPRO", "PAPER", dispatcher, requests)[0],
        lambda dispatcher, requests: _run_meme("PAPER", dispatcher, requests),
        _run_turtle,
    ],
)
def test_other_official_paper_bots_fail_closed_on_invalid_local_result(runner):
    requests = _Requests()
    result = runner(lambda _payload: {"decision": "ALLOW"}, requests)
    assert result["allowed"] is False
    assert requests.calls == []

    def raises(_payload):
        raise RuntimeError("synthetic provider failure")

    result = runner(raises, requests)
    assert result["allowed"] is False
    assert "synthetic provider failure" not in repr(result)
    assert "CENTRAL_LOCAL_RISK_UNAVAILABLE" in repr(result)
    assert requests.calls == []


@pytest.mark.parametrize("bot", ["COBRA", "DONKEY", "TRENDPRO", "FALCON", "PREDATOR", "MEME", "TURTLE"])
@pytest.mark.parametrize("reply", [
    {"allowed": True, "decision": "DENY"},
    {"allowed": False, "decision": "ALLOW"},
    {"allowed": True, "decision": "WAIT"},
    {"allowed": True},
    {"allowed": 1, "decision": "ALLOW"},
    {"allowed": True, "decision": "ALLOW", "ok": False},
    {"allowed": True, "decision": "ALLOW", "ok": 1},
    {"allowed": True, "decision": "ALLOW", "ok": None},
    {"allowed": True, "decision": "ALLOW"},
    {"allowed": True, "decision": "ALLOW", "ok": True},
    {"allowed": False, "decision": "DENY", "reasons": ["LIMIT"]},
])
def test_local_risk_requires_consistent_decision_without_modifying_provider(bot, reply):
    requests = _Requests()
    original = dict(reply)
    calls = []

    def provide(payload):
        calls.append(payload)
        return reply

    if bot == "TURTLE":
        result = _run_turtle(provide, requests)
    elif bot in {"COBRA", "DONKEY", "TRENDPRO"}:
        result, signal = _run_simple_bot(bot, "PAPER", provide, requests)
        if bot == "TRENDPRO":
            assert signal["risk_precheck_allowed"] is result["allowed"]
            assert signal["risk_precheck_decision"] == result["decision"]
    else:
        runner = {"FALCON": _run_falcon, "PREDATOR": _run_predator, "MEME": _run_meme}[bot]
        result = runner("PAPER", provide, requests)
    approved = (
        original.get("ok", True) is True
        and original.get("allowed") is True
        and original.get("decision") == "ALLOW"
    )
    assert result["allowed"] is approved
    assert result["decision"] == ("ALLOW" if approved else "DENY")
    if original.get("reasons"):
        assert result.get("raw", result)["reasons"] == ["LIMIT"]
    assert len(calls) == 1
    assert requests.calls == []
    assert reply == original


@pytest.mark.parametrize("bot", ["COBRA", "DONKEY", "TRENDPRO"])
def test_simple_bot_live_mode_keeps_http_path(bot):
    requests = _Requests(_Response({"allowed": True, "decision": "ALLOW"}))
    called = []
    result, _signal = _run_simple_bot(
        bot, "LIVE", lambda payload: called.append(payload), requests
    )
    assert result["allowed"] is True
    assert called == []
    assert len(requests.calls) == 1
