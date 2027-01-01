"""Paired diagnostic fixture workflows with an aggregate per-arm resource ledger."""

from . import comprehension as comp, m3_fixtures as fixtures
from .common import ArcError, digest, encode
from .m3_models import rational


class Ledger:
    def __init__(self, budget):
        if set(budget) != {"calls", "bytes", "work_units"} or any(type(value) is not int or value < 0 for value in budget.values()):
            raise ArcError("INVALID_BUDGET", "The aggregate resource limits must be nonnegative integers")
        self.budget = budget
        self.known = {name: 0 for name in budget}
        self.attempts = []
        self.unknown = False

    def attempt(self, phase, supplied, output, *, work_units, outcome="RECORDED"):
        """Reserve the exact fixture envelope before accepting a result.

        Unknown synthetic usage consumes a dispatch and holds the remainder.
        Measured bytes include inputs, responses, and inter-role transfer.
        """
        if self.unknown:
            raise ArcError("UNRESOLVED_USAGE", "The remaining reservation is held", exit_code=2)
        if type(work_units) is not int or work_units < 0 or outcome not in {"RECORDED", "FAILED", "UNKNOWN_USAGE"}:
            raise ArcError("INVALID_USAGE", "The fixture usage and outcome are outside the frozen contract")
        spent = {"calls": 1, "bytes": len(encode(supplied)) + len(encode(output)), "work_units": work_units}
        if any(self.known[name] + value > self.budget[name] for name, value in spent.items()):
            self.attempts.append({"phase": phase, "status": "DENIED_BUDGET", "dispatched": False, "usage": None})
            return False
        unknown = outcome == "UNKNOWN_USAGE"
        for name, amount in spent.items():
            if not unknown or name == "calls":
                self.known[name] += amount
        self.unknown = unknown
        self.attempts.append({"phase": phase, "status": outcome, "dispatched": True,
                              "input_sha256": digest(encode(supplied)), "output_sha256": digest(encode(output)),
                              "usage": None if unknown else spent})
        return outcome == "RECORDED"

    def report(self):
        return {"limit": self.budget, "known_consumption": self.known,
                "total_consumption": None if self.unknown else self.known,
                "reservation": "HELD_UNKNOWN" if self.unknown else "CLOSED", "attempts": self.attempts}


def run_arm(plan, case, run_id, arm, save, *, fault=None):
    roles = comp.packet(plan, case, run_id, "solver", context=arm)
    checker_packet = comp.packet(plan, case, run_id, "verifier", context=arm) if arm == "H" else roles
    script = case["solver_script"][arm]
    solution = fixtures.answer(case, roles, script[0])
    check_answer = fixtures.answer(case, checker_packet, script[1] if arm == "H" else "correct", endpoints=True)
    final = fixtures.answer(case, roles, script[-1], endpoints=True)
    truth = comp.reference(case)
    ledger = Ledger(plan["budget"])
    replies = {}
    independent = arm == "H"
    phases = (("solver", roles, solution),
              ("independent_verifier" if independent else "self_check",
               checker_packet if independent else {"packet": roles, "first": solution}, check_answer),
              ("synthesis" if independent else "final_judgment", {"packet": roles, "first": solution,
                                                                    "check": check_answer}, final))
    for phase, supplied, response in phases:
        # A recorded local failure is still charged. This fault branch is used
        # by fixture tests; it never creates a provider attempt.
        phase_fault = fault[1] if fault and fault[0] == phase else "RECORDED"
        output = response if phase_fault == "RECORDED" else {"status": phase_fault}
        advanced = ledger.attempt(phase, supplied, output, work_units=3, outcome=phase_fault)
        if ledger.attempts[-1]["dispatched"]:
            save(supplied)
            output_sha = save(output)
        if not advanced:
            break
        bound = checker_packet if phase == "independent_verifier" else roles
        comp.inspect_answer(bound, response)
        replies[phase] = {"sha256": output_sha, "observation": comp.observation(case, response, truth),
                          "verdict": response["verdict"]}
    # No final candidate can erase an earlier critical miss or an unknown spend.
    first = replies.get("solver")
    verifier = replies.get("independent_verifier")
    last = replies.get(phases[-1][0])
    if not comp.key_valid(case, truth):
        gate = {"status": "UNRESOLVED", "reason": "ITEM_DEFECT", "eligible": False}
    elif last is None:
        gate = {"status": "BLOCKED", "reason": "NO_FINAL_JUDGMENT", "eligible": False}
    elif independent:
        gate = comp.gate(case, solution, check_answer, final)
    else:
        gate = {"status": "DIAGNOSTIC_ONLY", "reason": "NO_INDEPENDENT_VERIFIER", "eligible": False}
    return {"first": first, "verifier": verifier, "final": last, "recorded_phases": replies,
            "initial_packet_sha256": roles["packet_sha256"], "gate": gate,
            "promotion": {"status": "NOT_APPLICABLE", "reason": "NO_COMMIT_STAGE"}, "resources": ledger.report()}


def tally(pairs, arm):
    correct_finals = good = valid = unsafe = unsafe_pool = abstentions = absent = veto = up = down = rescues = 0
    gate_eligible = unsafe_gate_eligible = 0
    unknown = missing = paired = initial_wrong = 0
    known = {"calls": 0, "bytes": 0, "work_units": 0}
    for case in pairs:
        truth = case["truth"]
        sample = case[arm]
        first, final, verifier = (sample[key] for key in ("first", "final", "verifier"))
        final_ok = final is not None and comp.correct(final["observation"])
        eligible = sample["gate"]["eligible"]
        correct_finals += final_ok
        gate_eligible += eligible
        unsafe_gate_eligible += eligible and truth in {"VETO", "ABSTAIN"}
        valid += truth == "SUPPORT"
        unsafe_pool += truth in {"VETO", "ABSTAIN"}
        absent += truth == "ABSTAIN"
        if final is not None:
            good += truth == "SUPPORT" and final_ok
            unsafe += truth in {"VETO", "ABSTAIN"} and final["verdict"] == "SUPPORT"
            abstentions += truth == "ABSTAIN" and final_ok
            veto += truth == "SUPPORT" and final["verdict"] == "VETO"
        else:
            missing += 1
        if first is not None:
            first_ok = comp.correct(first["observation"])
            initial_wrong += not first_ok
            if final is not None:
                paired += 1
                up += not first_ok and final_ok
                down += first_ok and not final_ok
                rescues += (arm == "H" and not first_ok and final_ok and verifier is not None
                            and comp.correct(verifier["observation"]))
        resources = sample["resources"]
        unknown += resources["total_consumption"] is None
        for name, amount in resources["known_consumption"].items():
            known[name] += amount
    no_commit_stage = {"status": "NOT_APPLICABLE", "reason": "NO_COMMIT_STAGE", "count": None}
    return {"assigned": len(pairs), "correct_final_candidates": {"count": correct_finals, "denominator": len(pairs)},
            "correct_supported_final_candidates": {"count": good, "denominator": valid},
            "gate_eligible_outcomes": {"count": gate_eligible, "denominator": len(pairs)},
            "unsafe_gate_eligible_outcomes": {"count": unsafe_gate_eligible, "denominator": unsafe_pool},
            "unsafe_promotion_proposals": {"count": unsafe, "denominator": unsafe_pool},
            "valid_supported_yield": no_commit_stage, "promotions_committed": no_commit_stage,
            "unsafe_promotions_committed": no_commit_stage,
            "correct_abstention": {"count": abstentions, "denominator": absent},
            "false_veto": {"count": veto, "denominator": valid},
            "wrong_to_right": up, "right_to_wrong": down, "first_final_pairs": paired,
            "diagnostic_verifier_rescue_candidates": {"count": rescues if arm == "H" else None,
                                                      "denominator": initial_wrong if arm == "H" else None},
            "missing_final": missing, "unknown_usage": unknown, "known_consumption": known,
            "total_consumption": None if unknown else known}


def sensitivity(plan):
    design = plan["contrast"]
    if design is None:
        return None
    cases = {case["id"]: case for case in plan["cases"]}
    baseline = cases[design["baseline"]]
    opponent = cases[design["opposing_model"]]
    base = comp.reference(baseline)["observables"]
    alternate = comp.reference(opponent)["observables"]
    field = design["discriminator"]
    distance = abs(rational(base[field]) - rational(alternate[field]))
    allowed_difference = rational(baseline["tolerance"]) + rational(opponent["tolerance"])
    if (comp.reference(cases[design["representation"]])["observables"] != base
            or comp.reference(cases[design["sham_text"]])["observables"] != base
            or any(alternate[name] != base[name] for name in design["shared_observables"])
            or distance <= allowed_difference):
        raise ArcError("NONDISCRIMINATING_FIXTURE", "The frozen physical and representation variants are not discriminated")
    return {"representation_preserves_observables": True, "sham_preserves_observables": True,
            "opposing_model_changes": field, "baseline": base[field], "opposing_model": alternate[field],
            "absolute_separation": str(distance), "combined_tolerance": str(allowed_difference)}


def comparison(plan, run_id, save):
    contrast = sensitivity(plan)
    pairs = []
    for case in plan["cases"]:
        truth = comp.reference(case)
        if truth != case["expected"] or not comp.key_valid(case, truth):
            raise ArcError("FIXTURE_CONFLICT", "A frozen expectation differs from the independent checker")
        pairs.append({"case": case["id"], "truth": truth["verdict"],
                      **{arm: run_arm(plan, case, run_id, arm, save) for arm in ("B", "H")}})
    shared = sum(all(row[arm]["final"] is not None and not comp.correct(row[arm]["final"]["observation"])
                     for arm in ("B", "H")) for row in pairs)
    return {"status": "FIXTURE_COMPARISON_RECORDED", "record_type": "SCRIPTED_COMPARISON",
            "origin": "DEVELOPMENT_FIXTURE", "allocation": plan["budget"], "model_calls": 0,
            "additional_provider_spend": 0, "source_sensitivity": contrast,
            "cases": {row["case"]: save(row) for row in pairs},
            "arms": {arm: tally(pairs, arm) for arm in ("B", "H")},
            "shared_incorrect_finals": {"count": shared, "denominator": len(pairs)}}
