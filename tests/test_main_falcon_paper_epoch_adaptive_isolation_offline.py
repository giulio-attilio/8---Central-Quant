import ast
from types import SimpleNamespace
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
MAIN = ROOT / "main.py"


def _load_builder(namespace):
    tree = ast.parse(MAIN.read_text(encoding="utf-8"), filename=str(MAIN))
    selected_names = {
        "_falcon_paper_epoch_selected",
        "build_adaptive_weight_engine_v1",
    }
    nodes = [
        item
        for item in tree.body
        if isinstance(item, ast.FunctionDef) and item.name in selected_names
    ]
    assert {node.name for node in nodes} == selected_names
    module = ast.Module(body=nodes, type_ignores=[])
    ast.fix_missing_locations(module)
    exec(compile(module, str(MAIN), "exec"), namespace)
    return namespace["build_adaptive_weight_engine_v1"]


def _builder_harness(*, epoch_selected, loaded_state, recommendation_calls):
    saved = []
    epoch_environment = (
        {"CENTRAL_FALCON_PAPER_EPOCH_ID": "unit_test_epoch"}
        if epoch_selected
        else {}
    )

    def recommend(state, *, outcome_records):
        recommendation_calls.append((state, outcome_records))
        return {
            "weights": {"Risk Manager Global": 30.0},
            "table": [],
            "outcome_records_detected": len(outcome_records or []),
        }

    namespace = {
        "os": SimpleNamespace(environ=epoch_environment),
        "_awe_safe_float": lambda value, default=0.0: default if value is None else float(value),
        "_awe_default_state": lambda: {"source": "BASELINE"},
        "_awe_load_state": lambda: loaded_state,
        "_awe_recommend_weights": recommend,
        "DECISION_SCORE_ENGINE_V1_WEIGHTS": {"Risk Manager Global": 30.0},
        "build_decision_score_engine_v1": lambda **_kwargs: {
            "inputs": {"bot": "FALCON", "mode": "PAPER"},
            "sizing": {},
            "hard_deny": False,
            "hard_wait": False,
            "confidence_score": 50.0,
            "votes": [],
            "recommended_order": {},
            "risk_manager": {},
            "capital_allocator": {},
            "decision_score": 50.0,
            "decision": "WAIT",
            "version": "test",
            "alerts": [],
        },
        "_awe_score_with_weights": lambda _payload, _weights: (50.0, 1500.0, 30.0, []),
        "_dse_decision_from_score": lambda *_args, **_kwargs: "WAIT",
        "_dse_confidence": lambda *_args, **_kwargs: 50.0,
        "ADAPTIVE_WEIGHT_ENGINE_V1_MIN_OBSERVATIONS": 10,
        "ADAPTIVE_WEIGHT_ENGINE_V1_MODE": "OBSERVATION_ONLY",
        "ADAPTIVE_WEIGHT_ENGINE_V1_VERSION": "test",
        "ADAPTIVE_WEIGHT_ENGINE_V1_CACHE": {},
        "data_hora_sp_str": lambda: "13/12/2026 12:00:00",
        "_awe_save_state": lambda state: saved.append(state) or True,
    }
    return _load_builder(namespace), saved


def test_falcon_paper_epoch_uses_baseline_and_never_persists_over_legacy_state():
    calls = []
    builder, saved = _builder_harness(
        epoch_selected=True,
        loaded_state={"source": "LEGACY"},
        recommendation_calls=calls,
    )

    result = builder(bot=" falcon ", mode="paper", persist=True)

    assert calls == [({"source": "BASELINE"}, [])]
    assert result["legacy_adaptive_history_isolated"] is True
    assert result["outcome_records_detected"] == 0
    assert result["evidence_quality"] == "BOOTSTRAP_INSUFFICIENT_OUTCOME_SAMPLE"
    assert result["state_saved"] is False
    assert result["persistence_skipped_reason"] == "FALCON_PAPER_EPOCH_ISOLATION"
    assert saved == []


@pytest.mark.parametrize(
    "bot,mode,epoch_selected,isolated",
    [
        ("DONKEY", "PAPER", True, False),
        ("FALCON", "LIVE", True, True),
        ("FALCON", None, True, True),
        ("FALCON", "PAPER", False, False),
    ],
)
def test_adaptive_history_isolation_tracks_falcon_epoch_not_optional_mode(
    bot, mode, epoch_selected, isolated
):
    calls = []
    legacy_state = {"source": "LEGACY"}
    builder, _saved = _builder_harness(
        epoch_selected=epoch_selected,
        loaded_state=legacy_state,
        recommendation_calls=calls,
    )

    result = builder(bot=bot, mode=mode, persist=False)

    if isolated:
        assert calls == [({"source": "BASELINE"}, [])]
        assert result["legacy_adaptive_history_isolated"] is True
    else:
        assert calls == [(legacy_state, None)]
        assert result["legacy_adaptive_history_isolated"] is False

