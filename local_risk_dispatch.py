"""Strict response contract for the in-process PAPER/VERIFY risk provider."""


def checked_local_risk_decision(result):
    """Snapshot a coherent decision, or use the caller's invalid-result denial.

    The base provider does not always set ok. If present, it must confirm
    success. Never infer an approval from one of two conflicting fields.
    """
    if not isinstance(result, dict):
        return None
    data = dict(result)
    allowed = data.get("allowed")
    if type(allowed) is not bool or data.get("ok", True) is not True:
        return None
    if data.get("decision") != ("ALLOW" if allowed else "DENY"):
        return None
    return data
