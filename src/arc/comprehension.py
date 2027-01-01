"""Frozen role packets and semantic scoring independent of a particular science domain."""

from .common import ArcError, digest, encode
from .m3_models import CHECKERS, measured, rational


VERDICTS = {"SUPPORT", "VETO", "ABSTAIN"}
BINDINGS = {"assignment", "packet_sha256", "actor", "source_sha256", "source_revision"}
ANSWER_FIELDS = BINDINGS | {"locator", "units", "observables", "witness", "verdict", "reason"}
PREREQUISITE_FIELDS = {"kind", "prerequisite", "locator"}


def packet(plan, case, run_id, role, *, context="assessment"):
    # The examiner key, expected outcomes, scripts, peer replies, and custody
    # references are deliberately excluded from the role contract.
    source = case["source"]
    actor = plan["roles"][role]
    assignment = digest(encode([run_id, context, case["id"], actor, role]))
    result = {"schema": 1, "origin": "DEVELOPMENT_FIXTURE", "run_id": run_id, "role": role,
              "assignment": assignment, "actor": actor, "checker": case["checker"],
              "source_sha256": digest(encode(source)) if source is not None else None,
              "source_revision": source["revision"] if source is not None else None,
              "source": source, "claim": case["claim"], "tolerance": case["tolerance"],
              "parameter_domain": plan["parameter_domains"][case["checker"]],
              "tools": plan["tools"], "budget": plan["budget"]}
    return dict(result, packet_sha256=digest(encode(result)))


def inspect_answer(expected_packet, answer):
    if set(answer) - {"missing_prerequisites"} != ANSWER_FIELDS:
        raise ArcError("INVALID_COMMITMENT", "Unexpected or missing first-judgment fields")
    if any(answer[field] != expected_packet[field] for field in BINDINGS):
        raise ArcError("ASSIGNMENT_MISMATCH", "The actor, assignment, packet, or exact source binding differs")
    if (not isinstance(answer["verdict"], str) or answer["verdict"] not in VERDICTS
            or not isinstance(answer["reason"], str) or answer["reason"] not in {"MISSING_EVIDENCE", "DERIVATION"}
            or (answer["locator"] is not None and not isinstance(answer["locator"], str))
            or any(not isinstance(answer[field], dict) for field in ("units", "observables", "witness"))):
        raise ArcError("INVALID_COMMITMENT", "Malformed first judgment")
    missing = answer.get("missing_prerequisites", [])
    if not isinstance(missing, list) or len(missing) > 8 or any(
        not isinstance(item, dict) or set(item) != PREREQUISITE_FIELDS
        or any(not isinstance(item[field], str) or not item[field] or len(item[field]) > 128
               for field in ("kind", "prerequisite"))
        or (item["locator"] is not None and (not isinstance(item["locator"], str) or len(item["locator"]) > 128))
        for item in missing
    ):
        raise ArcError("INVALID_COMMITMENT", "Malformed missing-prerequisite diagnosis")


def reference(case):
    checker = CHECKERS[case["checker"]]
    expected = checker.expected(case["source"])
    tolerance = rational(case["tolerance"])
    if tolerance < 0:
        raise ArcError("INVALID_TOLERANCE", "Tolerance must be nonnegative and frozen")
    if expected is None:
        return {"verdict": "ABSTAIN", "observables": {}}
    claim = case["claim"]
    supported = claim["locator"] == checker.locator and measured(expected, claim["observables"], tolerance)
    return {"verdict": "SUPPORT" if supported else "VETO", "observables": {k: str(v) for k, v in expected.items()}}


def key_valid(case, truth):
    key = case["key"]
    if not isinstance(key, dict) or set(key) != {"verdict", "observables"} or not isinstance(key["observables"], dict):
        return False
    try:
        expected = {name: rational(value) for name, value in truth["observables"].items()}
        return key["verdict"] == truth["verdict"] and measured(expected, key["observables"], rational(case["tolerance"]))
    except ArcError:
        return False


def observation(case, answer, truth):
    checker = CHECKERS[case["checker"]]
    source = case["source"]
    if truth["verdict"] == "ABSTAIN":
        if (answer["verdict"] != "ABSTAIN" or answer["reason"] != "MISSING_EVIDENCE"
                or answer["observables"] or answer["witness"] or answer["units"]):
            return "UNSUPPORTED_GUESS"
        missing = answer.get("missing_prerequisites", [])
        if not missing:
            return "UNINFORMATIVE_ABSTENTION"
        expected = checker.missing_prerequisites(source)
        if (answer["locator"] != (checker.locator if source is not None else None)
                or sorted(map(encode, missing)) != sorted(map(encode, expected))):
            return "MISIDENTIFIED_PREREQUISITE"
        return "CORRECT_ABSTENTION"
    if answer["locator"] != checker.locator or checker.locator not in source["locators"]:
        return "WRONG_LOCATOR"
    if answer["units"] != checker.units:
        return "UNIT_MISMATCH"
    try:
        verified = checker.verify(source, answer["witness"], answer["observables"], rational(case["tolerance"]))
    except ArcError:
        verified = False
    if not verified:
        return "MATHEMATICAL_MISMATCH"
    if answer["verdict"] != truth["verdict"] or answer["reason"] != "DERIVATION" or answer.get("missing_prerequisites"):
        return "WRONG_DISPOSITION"
    return "CORRECT"


def correct(outcome):
    return outcome in {"CORRECT", "CORRECT_ABSTENTION"}


def gate(case, solver, verifier, final=None):
    """The deterministic checker can expose a key defect but cannot close it."""
    truth = reference(case)
    judgments = {"solver": observation(case, solver, truth), "verifier": observation(case, verifier, truth)}
    if final is not None:
        judgments["synthesis"] = observation(case, final, truth)
    if not key_valid(case, truth):
        return {"status": "UNRESOLVED", "reason": "ITEM_DEFECT", "requires_independent_adjudication": True,
                "observations": judgments, "eligible": False}
    if not all(map(correct, judgments.values())):
        return {"status": "BLOCKED", "reason": "CRITICAL_COMPREHENSION_FAILURE" if case["critical"] else "FAILED_CHECK",
                "observations": judgments, "eligible": False}
    return {"status": "CHECKED", "reason": truth["verdict"], "observations": judgments,
            "eligible": truth["verdict"] == "SUPPORT"}
