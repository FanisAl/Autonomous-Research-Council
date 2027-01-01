"""Frozen synthetic measurements and exact rational entailment for the M3 example."""

from .common import ArcError, is_digest
from .knowledge import key
from .m3_models import rational


def unit_spec(design, name, statement, family, predicate, value, *, scope=None):
    return {"name": name, "statement": statement, "scope": scope or design["scope"],
            "kind": "EVIDENCE" if family else "INFERENCE", "ancestry": [family] if family else [],
            "fact": {"quantity": design["observable"], "predicate": predicate, "value": value}}


def frozen_records(plan):
    d = plan["knowledge_design"]
    records = {}
    rows = (
        ("Q", "Q", "Original absolute error observation", "parameter-family", "ABS_ERROR", d["baseline_error"], None),
        ("corrected-Q", "Q", "Corrected absolute error observation", "parameter-family", "ABS_ERROR", d["corrected_error"], None),
        ("S", "S", "Independent lower-bound observation", "alternate-family", "AT_LEAST", d["independent_bound"], None),
        ("S-shared", "S-shared", "Lower-bound observation with shared provenance", "parameter-family",
         "AT_LEAST", d["independent_bound"], None),
        ("S-narrow", "S-narrow", "Lower-bound observation in a narrower regime", "narrow-family",
         "AT_LEAST", d["independent_bound"], "narrow-fixture-domain"),
        ("U", "U", "Independent reference-control observation", "disjoint-family", "CONTROL", "1", None),
        ("C", "C", "Observable is strictly above the threshold", None, "GREATER_THAN", d["limit"], None),
        ("D", "D", "Observable is strictly above the weaker threshold", None, "GREATER_THAN", d["weaker_limit"], None),
    )
    plan_sha = key(plan)
    for label, name, statement, family, predicate, value, scope in rows:
        spec = unit_spec(d, name, statement, family, predicate, value, scope=scope)
        records[label] = {"record_type": "FROZEN_MEASUREMENT" if family else "FROZEN_CLAIM_OBLIGATION",
                          "origin": "DEVELOPMENT_FIXTURE", "plan_sha256": plan_sha, "label": label, "unit": spec}
    records["counterexample"] = {"record_type": "FROZEN_COUNTEREXAMPLE_OBSERVATION", "plan_sha256": plan_sha,
                                 "origin": "DEVELOPMENT_FIXTURE", "scope": d["scope"], "quantity": d["observable"],
                                 "upper_bound": d["counterexample_upper_bound"]}
    return records


class FixtureScience:
    def __init__(self, plan, assessment_sha256, assessment, read):
        self.assessment_sha256 = assessment_sha256
        self.read = read
        self.frozen = frozen_records(plan)
        d = plan["knowledge_design"]
        if (self.registered(assessment_sha256, "UNREGISTERED_EVIDENCE") != assessment
                or assessment.get("record_type") != "COMPREHENSION_ASSESSMENT"
                or assessment.get("plan_sha256") != key(plan) or assessment.get("case") != d["case"]
                or (assessment.get("status"), assessment.get("reason"), assessment.get("eligible"))
                != ("CHECKED", "SUPPORT", True)):
            raise ArcError("ASSESSMENT_BINDING_MISMATCH", "This knowledge checker needs an exact successful assessment", exit_code=2)
        value = assessment["checked_observables"][d["observable"]]
        self.assessed = {"record_type": "ASSESSED_MODEL_EVIDENCE", "origin": "DEVELOPMENT_FIXTURE",
                         "assessment_sha256": assessment_sha256, "source_sha256": assessment["source_sha256"],
                         "claim_sha256": assessment["claim_sha256"], "source_revision": assessment["source_revision"],
                         "unit": unit_spec(d, "P", "Source-grounded model reconstruction", "source-family",
                                           "MODEL_VALUE", value)}

    def registered(self, checksum, reason):
        if not is_digest(checksum):
            raise ArcError(reason, "The scientific artifact needs an exact registered digest", exit_code=2)
        try:
            record = self.read(checksum)
        except ArcError as error:
            if error.reason != "BROKEN_REFERENCE":
                raise
            raise ArcError(reason, "The scientific artifact is not registered", exit_code=2) from error
        if key(record) != checksum:
            raise ArcError("ARTIFACT_INTEGRITY", "The decoded scientific artifact does not bind its canonical bytes")
        return record

    def verify_unit(self, unit, prior):
        record = self.registered(unit["evidence_sha256"], "UNREGISTERED_EVIDENCE")
        label = "corrected-Q" if unit["name"] == "Q" and prior is not None else unit["name"]
        expected = self.assessed if label == "P" else self.frozen.get(label)
        spec = {field: value for field, value in unit.items() if field not in {"evidence_sha256", "supersedes"}}
        if (expected is None or record != expected or record.get("unit") != spec
                or (prior is not None and (label != "corrected-Q" or prior["evidence_sha256"] != key(self.frozen["Q"])))):
            raise ArcError("EVIDENCE_BINDING_MISMATCH", "The scientific evidence does not establish this exact unit", exit_code=2)

    def justification_artifact(self, context, rule):
        return {"record_type": "SCIENTIFIC_JUSTIFICATION", "origin": "DEVELOPMENT_FIXTURE",
                "rule": rule, "binding": context}

    def verify_justification(self, checksum, context, target, premises):
        record = self.registered(checksum, "UNVERIFIED_JUSTIFICATION")
        rule = record.get("rule")
        if record != self.justification_artifact(context, rule):
            raise ArcError("JUSTIFICATION_BINDING_MISMATCH", "The proof binds a different target, path, or premise approval", exit_code=2)
        conclusion = target["fact"]
        facts = [premise["fact"] for premise in premises]
        if (conclusion["predicate"] == "GREATER_THAN"
                and all(fact["quantity"] == conclusion["quantity"] for fact in facts)
                and self.entails(rule, facts, rational(conclusion["value"]))):
            return
        raise ArcError("UNSUPPORTED_INFERENCE", "The exact premises do not establish the target under the declared rule", exit_code=2)

    @staticmethod
    def entails(rule, facts, threshold):
        if rule == "MODEL_MINUS_ABSOLUTE_ERROR" and len(facts) == 2:
            premise_values = {fact["predicate"]: rational(fact["value"]) for fact in facts}
            if set(premise_values) == {"MODEL_VALUE", "ABS_ERROR"}:
                estimate, error = premise_values["MODEL_VALUE"], premise_values["ABS_ERROR"]
                return error >= 0 and estimate - error > threshold
        if rule == "LOWER_BOUND" and len(facts) == 1:
            fact = facts[0]
            bound = rational(fact["value"])
            return ((fact["predicate"] == "AT_LEAST" and bound > threshold)
                    or (fact["predicate"] == "GREATER_THAN" and bound >= threshold))
        return False

    def counterexample_artifact(self, target):
        return {"record_type": "SCIENTIFIC_COUNTEREXAMPLE", "assessment_sha256": self.assessment_sha256,
                "revision": target, "observation_sha256": key(self.frozen["counterexample"])}

    def verify_counterexample(self, checksum, target_revision, target):
        record = self.registered(checksum, "UNREGISTERED_EVIDENCE")
        if record != self.counterexample_artifact(target_revision):
            raise ArcError("EVIDENCE_BINDING_MISMATCH", "The counterexample does not bind the exact target", exit_code=2)
        observed = self.registered(record["observation_sha256"], "UNREGISTERED_EVIDENCE")
        claim = target["fact"]
        if (observed != self.frozen["counterexample"] or observed["scope"] != target["scope"]
                or observed["quantity"] != claim["quantity"] or claim["predicate"] != "GREATER_THAN"
                or rational(observed["upper_bound"]) > rational(claim["value"])):
            raise ArcError("INCONCLUSIVE_COUNTEREXAMPLE", "The observation does not contradict the target claim", exit_code=2)
