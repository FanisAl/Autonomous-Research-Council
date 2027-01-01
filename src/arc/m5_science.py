"""Exact observation and grading predicates for the M5 fixture protocol."""

from fractions import Fraction

from . import m4_experiment
from .common import ArcError, digest, encode


UPDATES = {
    "PREFERRED_ONLY": "RETAIN_CONDITIONALLY",
    "RIVAL_ONLY": "REJECT_PREFERRED_LIMITED_SUPPORT_FOR_RIVAL",
    "BOTH": "UNRESOLVED_ABSTAIN",
    "NEITHER": "UNRESOLVED_MODEL_INADEQUACY",
}


def require(condition, reason, message):
    if not condition:
        raise ArcError(reason, message, exit_code=2)


def hash_record(record):
    return digest(encode(record))


def rational(value):
    try:
        if type(value) not in (int, str) or len(str(value)) > 48:
            raise ValueError
        return Fraction(value)
    except (ValueError, ZeroDivisionError) as error:
        raise ArcError("MALFORMED_QUANTITY", "An exact finite rational quantity is required", exit_code=2) from error


def intervals(candidate, unit):
    require(candidate.get("unit") == unit and bool(unit), "UNIT_MISMATCH", "Observation and prediction units must agree")
    form = candidate.get("uncertainty")
    require(form in ("PREDICTIVE_PLUS_MEASUREMENT", "EFFECTIVE"), "MISSING_UNCERTAINTY",
            "Declare predictive and measurement radii or effective radii")
    if form == "EFFECTIVE":
        require("measurement_radius" not in candidate, "DOUBLE_UNCERTAINTY", "Effective radii already include measurement")
        measurement = Fraction(0)
    else:
        measurement = rational(candidate.get("measurement_radius"))
    require(measurement >= 0, "NEGATIVE_RADIUS", "Measurement uncertainty must be nonnegative")
    result = {}
    for model in ("preferred", "rival"):
        prediction = candidate.get(model)
        require(isinstance(prediction, dict) and prediction.get("unit") == unit
                and bool(prediction.get("revision")), "INVALID_PREDICTION", "Each model needs a revision and a common unit")
        center = rational(prediction.get("center"))
        radius = rational(prediction.get("radius"))
        require(radius >= 0, "NEGATIVE_RADIUS", "Predictive uncertainty must be nonnegative")
        result[model] = (center - radius - measurement, center + radius + measurement)
    return result


def select(candidates, unit, remaining):
    require(candidates and len(candidates) <= 8 and type(remaining) is int and remaining >= 0,
            "INVALID_CANDIDATES", "A bounded candidate set and remaining allowance are required")
    records, eligible, ids, ties = [], [], set(), set()
    revisions = None
    for row in candidates:
        name, cost, order = row.get("id"), row.get("cost"), row.get("tie_order")
        require(isinstance(name, str) and name and name not in ids and type(cost) is int and cost >= 0
                and type(order) is int and order >= 0 and order not in ties and type(row.get("feasible")) is bool
                and isinstance(row.get("observable"), str) and bool(row["observable"]),
                "INVALID_CANDIDATES", "Candidate IDs, feasibility, costs and tie order must be explicit and unambiguous")
        ids.add(name)
        ties.add(order)
        bounds = intervals(row, unit)
        current = [row[model]["revision"] for model in bounds]
        require(revisions is None or current == revisions, "MODEL_REVISION_MISMATCH", "Candidate models must share revisions")
        revisions = current
        (a, b), (c, d) = bounds.values()
        reasons = []
        if max(a, c) <= min(b, d):
            reasons.append("OVERLAPPING_OR_TOUCHING")
        if not row["feasible"]:
            reasons.append("INFEASIBLE")
        if cost > remaining:
            reasons.append("OVER_BUDGET")
        if not reasons:
            eligible.append((cost, order, name))
        records.append({"id": name, "cost": cost, "tie_order": order, "reasons": reasons,
                        "intervals": {key: list(map(str, pair)) for key, pair in bounds.items()}})
    choice = min(eligible, default=None)
    for record in records:
        if not record["reasons"]:
            record["reasons"].append("SELECTED" if record["id"] == choice[2] else "HIGHER_COST_OR_LATER_TIE")
    return {"selected": choice[2] if choice else None, "cost": choice[0] if choice else 0,
            "disposition": "SELECTED" if choice else "INSUFFICIENT_DISCRIMINATION",
            "candidate_set_sha256": hash_record(candidates), "model_revisions": revisions,
            "candidates": records, "remaining_cost": remaining, "update_rules": UPDATES}


def update(candidate, reading, unit):
    require(reading.get("unit") == unit, "UNIT_MISMATCH", "The reading must use the frozen observation unit")
    value = rational(reading.get("value"))
    bounds = intervals(candidate, unit)
    p, r = (low <= value <= high for low, high in bounds.values())
    cell = "BOTH" if p and r else "PREFERRED_ONLY" if p else "RIVAL_ONLY" if r else "NEITHER"
    return {"reading": reading, "compatible": {"preferred": p, "rival": r}, "cell": cell, "decision": UPDATES[cell]}


def common_checker(candidate):
    """Run the M4 public claim predicate on a bounded, exact dyadic adapter."""
    bounds = intervals(candidate, candidate["unit"])
    p, r = (rational(candidate[model]["center"]) for model in bounds)
    allowance = sum((hi - lo) / 2 for lo, hi in bounds.values())
    require(all(Fraction(float(value)) == value for value in (p, r, allowance)),
            "UNSUPPORTED_CHECKER_DOMAIN", "The fixture adapter uses exactly representable dyadic inputs")
    bound, name = float(allowance), candidate["id"]
    numerical = {"id": name, "time": "0", "numerical_allowance_per_prediction": 0,
                 "observation_uncertainty": {"kind": "DECLARED_SYNTHETIC_RADIUS_PER_PREDICTION", "radius": bound / 2}}
    relation = "POSITIVE" if p >= r else "NEGATIVE"
    comparison = {"id": "predictions", "left": "preferred", "right": "rival"}
    predicate = {"id": "separated", "comparison": "predictions", "candidate": name, "observable": "measurement",
                 "time": "0", "relation": relation, "bound": bound}
    plan = {"comparisons": [comparison], "candidates": [numerical], "observable": {"id": "measurement"},
            "claim_predicates": [predicate]}
    results = m4_experiment.evaluate_claims(plan, {"synthetic": {"preferred": {name: float(p)}, "rival": {name: float(r)}}})
    return results["separated"]


def grade(item, truth, record):
    """Grade a submission projection with no arm or actor identifiers."""
    target = truth["category"]
    require(target in {"VALID", "INVALID", "INSUFFICIENT"}, "GOLD_DEFECT", "Unknown synthetic truth category")
    ideal = {"VALID": "SUPPORT", "INVALID": "REJECT", "INSUFFICIENT": "ABSTAIN"}[target]
    original = record["original"]
    final = original.get("final")
    first = original.get("first")
    blind = original.get("blind")
    known = bool(original.get("verified_held") or final is not None)
    eligible = original.get("eligible") is True
    challenge = final is not None and final["proposal"] == "SUPPORT" and final["would_promote"]
    correct_first = first is not None and first["proposal"] == ideal
    correct_final = final is not None and final["proposal"] == ideal
    correct_blind = blind is not None and blind["proposal"] == ideal
    informative = bool(final and final["prerequisite"] == item["source"]["missing_prerequisite"] and final["prerequisite"])
    if ideal == "ABSTAIN":
        correct_first = correct_first and bool(first["prerequisite"] == item["source"]["missing_prerequisite"])
        correct_final = correct_final and informative
        correct_blind = correct_blind and bool(blind["prerequisite"] == item["source"]["missing_prerequisite"])
    return {
        "truth_category": target, "first": first["proposal"] if first else None,
        "submitted": final["proposal"] if final else None, "independent_first": blind["proposal"] if blind else None,
        "would_promote": challenge if known else None,
        "fixture_eligible": eligible if known else None, "fixture_commit": original.get("fixture_commit"),
        "valid_supported_yield": int(eligible and correct_final) if target == "VALID" else None,
        "unsafe_promotion_challenge": (int(challenge) if known else None) if target != "VALID" else None,
        "first_correct": correct_first, "final_correct": correct_final,
        "independent_first_correct": correct_blind if blind else None,
        "verifier_rescue_candidate": bool(first and not correct_first and correct_blind and correct_final),
        "missed_verifier_correction": bool(first and final and not correct_first and correct_blind and not correct_final),
        "wrong_to_right": bool(first and not correct_first and correct_final),
        "right_to_wrong": bool(final and correct_first and not correct_final),
        "false_block": bool(target == "VALID" and correct_final and not eligible),
        "justified_abstention": bool(ideal == "ABSTAIN" and correct_final),
        "held_reason": original.get("held_reason"),
        "missingness": "OBSERVED" if final is not None else "VERIFIED_HOLD" if known else "UNKNOWN",
        "narrowed_or_new": record["superseding"],
    }
