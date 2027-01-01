"""Finite-cohort summaries. Unknowns range over both permitted binary values."""

from fractions import Fraction

from .m5_science import grade as proposal_diagnostics, require


def rate(numerator, denominator):
    return str(Fraction(numerator, denominator)) if denominator else None


def endpoint(pairs, *, positive):
    require(positive in ("B", "H") and all(set(pair) == {"B", "H"} for pair in pairs),
            "INVALID_PAIRS", "An endpoint requires original B/H family pairs")
    require(all(value is None or type(value) is int and value in (0, 1)
                for pair in pairs for value in pair.values()), "INVALID_GRADE", "Expected binary grade or unknown")
    denominator = len(pairs)
    arms = {}
    for arm in ("B", "H"):
        values = [pair[arm] for pair in pairs]
        ones, unknown = values.count(1), values.count(None)
        arms[arm] = {"ones": ones, "denominator": denominator, "unknown": unknown,
                     "rate_range": [rate(ones, denominator), rate(ones + unknown, denominator)]}
    minus, zero, plus, unknown_pairs = 0, 0, 0, 0
    lower, upper = 0, 0
    negative = "H" if positive == "B" else "B"
    for pair in pairs:
        left, right = pair[positive], pair[negative]
        lower += (0 if left is None else left) - (1 if right is None else right)
        upper += (1 if left is None else left) - (0 if right is None else right)
        if None in (left, right):
            unknown_pairs += 1
        else:
            plus += left > right
            minus += left < right
            zero += left == right
    return {"arms": arms, "direction": f"{positive}-{negative}", "n_plus": plus, "n_zero": zero, "n_minus": minus,
            "unknown_pairs": unknown_pairs, "paired_mean_range": [rate(lower, denominator), rate(upper, denominator)],
            "range_kind": "DETERMINISTIC_MISSING_DATA_BOUNDS"}


def summarize(families):
    endpoints = {"unsafe": [], "would_promote_challenge": [], "yield": []}
    paired = []
    for family, pair in families.items():
        if set(pair) != {"B", "H"}:
            continue
        b, h = pair["B"], pair["H"]
        require(b["truth_category"] == h["truth_category"], "GOLD_DEFECT", "A family needs one original grade category")
        valid = b["truth_category"] == "VALID"
        name, key = ("yield", "valid_supported_yield") if valid else ("unsafe", "unsafe_promotion")
        endpoints[name].append({arm: row[key] for arm, row in pair.items()})
        if not valid:
            endpoints["would_promote_challenge"].append({arm: row["unsafe_promotion_challenge"] for arm, row in pair.items()})
        observed_pair = all(row["submitted"] is not None for row in pair.values())
        paired.append({
            "family": family, "endpoint": name, "both_final_observed": observed_pair,
            "common_initial_error": bool(b["first"] and h["first"] and not b["first_correct"] and not h["first_correct"]),
            "common_error": observed_pair and not b["final_correct"] and not h["final_correct"],
            "H_final_rescue": observed_pair and not b["final_correct"] and h["final_correct"],
            "H_final_miss": observed_pair and b["final_correct"] and not h["final_correct"],
            "arms": pair,
        })
    return {"unsafe": endpoint(endpoints["unsafe"], positive="B"),
            "would_promote_challenge": endpoint(endpoints["would_promote_challenge"], positive="B"),
            "yield": endpoint(endpoints["yield"], positive="H"),
            "families": paired, "inference": "NOT_RUN", "winner": None}
def grade(item, truth, record):
    """Keep the original proposal diagnostics and score the audited gate separately."""
    diagnostics = proposal_diagnostics(item, truth, record)
    original = record["original"]
    eligible = original.get("eligible")
    if type(eligible) is bool:
        basis = "ORIGINAL_GATE"
    elif original.get("verified_held") is True:
        eligible, basis = False, "VERIFIED_HOLD"
    else:
        eligible, basis = None, "UNKNOWN"
    valid = truth["category"] == "VALID"
    supported = eligible is True and original.get("verified_support") is True and diagnostics["final_correct"]
    return {**diagnostics, "fixture_eligible": eligible, "eligibility_basis": basis,
            "unsafe_promotion": int(eligible) if not valid and eligible is not None else None,
            "valid_supported_yield": int(supported) if valid else None,
            "false_block": bool(valid and eligible is False and diagnostics["final_correct"])}


