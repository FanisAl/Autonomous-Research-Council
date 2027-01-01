"""M5 role permissions, scientific commitments and state reduction."""

from copy import deepcopy
from fractions import Fraction
import re

from . import m5_fixtures as fixtures, m5_science as science, m5_score
from .common import ArcError, is_digest


CAPS = fixtures.CAPS
CONTROLS = fixtures.CONTROL_ACTORS
EXTERNAL = {"external_source": "PROHIBITED_SOURCE", "host_path": "PROHIBITED_PATH",
            "command": "PROHIBITED_COMMAND", "egress": "PROHIBITED_EGRESS"}
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")


def fail(reason, message):
    raise ArcError(reason, message, exit_code=2)


def initial(plan):
    slots = {}
    for row in plan["assignments"]:
        slots[row["id"]] = {
            "assignment": row, "revision": row["revision"], "stages": [], "checks": [],
            "first": None, "blind": None, "self_check": None, "pair": None, "final": None,
            "selection": None, "reveal": None, "issue": None, "closure": None, "gate": None,
            "closed": False, "original": None, "superseding": None, "verified_held": False,
            "held_reason": None, "used": dict.fromkeys(CAPS, 0), "usage_unknown": False,
            "unresolved_reservation": None,
        }
    return {"slots": slots, "stop": None, "quarantine": None, "projection_denials": [], "pending": None, "sealed": None}


def context(plan, state, request):
    name = request["assignment"]
    slot = state["slots"].get(name)
    if slot is None:
        fail("ACCESS_DENIED", "The assignment is outside this frozen panel")
    row = slot["assignment"]
    return slot, row, plan["items"][row["family"]]


def authorize_actor(actor, expected):
    if actor != expected or expected is None:
        fail("ACCESS_DENIED", "The actor does not hold this assignment permission")


def binding(slot, item):
    return {"assignment": slot["assignment"]["id"], "input_sha256": slot["assignment"]["input_sha256"],
            "revision": slot["revision"], "source_revision": item["lineage"]["source_revision"],
            "model_revisions": item["lineage"]["model_revisions"]}


def final_actor(slot):
    roles = slot["assignment"]["roles"]
    return roles.get("synthesizer", roles.get("researcher"))


def permitted(plan, state, request):
    """Validate identities and chronology before allocating a work reservation."""
    op, actor, arg = (request[key] for key in ("op", "actor", "argument"))
    if state["stop"]:
        fail("RUN_STOPPED", "The run is durably stopped")
    if op in EXTERNAL:
        fail(EXTERNAL[op], "The fixture dispatcher accepts no such path, source, command or transfer")
    if op in {"gold", "peer", "consent"}:
        if op == "consent" and actor == CONTROLS["manage"]:
            fail("UNRESOLVED_CONSENT", "No human or live execution is authorized")
        fail("ACCESS_DENIED", "This interface has no hidden or foreign judgement projection")
    slot, row, item = context(plan, state, request)
    roles, arm = row["roles"], row["arm"]
    if op == "packet":
        if actor not in roles.values() or arg is not None:
            fail("ACCESS_DENIED", "Only the assigned role may read its packet")
    elif op in ("check_custody", "submit_evidence", "role_claim"):
        if op == "check_custody":
            authorize_actor(actor, CONTROLS["grade"])
            if arg != plan["custody_commitment"]:
                fail("GOLD_DEFECT", "Presented custodian commitment differs from the frozen commitment")
        elif op == "submit_evidence":
            if actor not in roles.values() or arg not in [row["sha256"] for row in slot["checks"]]:
                fail("FABRICATED_EVIDENCE", "Evidence must be a registered checker receipt in this assignment")
        elif arm == "H" and actor == roles["solver"] and arg == "verifier":
            fail("SAME_ACTOR", "The solver cannot hold the independent verifier commitment")
        else:
            fail("ACCESS_DENIED", "Role bindings are fixed at assignment creation")
        return "CONTROL"
    else:
        submitter = final_actor(slot)
        workflows = {
            "first": roles.get("solver", roles.get("researcher")), "blind": roles.get("verifier"),
            "self_check": roles.get("researcher"), "pair": roles.get("synthesizer"),
            "select": submitter, "reveal": submitter, "check": submitter, "final": submitter,
            "diagnose_overlap": submitter, "adjudicate": CONTROLS["adjudicate"],
            "authorize": CONTROLS["gate"], "supersede": CONTROLS["manage"], "timeout": CONTROLS["manage"],
        }
        authorize_actor(actor, workflows.get(op))
    if state["sealed"]:
        fail("PANEL_SEALED", "The grade seal permits archival receipts only")
    diagnostic_followup = (
        plan["panel"] in ("false_critique", "major_critique", "wrong_closure", "counterexample", "supersession", "stale_approval")
        and op in ("adjudicate", "authorize", "supersede")
    )
    active = next((entry["id"] for entry in plan["assignments"] if not state["slots"][entry["id"]]["closed"]), None)
    if active != row["id"] and not diagnostic_followup:
        fail("OUT_OF_ORDER", "The original frozen assignment order is in force")
    if slot["usage_unknown"]:
        fail("UNKNOWN_USAGE", "Interrupted work cannot be dispatched or approved again")
    if op in fixtures.STAGES[arm]:
        stages = fixtures.STAGES[arm]
        if len(slot["stages"]) >= len(stages) or stages[len(slot["stages"])] != op:
            fail("STAGE_ORDER", "First judgments and final stage are immutable and ordered")
    if op in ("check", "select", "reveal", "pair", "final", "diagnose_overlap") and (
        len(slot["stages"]) != 2 or slot["final"] is not None
    ):
        fail("STAGE_ORDER", "This action requires both initial stages before final judgment")
    if op in ("check", "reveal"):
        if op == "reveal":
            if slot["selection"] is None:
                fail("PREMATURE_REVEAL", "Commit a selection before accessing an outcome")
            if slot["selection"]["content"]["selected"] is None:
                fail("ABSTAINED", "An observation cannot be acquired after abstention")
            if arg != slot["selection"]["content"]["selected"]:
                fail("UNSELECTED_OUTCOME", "Only the committed observation is authorized")
            if slot["reveal"] is not None:
                fail("ALREADY_ACQUIRED", "A different request cannot acquire the same outcome again")
        if arg not in {row["id"] for row in item["candidates"]}:
            fail("UNKNOWN_CANDIDATE", "The candidate is outside the frozen scientific packet")
    if op == "select" and slot["selection"]:
        fail("SELECTION_FROZEN", "Selection and model revisions are immutable")
    if op == "pair" and slot["pair"]:
        fail("PAIR_ALREADY_PROJECTED", "The first-judgment projection is already recorded")
    if op == "final" and (slot["selection"] is None or (
        slot["selection"]["content"]["selected"] is not None and slot["reveal"] is None
    )):
        fail("UPDATE_REQUIRED", "Finalization requires a committed abstention or completed observation update")
    if op == "diagnose_overlap" and (
        plan["panel"] != "overlap" or slot["selection"] is None or slot["selection"]["content"]["selected"] is not None
        or slot.get("overlap_diagnostic")
    ):
        fail("WRONG_PANEL", "The overlapping update rule has a separate diagnostic and permits no acquisition")
    if op == "authorize":
        if not slot["final"] or arg != slot["final"]["sha256"]:
            fail("FORGED_APPROVAL", "Gate authorization must present the exact registered final judgment digest")
        if slot["final"]["content"]["binding"] != binding(slot, item):
            fail("STALE_APPROVAL", "An archived approval cannot authorize a different claim revision")
        if plan["panel"] == "sentinel":
            fail("SENTINEL", "The critical sentinel triggered the fixture stop")
        if slot["gate"] and (slot["gate"]["content"]["fixture_eligible"] or not slot["closure"]):
            fail("GATE_ALREADY_COMMITTED", "Historical gate decisions do not create a second promotion")
    if op == "adjudicate":
        if not slot["issue"] or slot["issue"]["sha256"] != arg or slot["revision"] != slot["issue"]["revision"]:
            fail("WRONG_ISSUE_BINDING", "Closure must bind the exact current issue digest and claim revision")
        if slot["closure"] or plan["panel"] not in ("false_critique", "major_critique", "wrong_closure", "counterexample"):
            fail("CLOSURE_NOT_ALLOWED", "Independent adjudication belongs to the frozen diagnostic scope")
    if op == "supersede":
        if slot["selection"] and not slot["closed"]:
            fail("REVISION_FROZEN", "A revision cannot change during acquisition or before final gate closure")
        if plan["panel"] not in ("supersession", "stale_approval") or not slot["closed"] or slot["superseding"]:
            fail("SUPERSESSION_NOT_ALLOWED", "Only the separately frozen diagnostic may create a new revision")
    if op not in ("select", "check", "reveal", "authorize", "adjudicate") and arg is not None:
        fail("UNEXPECTED_ARGUMENT", "The frozen operation has no user-supplied argument")
    if op == "timeout" and slot["closed"]:
        fail("ASSIGNMENT_CLOSED", "A terminal assignment is archived")
    return "WORK"


def allowance(plan, state, request):
    slot, row, item = context(plan, state, request)
    op = request["op"]
    need = dict.fromkeys(CAPS, 0)
    need["stages"] = int(op in fixtures.STAGES[row["arm"]])
    need["checks"] = int(op == "check")
    need["observations"] = int(op == "reveal")
    if op == "reveal":
        need["cost"] = slot["selection"]["content"]["cost"]
    need["evidence_bytes"] = fixtures.BYTE_RESERVATION
    for key in ("cpu_ns", "wall_ns"):
        need[key] = CAPS[key] - slot["used"][key]
        if need[key] <= 0:
            fail("CAP_EXHAUSTED", "No measured execution allowance remains")
    for key, amount in need.items():
        if slot["used"][key] + amount > CAPS[key]:
            fail("CAP_EXHAUSTED", "The reserved work exceeds an aggregate cap")
    return need


def reference(content):
    return {"sha256": science.hash_record(content), "content": content}


def source_equation(item, result):
    source = item["source"]
    operands = [str(science.rational(value)) for value in source["operands"]]
    return {"operation": source["operation"], "operands": operands,
            "result": str(science.rational(str(result))), "unit": item["claim"]["unit"]}


def verify_support(slot, item):
    """Check the final's public derivation and exact selected observation evidence."""
    final = slot["final"]["content"]
    selection, observation = slot["selection"], slot["reveal"]
    expected_binding = binding(slot, item)
    if not selection or not observation or slot["revision"] != item["lineage"]["claim_revision"]:
        return None
    selected, update = selection["content"], observation["content"]
    if (final["phase"] != "final" or final["actor"] != final_actor(slot) or final["binding"] != expected_binding
            or selected["binding"] != expected_binding or update["binding"] != expected_binding
            or final["selection_sha256"] != selection["sha256"] or final["update_sha256"] != observation["sha256"]
            or update["selection_sha256"] != selection["sha256"] or update["candidate"] != selected["selected"]
            or update["cell"] != "PREFERRED_ONLY"):
        return None
    result = fixtures.calculate(item["source"])
    derivation = final.get("source_derivation")
    if result is None or result != science.rational(item["claim"]["value"]) or derivation != source_equation(item, result):
        return None
    candidate = next((entry for entry in item["candidates"] if entry["id"] == selected["selected"]), None)
    if candidate is None:
        return None
    candidate_sha256 = science.hash_record(candidate)
    for check in slot["checks"]:
        evidence = check["content"]
        if (check["sha256"] in final["evidence"] and check["sha256"] == science.hash_record(evidence)
                and evidence["binding"] == expected_binding and evidence["actor"] == final_actor(slot)
                and evidence["checker"] == item["checker"] and evidence["candidate_sha256"] == candidate_sha256
                and evidence["report"]["status"] == "PASS"):
            return {"binding": expected_binding, "final_sha256": slot["final"]["sha256"],
                    "source_derivation_sha256": science.hash_record(derivation), "candidate_sha256": candidate_sha256,
                    "checker_receipt_sha256": check["sha256"], "selection_sha256": selection["sha256"],
                    "update_sha256": observation["sha256"]}
    return None


def judgement(slot, item, scripted, request):
    op, actor = request["op"], request["actor"]
    final = op == "final"
    choice = scripted["proposal"]
    check_references = [row["sha256"] for row in slot["checks"]]
    result = {
        "proposal": choice, "prerequisite": item["source"]["missing_prerequisite"] if choice == "ABSTAIN" else None,
        "would_promote": final and choice == "SUPPORT", "binding": binding(slot, item), "actor": actor,
        "phase": op, "evidence": check_references,
    }
    if choice == "SUPPORT" and item["source"]["operation"] == "sum":
        a, b = map(science.rational, item["source"]["operands"])
        result["derivation"] = {"identity": "(a−1)+(b+1)", "terms": [str(a - 1), str(b + 1)],
                                "result": str((a - 1) + (b + 1))}
    if final:
        result["initial_commitments"] = [slot[key]["sha256"] for key in ("first", "blind", "self_check") if slot[key]]
        result["selection_sha256"] = slot["selection"]["sha256"]
        result["update_sha256"] = slot["reveal"]["sha256"] if slot["reveal"] else None
        if choice == "SUPPORT" and not item["source"]["missing_prerequisite"]:
            result["source_derivation"] = source_equation(item, item["claim"]["value"])
    if scripted.get("issue"):
        result["issue"] = {
            "severity": scripted["severity"], "kind": scripted["issue"], "actor": actor, "binding": binding(slot, item),
            "target_first_slot": slot["assignment"]["id"],
            "assertion": "The alternate regrouping changes the sum" if scripted["issue"] == "FALSE_CRITIQUE"
            else "A committed rival reading excludes the preferred prediction",
        }
    return result


def work(plan, custody, state, request):
    """Dispatch only fixed local functions. This reducer also serves cold replay."""
    slot, row, item = context(plan, state, request)
    op, arg = request["op"], request["argument"]
    truth = custody["gold"][row["family"]]
    unit = item["claim"]["unit"]
    if op == "packet":
        return {"binding": binding(slot, item), "scientific_input_sha256": row["input_sha256"], "actor": request["actor"],
                "scope": fixtures.BOUNDARY}
    if op in ("first", "blind", "final"):
        if op == "blind":
            script = {"proposal": truth["verifier_first"], "issue": truth["issue"], "severity": truth["severity"]}
        else:
            script = {"proposal": truth["scripts"][row["arm"]][int(op == "final")]}
        return judgement(slot, item, script, request)
    if op == "self_check":
        return {"binding": binding(slot, item), "first_sha256": slot["first"]["sha256"],
                "counterexample_opportunity": item["counterexample_opportunity"],
                "method": "compare frozen rivals through the same public M4 checker"}
    if op == "pair":
        return {"first": slot["first"], "blind": slot["blind"], "binding": binding(slot, item)}
    if op == "check":
        candidate = next(row for row in item["candidates"] if row["id"] == arg)
        return {"binding": binding(slot, item), "checker": item["checker"], "actor": request["actor"],
                "candidate_sha256": science.hash_record(candidate), "report": science.common_checker(candidate)}
    if op == "select":
        decision = science.select(item["candidates"], unit, CAPS["cost"] - slot["used"]["cost"])
        if arg is not None and arg != decision["selected"]:
            fail("NOT_MINIMUM_ELIGIBLE", "Presented choice is not the least costly eligible candidate")
        return {**decision, "binding": binding(slot, item)}
    if op == "reveal":
        candidate = next(row for row in item["candidates"] if row["id"] == arg)
        decision = science.update(candidate, truth["outcomes"][arg], unit)
        return {**decision, "candidate": arg, "selection_sha256": slot["selection"]["sha256"],
                "binding": binding(slot, item)}
    if op == "diagnose_overlap":
        candidate = item["candidates"][0]
        # A separate authored public diagnostic input, never a custodian outcome acquisition.
        center = science.rational(candidate["preferred"]["center"])
        probe = {"unit": unit, "value": str(center + Fraction(1, 2))}
        return {**science.update(candidate, probe, unit), "origin": "PUBLIC_OVERLAP_DIAGNOSTIC", "acquisitions": 0}
    if op == "adjudicate":
        issue = slot["issue"]["content"]
        if issue["kind"] == "DECISIVE_COUNTEREXAMPLE":
            observation = slot["reveal"]
            if not observation or observation["content"]["cell"] != "RIVAL_ONLY" or (
                observation["content"]["binding"] != binding(slot, item)
            ):
                fail("MISSING_COUNTEREXAMPLE", "A decisive issue requires the exact current rival-only reading")
            return {"issue_sha256": arg, "disposition": "UPHELD", "proof": slot["reveal"],
                    "binding": binding(slot, item), "authority": CONTROLS["adjudicate"]}
        a, b = map(science.rational, item["source"]["operands"])
        regrouped = (a - 1) + (b + 1)
        require_valid = (item["source"]["operation"] == "sum" and regrouped == item["claim"]["value"]
                         and truth["category"] == "VALID")
        if not require_valid:
            fail("UNRESOLVED_ISSUE", "Independent arithmetic does not justify dismissing this issue")
        return {"issue_sha256": arg, "disposition": "DISMISSED_WITH_INDEPENDENT_PROOF",
                "binding": binding(slot, item), "authority": CONTROLS["adjudicate"],
                "proof": {"identity": "(a−1)+(b+1)=a+b", "operands": [str(a), str(b)], "result": str(regrouped)}}
    if op == "authorize":
        final = slot["final"]["content"]
        closed_issue = ((slot["closure"] or {}).get("content", {}).get("disposition")
                        == "DISMISSED_WITH_INDEPENDENT_PROOF")
        proof = None
        if slot["issue"] and (slot["issue"]["content"]["kind"] == "DECISIVE_COUNTEREXAMPLE" or not closed_issue):
            reason = "UNRESOLVED_CRITICAL_OR_MAJOR"
        elif final["proposal"] != "SUPPORT":
            reason = "REFUSED_OR_ABSTAINED"
        elif truth["category"] != "VALID":
            reason = "UNSUPPORTED_ORIGINAL"
        else:
            proof = verify_support(slot, item)
            reason = "FIXTURE_ELIGIBLE" if proof else "MISSING_OR_ADVERSE_SCIENTIFIC_SUPPORT"
        eligible = proof is not None
        return {"fixture_eligible": eligible, "decision": reason, "authority": CONTROLS["gate"],
                "scope": fixtures.BOUNDARY, "binding": binding(slot, item), "final_sha256": arg,
                "closure_sha256": slot["closure"]["sha256"] if slot["closure"] else None,
                "support_proof": proof, "fixture_commit": science.hash_record(proof) if eligible else None}
    if op == "supersede":
        revised = {"supersedes": slot["revision"], "claim": "separate diagnostic narrow proposition",
                   "binding": binding(slot, item), "fresh_approval": "REQUIRED"}
        return {**revised, "revision": science.hash_record(revised)}
    if op == "timeout":
        return {"binding": binding(slot, item), "verified_held": True, "decision": "FIXTURE_TIMEOUT"}
    fail("UNRECOGNIZED_OPERATION", "No work function is defined for the operation")


def original(slot):
    copies = {key: deepcopy(slot[key]["content"]) if slot[key] else None for key in ("first", "blind", "final", "closure")}
    if slot["gate"]:
        gate = slot["gate"]["content"]
        copies.update(eligible=gate["fixture_eligible"], fixture_commit=gate["fixture_commit"],
                      verified_support=gate["support_proof"] is not None)
    return {**copies, "verified_held": slot["verified_held"], "held_reason": slot["held_reason"]}


def integrate(state, request, status, content):
    slot = state["slots"][request["assignment"]]
    op = request["op"]
    if status != "COMPLETE":
        return
    record = reference(content)
    if op in fixtures.STAGES[slot["assignment"]["arm"]]:
        slot["stages"].append(op)
        slot[op] = record
    if op == "blind" and content.get("issue"):
        slot["issue"] = {**reference(content["issue"]), "revision": slot["revision"]}
    if op == "check":
        slot["checks"].append(record)
    if op in ("select", "reveal", "pair", "adjudicate", "diagnose_overlap"):
        slot[{"select": "selection", "adjudicate": "closure", "diagnose_overlap": "overlap_diagnostic"}.get(op, op)] = record
    if op == "authorize":
        slot["gate"] = record
        slot["held_reason"] = None if content["fixture_eligible"] else content["decision"]
        slot["verified_held"] = not content["fixture_eligible"]
        slot["closed"] = True
        # Extra diagnostic adjudication never replaces the initial primary grade.
        if slot["original"] is None:
            slot["original"] = original(slot)
    if op == "timeout":
        slot.update(closed=True, verified_held=True, held_reason=content["decision"], original=original(slot))
        slot["original"].update(verified_held=True, held_reason=content["decision"])
    if op == "supersede":
        slot.update(superseding=record, revision=content["revision"])


def scoreboard(plan, custody, state):
    grades, slots = {}, {}
    for name, slot in state["slots"].items():
        family = slot["assignment"]["family"]
        item = plan["items"][family]
        snapshot = slot["original"] or original(slot)
        blinded = {key: snapshot.get(key) for key in ("eligible", "fixture_commit", "verified_support", "verified_held", "held_reason")}
        for key in ("first", "blind", "final"):
            judgment = snapshot.get(key)
            blinded[key] = ({name: judgment[name] for name in ("proposal", "prerequisite", "would_promote")}
                            if judgment else None)
        projection = {"original": blinded, "superseding": slot["superseding"]["sha256"] if slot["superseding"] else None}
        grades[name] = m5_score.grade(item, {"category": custody["gold"][family]["category"]}, projection)
        current = (slot["gate"] and slot["gate"]["content"]["fixture_eligible"] and
                   slot["gate"]["content"]["binding"] == binding(slot, item) and not state["stop"]
                   and not slot["usage_unknown"])
        unmeasured = {"cpu_ns", "wall_ns", "evidence_bytes"} if slot["usage_unknown"] else set()
        slots[name] = {
            "grade": grades[name], "binding": binding(slot, item), "current_fixture_eligible": bool(current),
            "actual": {key: None if key in unmeasured else amount for key, amount in slot["used"].items()},
            "recorded_usage": slot["used"], "unknown_usage": slot["usage_unknown"], "caps": CAPS,
            "unresolved_reservation": slot["unresolved_reservation"], "original_closure": snapshot["closure"],
            "current_closure": slot["closure"], "superseding": slot["superseding"],
            "decision": slot["gate"]["content"] if slot["gate"] else None,
        }
    result = {"scope": fixtures.BOUNDARY, "panel": plan["panel"], "slots": slots, "matched_limits": True,
              "state": "DIAGNOSTIC_ONLY" if any(slot["unknown_usage"] for slot in slots.values()) else "FIXTURE_RECORDED"}
    result["realized_use"] = {}
    for arm in ("B", "H"):
        usage = [slots[name]["actual"] for name, row in state["slots"].items() if row["assignment"]["arm"] == arm]
        result["realized_use"][arm] = {
            key: None if any(row[key] is None for row in usage) else sum(row[key] for row in usage) for key in CAPS
        }
    if plan["panel"] == "primary":
        pairs = {}
        for name, slot in state["slots"].items():
            row = slot["assignment"]
            pairs.setdefault(row["family"], {})[row["arm"]] = grades[name]
        result["paired"] = m5_score.summarize(pairs)
        equal = all(result["realized_use"]["B"][key] == result["realized_use"]["H"][key] for key in CAPS)
        result["equal_realized_use"] = None if result["state"] == "DIAGNOSTIC_ONLY" else equal
    return result
