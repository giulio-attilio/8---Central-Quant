from __future__ import annotations

import pytest

import executive_policy_manager
import executive_policy_priority


def test_policy_manager_evaluates_supplied_snapshot_without_reloading(monkeypatch):
    policies = [{"code": "NO_NEW_LONG", "payload": {}}]

    def unexpected_reload():
        raise AssertionError("request-scoped policy snapshot was reloaded")

    monkeypatch.setattr(executive_policy_manager, "get_active_policies", unexpected_reload)

    result = executive_policy_manager.evaluate_trade_against_policies(
        {"side": "LONG", "bot": "FALCON", "symbol": "BTCUSDT"},
        active_policies=policies,
    )

    assert result["ok"] is True
    assert result["allowed"] is False
    assert result["active_policy_count"] == 1


def test_policy_manager_rejects_malformed_supplied_snapshot():
    with pytest.raises(ValueError, match="EXECUTIVE_POLICY_SNAPSHOT_INVALID"):
        executive_policy_manager.evaluate_trade_against_policies(
            {"side": "LONG"}, active_policies=[None]
        )


def test_priority_resolver_does_not_reload_manager_for_supplied_snapshot(monkeypatch):
    policies = [{"code": "NO_NEW_LONG", "payload": {}}]

    def unexpected_reload():
        raise AssertionError("request-scoped policy snapshot was reloaded")

    monkeypatch.setattr(
        executive_policy_priority,
        "_load_active_policies_from_manager",
        unexpected_reload,
    )

    result = executive_policy_priority.resolve_executive_policy_priority(
        trade_payload={"side": "LONG", "bot": "FALCON", "symbol": "BTCUSDT"},
        policies=policies,
        commit=False,
    )

    assert result["ok"] is True
    assert result["policy_source"] == "provided_policies"
    assert result["dominant_code"] == "NO_NEW_LONG"
    assert result["allowed"] is False
