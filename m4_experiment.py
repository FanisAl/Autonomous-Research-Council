"""Bounded trajectory evidence, numerical comparisons and observation selection."""

from fractions import Fraction
from math import isfinite, log2

from . import m4_fixtures
from .common import ArcError, encode


def finite_number(value):
    return type(value) in (int, float) and isfinite(value)


def candidate_bounds(candidate):
    uncertainty = candidate.get("observation_uncertainty")
    if not isinstance(uncertainty, dict) or uncertainty.get("kind") != "DECLARED_SYNTHETIC_RADIUS_PER_PREDICTION":
        raise ArcError("MISSING_UNCERTAINTY", "An observation needs an explicitly declared uncertainty model", exit_code=2)
    radius = uncertainty.get("radius")
    numerical = candidate.get("numerical_allowance_per_prediction")
    if not all(finite_number(value) and value >= 0 for value in (radius, numerical)):
        raise ArcError("MISSING_UNCERTAINTY", "Observation and numerical uncertainty must be finite nonnegative bounds", exit_code=2)
    return 2 * radius, 2 * numerical


def observation_index(candidate, grid, duration):
    try:
        index = Fraction(candidate["time"]) * grid
    except (ValueError, KeyError, TypeError, ZeroDivisionError) as error:
        raise ArcError("INVALID_OBSERVATION", "Use a finite rational sample time", exit_code=2) from error
    if index.denominator != 1 or not 0 <= index <= duration * grid:
        raise ArcError("INVALID_OBSERVATION", "The declared time is absent from the stored grid", exit_code=2)
    return int(index)


def choose_observation(candidates, left_predictions, right_predictions, preregistered):
    evaluations = []
    seen = set()
    for candidate in candidates:
        name, cost = candidate["id"], candidate["cost"]
        if not isinstance(name, str) or name in seen or type(cost) is not int or cost < 0:
            raise ArcError("INVALID_OBSERVATION", "Candidate IDs and costs must define a bounded ordered set", exit_code=2)
        seen.add(name)
        observation_bound, numerical_bound = candidate_bounds(candidate)
        left, right = left_predictions.get(name), right_predictions.get(name)
        if not all(map(finite_number, (left, right))):
            raise ArcError("MISSING_PREDICTION", "Both rivals must predict the declared observable", exit_code=2)
        signed = left - right
        combined = observation_bound + numerical_bound
        evaluations.append({**candidate, "left_prediction": left, "right_prediction": right, "signed_difference": signed,
                            "combined_declared_observation_uncertainty": observation_bound,
                            "combined_numerical_allowance": numerical_bound, "combined_bound": combined,
                            "discriminating": abs(signed) > combined})
    if preregistered not in seen:
        raise ArcError("INVALID_OBSERVATION", "The preregistered observation must remain in the declared candidates", exit_code=2)
    chosen = min((item for item in evaluations if item["discriminating"]), key=lambda row: (row["cost"], row["id"]), default=None)
    return {"status": "SELECTED" if chosen else "INSUFFICIENT_DISCRIMINATION", "preregistered_candidate": preregistered,
            "selected": chosen["id"] if chosen else None, "selection_scope": "DECLARED_CANDIDATES_ONLY", "candidates": evaluations}


def compare_predictions(predictions, comparison, candidate):
    return predictions[comparison["left"]][candidate] - predictions[comparison["right"]][candidate]


def check_selection(plan, comparison, predictions, selection):
    ordered = sorted(plan["candidates"], key=lambda candidate: (candidate["cost"], candidate["id"]))
    cheapest = next((candidate["id"] for candidate in ordered
                     if abs(compare_predictions(predictions, comparison, candidate["id"])) > sum(candidate_bounds(candidate))), None)
    required = comparison.get("required_candidate")
    expected_status = "SELECTED" if cheapest is not None else "INSUFFICIENT_DISCRIMINATION"
    passed = (selection["preregistered_candidate"] == plan["preregistered_candidate"]
              and selection["status"] == comparison["expected"] == expected_status and selection["selected"] == cheapest
              and (required is None or required == cheapest))
    return {"status": "PASS" if passed else "FAIL", "reported_candidate": selection["selected"],
            "minimum_cost_eligible_candidate": cheapest, "required_candidate": required,
            "required_disposition": comparison["expected"], "observed_disposition": expected_status}


def evaluate_claims(plan, predictions):
    comparisons = {item["id"]: item for item in plan["comparisons"]}
    candidates = {item["id"]: item for item in plan["candidates"]}
    reports = {}
    for claim in plan["claim_predicates"]:
        comparison, candidate = comparisons[claim["comparison"]], candidates[claim["candidate"]]
        relation, bound = claim["relation"], claim["bound"]
        observation_bound, numerical_bound = candidate_bounds(candidate)
        expected_bound = numerical_bound if relation == "EQUIVALENT" else observation_bound + numerical_bound
        if (claim["time"] != candidate["time"] or claim["observable"] != plan["observable"]["id"]
                or relation not in {"EQUIVALENT", "NEGATIVE", "POSITIVE"} or bound != expected_bound):
            raise ArcError("INVALID_CLAIM_PREDICATE", "A claim must bind the frozen comparison, sample and allowance", exit_code=2)
        outcomes = {}
        for route, values in predictions.items():
            delta = compare_predictions(values, comparison, candidate["id"])
            if relation == "EQUIVALENT":
                passed = abs(delta) <= bound
            elif relation == "NEGATIVE":
                passed = delta < -bound
            else:
                passed = delta > bound
            outcomes[route] = {"status": "PASS" if passed else "FAIL", "signed_difference": delta}
        reports[claim["id"]] = {**claim, "left": comparison["left"], "right": comparison["right"], "routes": outcomes,
                                "status": "PASS" if all(row["status"] == "PASS" for row in outcomes.values()) else "FAIL"}
    return reports


def validate_budget(plan):
    grids = plan["grids"]
    if len(grids) < 3 or any(type(grid) is not int or grid <= 0 for grid in grids) or any(b != 2 * a for a, b in zip(grids, grids[1:])):
        raise ArcError("INVALID_GRID", "Convergence requires at least three nested doubling grids", exit_code=2)
    expected_samples = len(plan["cases"]) * sum(plan["duration"] * grid + 1 for grid in [*grids, grids[-1]])
    if expected_samples > plan["resources"]["max_samples"]:
        raise ArcError("RESOURCE_LIMIT", "The planned trajectories exceed the frozen sample budget", exit_code=2)
    for candidate in plan["candidates"]:
        observation_index(candidate, grids[-1], plan["duration"])
        candidate_bounds(candidate)
    return expected_samples


def save_trajectories(plan, protocol_sha256, save):
    samples = validate_budget(plan)
    analytical, numerical, _ = m4_fixtures.KERNELS[plan["fixture"]]
    grids = plan["grids"]
    index = {}
    for case in plan["cases"]:
        stored = {"analytical": {}, "numerical": {}}
        for route, compute, sizes in (("analytical", analytical, [grids[-1]]), ("numerical", numerical, grids)):
            for grid in sizes:
                result = compute(case["parameters"], grid)
                states = result["states"]
                if len(states) != plan["duration"] * grid + 1 or not all(
                    len(point) == 2 and all(map(finite_number, point)) for point in states
                ):
                    raise ArcError("INVALID_TRAJECTORY", "The solver returned missing or nonfinite state data", exit_code=2)
                record = {"record_type": "FROZEN_TRAJECTORY", "origin": plan["origin"], "protocol_sha256": protocol_sha256,
                          "fixture": plan["fixture"], "case": case["id"], "route": route, "grid": grid,
                          "method": plan["methods"][route], **result}
                if len(encode(record)) > plan["resources"]["max_blob_bytes"]:
                    raise ArcError("RESOURCE_LIMIT", "A computed trajectory exceeds the frozen artifact byte limit", exit_code=2)
                stored[route][str(grid)] = save(record)
        index[case["id"]] = stored
    return {"record_type": "FROZEN_TRAJECTORIES", "origin": plan["origin"], "protocol_sha256": protocol_sha256,
            "samples": samples, "numerical_solves": len(grids) * len(index), "analytical_solves": len(index),
            "network_calls": 0, "model_calls": 0, "additional_spend": 0, "series": index}


def observed(states, definition):
    if definition["method"] == "SQUARED_MAGNITUDE":
        return [real * real + imaginary * imaginary for real, imaginary in states]
    if definition["method"] == "REAL_PART":
        return [point[0] for point in states]
    raise ArcError("INVALID_OBSERVABLE", "This observable has no registered projection")


def differences(coarse, fine, definition):
    stride = fine["grid"] // coarse["grid"]
    primary = coarse["states"]
    paired = fine["states"][::stride]
    if fine["grid"] != stride * coarse["grid"] or len(primary) != len(paired):
        raise ArcError("SEMANTIC_MISMATCH", "Frozen trajectory grids do not cover the same interval")
    state = [abs(complex(*a) - complex(*b)) for a, b in zip(primary, paired)]
    observable = [abs(a - b) for a, b in zip(observed(primary, definition), observed(paired, definition))]
    return {"state": state, "observable": observable}


def convergence(coarse, fine, tolerance, lower_order, upper_order, floor):
    if coarse <= floor and fine <= floor:
        return {"status": "BELOW_RESOLUTION_FLOOR", "order": None, "richardson_estimate": None,
                "coarser_step_difference": coarse, "finest_step_difference": fine}
    order = log2(coarse / fine) if coarse > floor and fine > floor else None
    in_range = order is not None and lower_order <= order <= upper_order
    estimate = fine / (2 ** order - 1) if in_range else None
    return {"status": "PASS" if in_range and estimate <= tolerance else "FAIL", "order": order,
            "richardson_estimate": estimate, "coarser_step_difference": coarse, "finest_step_difference": fine}


def evaluate(plan, index, read):
    grids = plan["grids"]
    tolerance = plan["tolerance"]
    observable = plan["observable"]
    _, _, boundary_check = m4_fixtures.KERNELS[plan["fixture"]]
    reports = {}
    predictions = {"analytical": {}, "numerical": {}}
    for case in plan["cases"]:
        name = case["id"]
        refs = index["series"][name]
        exact = read(refs["analytical"][str(grids[-1])])
        numeric = [read(refs["numerical"][str(grid)]) for grid in grids]
        absolute = []
        successive = []
        for series in numeric:
            grid = series["grid"]
            split = plan["cutoff"] * grid
            measured = differences(series, exact, observable)
            absolute.append({"grid": grid, "step": 1 / grid,
                             **{key: {"maximum": max(values), "first_interval": max(values[:split + 1]),
                                      "second_interval": max(values[split:])} for key, values in measured.items()}})
        for low, high in zip(numeric, numeric[1:]):
            successive.append({"grid": high["grid"], **{key: max(value) for key, value in differences(low, high, observable).items()}})
        order = {key: convergence(successive[-2][key], successive[-1][key], tolerance[key],
                                  *tolerance["order"], tolerance["roundoff_floor"]) for key in ("state", "observable")}
        boundary = (boundary_check(case["parameters"], numeric[-1], exact, tolerance["state"],
                                   earlier_grids=numeric[:-1], roundoff=tolerance["roundoff_floor"]) if boundary_check
                    else {"status": "NOT_APPLICABLE"})
        passed = (all(absolute[-1][key]["maximum"] <= tolerance[key] and order[key]["status"] != "FAIL" for key in order)
                  and boundary["status"] != "FAIL")
        reports[name] = {"status": "PASS" if passed else "FAIL", "absolute_error_by_grid": absolute,
                         "successive_grid_differences": successive, "convergence": order, "first_return": boundary}
        for route, series in (("analytical", exact), ("numerical", numeric[-1])):
            projected = observed(series["states"], observable)
            predictions[route][name] = {item["id"]: projected[observation_index(item, grids[-1], plan["duration"])]
                                        for item in plan["candidates"]}
    selections = {}
    selection_checks = {}
    numerical = predictions["numerical"]
    for comparison in plan["comparisons"]:
        left, right = comparison["left"], comparison["right"]
        selection = choose_observation(plan["candidates"], numerical[left], numerical[right], plan["preregistered_candidate"])
        selections[comparison["id"]] = {"left": left, "right": right, "expected": comparison["expected"], **selection}
        selection_checks[comparison["id"]] = check_selection(plan, comparison, numerical, selection)
    claims = evaluate_claims(plan, predictions)
    observation_passed = all(row["status"] == "PASS" for checks in (claims, selection_checks) for row in checks.values())
    return {"status": "PASS" if all(row["status"] == "PASS" for row in reports.values()) else "FAIL",
            "numerical_checks": reports, "observation_choices": selections,
            "selection_checks": selection_checks, "claim_predicates": claims,
            "observation_checks": "PASS" if observation_passed else "FAIL",
            "physical_model_uncertainty": plan["physical_model_uncertainty"], "observable": observable}
