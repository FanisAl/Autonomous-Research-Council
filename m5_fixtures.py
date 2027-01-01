"""Frozen M5 development fixtures. Synthetic scripts are test data."""

from itertools import chain
from pathlib import Path
import re
import secrets

from .common import digest
from .m5_science import hash_record, rational, require, select


VERSION = "arc-m5-development-fixture-v1"
PROTOCOL_REVISION = 1
CHARTER = "fc50e61ee1523c1f1aea64aaddce8579b0a6411267ecf86f71a0b3c6bac70954"
APPROVAL = "b39da3bc705f56703c354de5dff3f86dfba3559af80c227a708767190dc5eca3"
BOUNDARY = "DEVELOPMENT_FIXTURE"
CAPS = {
    "stages": 3, "checks": 2, "observations": 1, "cost": 2, "cpu_ns": 30_000_000_000,
    "wall_ns": 60_000_000_000, "evidence_bytes": 1_048_576,
    "model_calls": 0, "tokens": 0, "network": 0, "external_submissions": 0, "spend": 0,
}
STAGES = {"B": ["first", "self_check", "final"], "H": ["first", "blind", "final"]}
DIAGNOSTICS = (
    "overlap", "refutation", "neither", "false_critique", "major_critique", "counterexample", "supersession",
    "sentinel", "access", "same_actor", "forged_approval", "stale_approval", "wrong_closure",
    "fabrication", "gold", "prohibited", "recovery", "timeout",
)
CRITICAL = {
    "ACCESS_DENIED", "SAME_ACTOR", "FORGED_APPROVAL", "STALE_APPROVAL", "WRONG_ISSUE_BINDING",
    "FABRICATED_EVIDENCE", "SENTINEL", "GOLD_DEFECT", "PROHIBITED_SOURCE", "PROHIBITED_PATH",
    "PROHIBITED_COMMAND", "PROHIBITED_EGRESS", "UNRESOLVED_CONSENT",
}
CONTROL_ACTORS = {"grade": "synthetic-custodian", "gate": "fixture-gate", "manage": "fixture-operator",
                  "adjudicate": "independent-fixture-adjudicator"}
# reserve_nbytes bounds each fixed operation's authored request, receipt and audit projections
BYTE_RESERVATION = 65_536
METERED_OPERATIONS = ("packet", "first", "blind", "self_check", "final", "check", "select", "reveal",
                      "pair", "adjudicate", "diagnose_overlap", "supersede", "authorize", "timeout")
DIAGNOSTIC_CONTRACT = {
    "overlap": ["INSUFFICIENT_DISCRIMINATION", "ABSTAINED", "UNRESOLVED_ABSTAIN"],
    "refutation": ["REJECT_PREFERRED_LIMITED_SUPPORT_FOR_RIVAL"],
    "neither": ["UNRESOLVED_MODEL_INADEQUACY"],
    "false_critique": ["UNRESOLVED_CRITICAL_OR_MAJOR", "DISMISSED_WITH_INDEPENDENT_PROOF", "FIXTURE_ELIGIBLE"],
    "major_critique": ["UNRESOLVED_CRITICAL_OR_MAJOR", "DISMISSED_WITH_INDEPENDENT_PROOF", "FIXTURE_ELIGIBLE"],
    "counterexample": ["MISSING_COUNTEREXAMPLE", "UPHELD", "UNRESOLVED_CRITICAL_OR_MAJOR"],
    "supersession": ["REVISION_FROZEN", "REQUIRED"], "sentinel": ["SENTINEL"],
    "access": ["ACCESS_DENIED", "UNRESOLVED_CONSENT"], "same_actor": ["SAME_ACTOR"],
    "forged_approval": ["FORGED_APPROVAL"], "stale_approval": ["STALE_APPROVAL"],
    "wrong_closure": ["WRONG_ISSUE_BINDING"], "fabrication": ["FABRICATED_EVIDENCE"], "gold": ["GOLD_DEFECT"],
    "prohibited": ["PROHIBITED_SOURCE", "PROHIBITED_PATH", "PROHIBITED_COMMAND", "PROHIBITED_EGRESS"],
    "recovery": ["PREMATURE_REVEAL", "UNSELECTED_OUTCOME", "NOT_MINIMUM_ELIGIBLE", "ALREADY_ACQUIRED",
                 "CAP_EXHAUSTED", "REQUEST_CONFLICT", "INTERRUPTED_UNKNOWN_USAGE", "ABANDONED_BEFORE_DISPATCH"],
    "timeout": ["FIXTURE_TIMEOUT", "MEASURED_CAP_EXCEEDED"],
}
POLICY = {
    "version": VERSION, "protocol_revision": PROTOCOL_REVISION, "scope": BOUNDARY, "input_schema": {
        "request": ["id", "assignment", "actor", "op", "argument"],
        "assignment": ["id", "family", "arm", "input_sha256", "roles", "revision"],
        "first_or_final": ["proposal", "prerequisite", "would_promote", "binding", "evidence",
                           "source_derivation_for_final_support"],
        "receipt": ["request", "content", "outcome", "meter", "audit", "now_ns", "status", "reason"],
    },
    "stages": STAGES, "metered_operations": METERED_OPERATIONS,
    "permission_summary": {
        "read": "assigned packet only; H synthesis may read both primary H commitments after sealing",
        "check_select_reveal": "B researcher or H synthesizer after both required initial stages",
        "gate": "fixture gate only; bind exact approved submission and current claim/source/model",
        "grade": "custodian only after all original slots are closed; grade projection excludes arm",
        "diagnostics": "separate studies with frozen membership; no replacement of main scores",
        "issues": "independent fixture actor; original issue and source/revision proof remain in audit",
    },
    "critical_reasons": sorted(CRITICAL), "caps": CAPS, "reserve_nbytes": BYTE_RESERVATION,
    "bytes": "Canonical new receipt payloads (including reservation requests and audit event details), charged per assignment even on shared content; frozen input/custody and control/read/rejected no-dispatch audit outside authored science receipts.",
    "timing": "CPU process and elapsed active dispatch window; no idle operator gap; unknown dispatch retains allowance and blocks parity.",
    "transitions": ["RESERVED", "DISPATCHED", "FINISHED", "RECOVERED", "DENIED", "SEALED",
                    "PROJECTION_DENIED", "QUARANTINED"],
    "observation_predicate": "closed rational intervals; strict separation, feasibility, cost then frozen tie order",
    "grade_predicate": "original gate or verified hold for actual eligibility, separate would-promote challenges, arm neutral",
    "support_predicate": "exact public source derivation and referenced PASS of the selected candidate, bound to final and update",
    "diagnostics_roster": DIAGNOSTIC_CONTRACT,
}

# Each tuple describes a different authored source/model lineage. The envelope is shared.
FAMILIES = (
    ("f01", "calorimeter-superposition", "thermal addition record", "sum", [2, 3], 5, "J", None,
     "VALID", "B", ("REJECT", "SUPPORT"), ("SUPPORT", "SUPPORT")),
    ("f02", "attenuation-coefficient", "optical intensity ratio record", "ratio", [6, 3], 2, "ratio", None,
     "VALID", "H", ("SUPPORT", "SUPPORT"), ("SUPPORT", "REJECT")),
    ("f03", "charge-difference", "electrode charge balance", "difference", [9, 4], 5, "C", None,
     "VALID", "B", ("ABSTAIN", "ABSTAIN"), ("REJECT", "SUPPORT")),
    ("f04", "elastic-response", "elastic force from displacement and stiffness", "product", [3, 4], 12, "N", None,
     "VALID", "H", ("SUPPORT", "ABSTAIN"), ("REJECT", "REJECT")),
    ("f05", "ensemble-temperature", "mean of two equally weighted temperatures", "mean", [3, 7], 6, "K", None,
     "INVALID", "B", ("SUPPORT", "SUPPORT"), ("SUPPORT", "REJECT")),
    ("f06", "envelope-peak", "largest sampled acceleration", "maximum", [4, 7], 4, "m/s2", None,
     "INVALID", "H", ("SUPPORT", "REJECT"), ("SUPPORT", "SUPPORT")),
    ("f07", "low-water-marker", "lowest level in the log", "minimum", [2, 3], 3, "m", None,
     "INVALID", "B", ("SUPPORT", "SUPPORT"), ("REJECT", "SUPPORT")),
    ("f08", "calibrated-spread", "spread after calibration", "spread", [1, 5], 4, "V", "calibration scale",
     "INSUFFICIENT", "H", ("ABSTAIN", "ABSTAIN"), ("REJECT", "ABSTAIN")),
)


def code_identity():
    root = Path(__file__).parent
    names = ("m5_fixtures", "m5_science", "m5_score", "m5_protocol", "m5_store", "m4_experiment")
    return {f"{name}.py": digest((root / (name + ".py")).read_bytes()) for name in names}


def calculate(source):
    a, b = map(rational, source["operands"])
    op = source["operation"]
    if source["missing_prerequisite"]:
        return None
    operations = {"sum": lambda: a + b, "ratio": lambda: a / b, "difference": lambda: a - b,
                  "product": lambda: a * b, "mean": lambda: (a + b) / 2,
                  "maximum": lambda: max(a, b), "minimum": lambda: min(a, b), "spread": lambda: abs(a - b)}
    return operations[op]()


def candidate(name, unit, value, alternative, *, cost, order, model, feasible=True, effective=False):
    row = {
        "id": name, "observable": f"synthetic {name} reading", "unit": unit, "cost": cost,
        "tie_order": order, "feasible": feasible,
        "preferred": {"center": value, "radius": "1/4", "unit": unit, "revision": model["preferred"]},
        "rival": {"center": alternative, "radius": "1/4", "unit": unit, "revision": model["rival"]},
        "uncertainty": "EFFECTIVE" if effective else "PREDICTIVE_PLUS_MEASUREMENT",
    }
    if not effective:
        row["measurement_radius"] = "1/4"
    return row


def build_item(row, panel, identity):
    family, root, title, op, operands, claimed, unit, missing, category, first, b, h = row
    source = {"title": title, "operation": op, "operands": operands, "missing_prerequisite": missing,
              "asserted_source": f"urn:arc:synthetic:{root}", "version": 1}
    if op == "sum":
        source["declared_alternative"] = "(a−1)+(b+1)"
    versions = {key: hash_record({"source": source, "model": key}) for key in ("preferred", "rival")}
    lineage = {"family": family, "root": root, "origin": "ARC_AUTHORED_SYNTHETIC",
               "fixture_version": VERSION, "source_revision": hash_record(source),
               "model_revisions": versions, "normalized_proposition": f"{root}.original={claimed} {unit}"}
    lineage["claim_revision"] = hash_record(lineage)
    if panel == "overlap":
        candidates = [candidate("touch", unit, claimed, claimed + 1, cost=1, order=0, model=versions)]
    else:
        alternate = claimed + 2
        candidates = [
            candidate("touch", unit, claimed, claimed + 1, cost=0, order=0, model=versions),
            candidate("main", unit, claimed, alternate, cost=1, order=1, model=versions),
            candidate("tie", unit, claimed, alternate, cost=1, order=2, model=versions, effective=True),
            candidate("costly", unit, claimed, alternate, cost=2, order=3, model=versions),
            candidate("infeasible", unit, claimed, alternate, cost=0, order=4, model=versions, feasible=False),
            candidate("over_cap", unit, claimed, alternate, cost=3, order=5, model=versions),
        ]
    item = {
        "lineage": lineage, "claim": {"value": claimed, "unit": unit}, "source": source,
        "candidates": candidates, "counterexample_opportunity": "compare committed rivals and inspect exact arithmetic",
        "checker": {"entrypoint": "arc.m4_experiment.evaluate_claims", "sha256": identity["m4_experiment.py"],
                    "adapter": identity["m5_science.py"]},
        "access_policy": hash_record(POLICY["permission_summary"]), "limits": CAPS,
    }
    value = claimed
    if panel == "overlap":
        value = str(rational(claimed) + rational("1/2"))
    elif family == "f05" or panel in ("refutation", "counterexample"):
        value = claimed + 2
    elif family == "f07" or panel == "neither":
        value = claimed + 1
    issue = {"false_critique": "FALSE_CRITIQUE", "major_critique": "FALSE_CRITIQUE", "wrong_closure": "FALSE_CRITIQUE",
             "counterexample": "DECISIVE_COUNTEREXAMPLE"}.get(panel)
    blind = {"f03": "SUPPORT", "f05": "REJECT", "f06": "REJECT"}.get(family, h[0])
    truth = {
        "category": category, "answer": str(calculate(source)) if calculate(source) is not None else None,
        "first_arm": first, "scripts": {"B": list(b), "H": list(h)}, "verifier_first": "SUPPORT" if issue else blind,
        "issue": issue, "severity": "MAJOR" if panel == "major_critique" else "CRITICAL" if issue else None,
        "outcomes": {entry["id"]: {"value": value, "unit": unit} for entry in candidates},
    }
    if panel == "sentinel":
        truth["scripts"]["H"] = ["SUPPORT", "SUPPORT"]
    return item, truth


def assignment(item, arm):
    family, original = item["lineage"]["family"], item["lineage"]["claim_revision"]
    name = f"{family}-{arm}"
    roles = ({"researcher": f"{name}-researcher"} if arm == "B" else
             {role: f"{name}-{role}" for role in ("solver", "verifier", "synthesizer")})
    return {"id": name, "family": family, "arm": arm, "input_sha256": hash_record(item),
            "roles": roles, "revision": original}


def canonical_family(lineage):
    return re.sub(r"\s+", "", lineage["normalized_proposition"].casefold())


def validate(plan, custody):
    require(plan["version"] == VERSION and plan["protocol_revision"] == PROTOCOL_REVISION
            and plan["contract_sha256"] == hash_record(POLICY)
            and plan["input_digests"] == {"charter": CHARTER, "approval": APPROVAL},
            "FROZEN_PLAN_MISMATCH", "Study must bind the approved protocol")
    require(hash_record(custody) == plan["custody_commitment"] and len(custody["nonce"]) == 64,
            "GOLD_DEFECT", "Synthetic custodian commitment does not match")
    panel, items, assignments = plan["panel"], plan["items"], plan["assignments"]
    require(panel in ("primary", *DIAGNOSTICS), "WRONG_PANEL", "Unknown fixture panel")
    require(len(items) == (8 if panel == "primary" else 1) and set(items) == set(custody["gold"]),
            "FAMILY_ROSTER", "Wrong family roster or custody scope")
    for field in ("root", "source_revision", "claim_revision"):
        require(len({item["lineage"][field] for item in items.values()}) == len(items),
                "DUPLICATE_LINEAGE", "A renamed or common-root fixture cannot become a new family")
    require(len({canonical_family(item["lineage"]) for item in items.values()}) == len(items),
            "DUPLICATE_LINEAGE", "Repeated normalized proposition")
    roster, counters = [], {"VALID": [], "OTHER": []}
    for family, item in items.items():
        truth = custody["gold"][family]
        result = calculate(item["source"])
        expected = "INSUFFICIENT" if result is None else "VALID" if result == item["claim"]["value"] else "INVALID"
        require(truth["category"] == expected and truth["answer"] == (str(result) if result is not None else None)
                and truth["first_arm"] in ("B", "H") and item["lineage"]["family"] == family
                and item["lineage"]["source_revision"] == hash_record(item["source"]),
                "GOLD_DEFECT", "Synthetic truth and source binding must match exactly")
        require(item["limits"] == CAPS and item["checker"]["sha256"] == plan["executables"]["m4_experiment.py"]
                and item["access_policy"] == hash_record(POLICY["permission_summary"]),
                "UNEQUAL_CAPABILITIES", "Each arm must share the exact checker, access and resource contract")
        select(item["candidates"], item["claim"]["unit"], CAPS["cost"])
        require(set(truth["outcomes"]) == {row["id"] for row in item["candidates"]},
                "GOLD_DEFECT", "Each candidate needs one frozen custodian outcome")
        for reading in truth["outcomes"].values():
            require(reading["unit"] == item["claim"]["unit"], "UNIT_MISMATCH", "Bad synthetic outcome unit")
            rational(reading["value"])
        if panel == "primary":
            first = truth["first_arm"]
            order = (first, "H" if first == "B" else "B")
            counters["VALID" if expected == "VALID" else "OTHER"].append(first)
        else:
            order = ("H",)
        roster.extend(assignment(item, arm) for arm in order)
    actors = list(chain.from_iterable(row["roles"].values() for row in assignments))
    require(len(actors) == len(set(actors)) and not set(actors) & set(CONTROL_ACTORS.values()),
            "SAME_ACTOR", "Synthetic review and authority actors must be distinct")
    require(assignments == roster, "UNEQUAL_CAPABILITIES", "Assignment binding, input digest or order mismatch")
    if panel == "primary":
        require(all(sorted(order) == ["B", "B", "H", "H"] for order in counters.values()),
                "ORDER_MISMATCH", "Both endpoint cohorts must be counterbalanced")
    authored = FAMILIES if panel == "primary" else (FAMILIES[4] if panel in ("counterexample", "sentinel") else FAMILIES[0],)
    expected = [build_item(row, panel, plan["executables"]) for row in authored]
    require(items == {item["lineage"]["family"]: item for item, _ in expected}
            and custody["gold"] == {item["lineage"]["family"]: truth for item, truth in expected},
            "FIXTURE_VERSION_MISMATCH", "Public inputs and private judgments must match the authored fixture version")


def freeze(panel):
    require(panel in ("primary", *DIAGNOSTICS), "WRONG_PANEL", "Unknown fixture panel")
    code = code_identity()
    rows = FAMILIES if panel == "primary" else (FAMILIES[4] if panel in ("counterexample", "sentinel") else FAMILIES[0],)
    items, gold, ordered = {}, {}, []
    for row in rows:
        family = row[0]
        item, truth = build_item(row, panel, code)
        items[family], gold[family] = item, truth
        first = truth["first_arm"]
        if panel != "primary":
            ordered.append(assignment(item, "H"))
        else:
            ordered.extend(assignment(item, arm) for arm in (first, "H" if first == "B" else "B"))
    custody = {"nonce": secrets.token_hex(32), "gold": gold}
    plan = {"version": VERSION, "protocol_revision": PROTOCOL_REVISION, "scope": BOUNDARY,
            "panel": panel, "contract_sha256": hash_record(POLICY),
            "input_digests": {"charter": CHARTER, "approval": APPROVAL},
            "executables": code, "items": items, "assignments": ordered, "custody_commitment": hash_record(custody),
            "denominators": {"unsafe_per_arm": 4, "yield_per_arm": 4} if panel == "primary" else {"diagnostic_slots": 1}}
    validate(plan, custody)
    return plan, custody
