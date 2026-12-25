"""Recommend one of the existing profiles. An explicitly chosen profile is never replaced."""
TIERS = ["fast", "mid", "high", "max"]
POLICIES = ["auto", "economy", "balanced", "quality", "manual"]


def recommend(labels, provider, policy="auto"):
    complexity = labels["complexity"]
    tier = 0 if complexity <= 1 else 1 if complexity <= 3 else 2 if complexity == 4 else 3
    if complexity == 2 and not labels["requires_debugging"] and not labels["requires_code_editing"]:
        tier = 0
    if policy == "economy":
        tier -= 1
    elif policy == "quality":
        tier += 1
    prefix = "gpt" if provider in ("gpt", "codex") else "claude"
    return f"{prefix}-{TIERS[max(0, min(3, tier))]}"
