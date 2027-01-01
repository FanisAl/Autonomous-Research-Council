"""Version-bound fixture knowledge, typed justifications and catalogue checks."""

from .common import ArcError, digest, encode, is_digest


def key(record):
    return digest(encode(record))


def empty(authority):
    return {"units": {}, "heads": {}, "paths": {}, "approvals": {}, "holds": {}, "defeaters": {},
            "promotions": {}, "navigation": [], "catalogue": {"authority": authority, "sequence": 0, "head_sha256": None,
                                             "available": False, "entries": {}, "updates": []}}


class Graph:
    def __init__(self, state, science=None):
        self.state = state
        self.science = science
        self.units = state["units"]
        self.heads = state["heads"]
        self.paths = state["paths"]
        self.approvals = state["approvals"]
        self.holds = state["holds"]
        self.defeaters = state["defeaters"]
        self.catalogue = state["catalogue"]

    def unit(self, name, statement, scope, *, kind, evidence, ancestry=(), supersedes=None, fact=None):
        if (kind not in {"EVIDENCE", "INFERENCE"} or not is_digest(evidence) or not name or not scope
                or not statement or (kind == "EVIDENCE" and not ancestry) or (kind == "INFERENCE" and ancestry)):
            raise ArcError("INVALID_KNOWLEDGE_UNIT", "A revision requires typed, scoped, exact evidence provenance")
        if self.heads.get(name) != supersedes:
            raise ArcError("STALE_REVISION", "The revision does not supersede the current unit")
        unit = {"name": name, "statement": statement, "scope": scope, "kind": kind, "evidence_sha256": evidence,
                "ancestry": sorted(set(ancestry)), "supersedes": supersedes, "fact": fact}
        if self.science is None:
            raise ArcError("UNREGISTERED_EVIDENCE", "A registered scientific evidence verifier is required", exit_code=2)
        prior = self.units[supersedes] if supersedes is not None else None
        self.science.verify_unit(unit, prior)
        revision = key(unit)
        self.units[revision] = unit
        if supersedes is not None:
            self.invalidate(supersedes, "CORRECTED_REVISION")
        self.heads[name] = revision
        if kind == "EVIDENCE":
            proof = {"revision": revision, "path": None, "premise_revisions": [],
                     "assessment_sha256": self.science.assessment_sha256, "proof_sha256": evidence,
                     "authority": "FIXTURE_EVIDENCE_CHECK"}
            self.approvals[revision] = dict(proof, approval_sha256=key(proof))
        return revision

    def current(self, revision):
        return revision in self.units and self.heads.get(self.units[revision]["name"]) == revision

    def justification(self, target, premises, *, relation="INFERENTIAL"):
        if relation != "INFERENTIAL":
            raise ArcError("NON_INFERENTIAL_EVIDENCE", "Only a typed inferential relation can support a claim")
        if (not self.current(target) or self.units[target]["kind"] != "INFERENCE" or not premises
                or len(set(premises)) != len(premises) or not all(map(self.current, premises))):
            raise ArcError("INVALID_JUSTIFICATION", "Each sufficient set must bind exact, current premise revisions")
        # Traverse every candidate argument, including pending alternatives.
        dependencies = set(premises)
        frontier = list(premises)
        while frontier:
            node = frontier.pop()
            if node == target:
                raise ArcError("INFERENTIAL_CYCLE", "This argument would create an inferential cycle")
            for path in self.paths.values():
                if path["target"] == node:
                    for parent in path["premises"]:
                        if parent not in dependencies:
                            dependencies.add(parent)
                            frontier.append(parent)
        path = {"kind": relation, "target": target, "premises": sorted(premises)}
        identifier = key(path)
        self.paths[identifier] = path
        return identifier

    def link(self, first, second, relation):
        if relation not in {"CONCEPTUAL", "SIMILARITY"} or first not in self.units or second not in self.units:
            raise ArcError("INVALID_NAVIGATION", "Navigation requires typed links to actual revisions")
        edge = {"from": first, "to": second, "kind": relation}
        if edge not in self.state["navigation"]:
            self.state["navigation"].append(edge)

    def ancestry(self, revision):
        # The recorded approval refers to an immutable proof, even when stale.
        approval = self.approvals.get(revision)
        if not approval:
            return set()
        if approval["path"] is None:
            return set(self.units[revision]["ancestry"])
        return set(approval["root_ancestry"])

    def eligible(self, revision):
        if self.science is None or not self.current(revision) or revision in self.holds or revision in self.defeaters:
            return False
        approval = self.approvals.get(revision)
        return (approval is not None and approval["assessment_sha256"] == self.science.assessment_sha256
                and all(map(self.eligible, approval["premise_revisions"]))
                and all(self.approvals[r]["approval_sha256"] == checksum
                        for r, checksum in approval.get("premise_approvals", {}).items()))

    def justification_context(self, path_id):
        path = self.paths.get(path_id)
        if path is None:
            raise ArcError("INVALID_JUSTIFICATION", "The argument path is not registered", exit_code=2)
        revision = path["target"]
        if not self.current(revision):
            raise ArcError("STALE_REVISION", "Adjudication cannot promote an obsolete target", exit_code=2)
        if revision in self.defeaters:
            raise ArcError("DECISIVE_COUNTEREXAMPLE", "Decisive contrary evidence holds this revision", exit_code=2)
        premises = path["premises"]
        if not all(map(self.eligible, premises)):
            raise ArcError("STALE_PREMISE", "At least one exact premise is currently unsupported", exit_code=2)
        if any(self.units[p]["scope"] != self.units[revision]["scope"] for p in premises):
            raise ArcError("SCOPE_MISMATCH", "This sufficient set does not establish the target scope", exit_code=2)
        roots = set().union(*(self.ancestry(p) for p in premises))
        blocked_roots = set(self.holds.get(revision, {}).get("ancestry", []))
        if roots & blocked_roots:
            raise ArcError("SHARED_ANCESTRY", "The alternative shares provenance with invalidated support", exit_code=2)
        return {"assessment_sha256": self.science.assessment_sha256, "revision": revision, "path": path_id,
                "premise_revisions": premises,
                "premise_approvals": {p: self.approvals[p]["approval_sha256"] for p in premises},
                "root_ancestry": sorted(roots)}

    def re_adjudicate(self, path_id, proof_sha256=None):
        context = self.justification_context(path_id)
        revision = context["revision"]
        if not is_digest(proof_sha256):
            raise ArcError("UNVERIFIED_JUSTIFICATION", "The exact path needs a registered scientific proof", exit_code=2)
        self.science.verify_justification(proof_sha256, context, self.units[revision],
                                          [self.units[p] for p in context["premise_revisions"]])
        proof = dict(context, proof_sha256=proof_sha256, authority="DETERMINISTIC_FIXTURE_ENTAILMENT")
        self.approvals[revision] = dict(proof, approval_sha256=key(proof))
        self.holds.pop(revision, None)
        return self.approvals[revision]

    def invalidate(self, revision, reason):
        affected = {revision}
        # Snapshot the previous ancestry before a promotion can change paths.
        while True:
            children = {target for target, proof in self.approvals.items()
                        if self.current(target) and affected.intersection(proof["premise_revisions"])}
            if children <= affected:
                break
            affected.update(children)
        for target in sorted(affected):
            old = set(self.holds.get(target, {}).get("ancestry", []))
            self.holds[target] = {"reason": reason if target == revision else "STALE_DEPENDENCY",
                                  "ancestry": sorted(old | self.ancestry(target))}
        return sorted(affected)

    def counterexample(self, target, evidence):
        if self.science is None or not self.current(target) or not is_digest(evidence):
            raise ArcError("INVALID_COUNTEREXAMPLE", "A counterexample must bind a current revision and exact evidence")
        self.science.verify_counterexample(evidence, target, self.units[target])
        self.defeaters[target] = evidence
        return self.invalidate(target, "DECISIVE_COUNTEREXAMPLE")

    def catalogue_update(self, authority, sequence, predecessor, changes):
        catalogue = self.catalogue
        if authority != catalogue["authority"]:
            raise ArcError("UNTRUSTED_CATALOGUE", "The catalogue authority was not frozen")
        if type(sequence) is not int or sequence != catalogue["sequence"] + 1 or predecessor != catalogue["head_sha256"]:
            raise ArcError("CATALOGUE_ORDER", "Catalogue corrections must extend the verified head without a gap")
        if not changes or any(self.heads.get(name) != new for name, new in changes.items()):
            raise ArcError("STALE_IMPORT", "A corrected entry must bind the current exact revision", exit_code=2)
        previous = {name: catalogue["entries"].get(name) for name in changes}
        if any(old is not None and self.units[changes[name]]["supersedes"] != old for name, old in previous.items()):
            raise ArcError("CATALOGUE_ORDER", "An entry correction cannot skip its predecessor")
        entry = {"authority": authority, "sequence": sequence, "previous_sha256": predecessor,
                 "previous_revisions": previous, "revisions": changes}
        catalogue["updates"].append(entry)
        catalogue["entries"].update(changes)
        catalogue.update(sequence=sequence, head_sha256=key(entry), available=True)
        return catalogue["head_sha256"]

    def freshness(self, sequence, head_sha256):
        c = self.catalogue
        if not c["available"] or c["head_sha256"] is None:
            raise ArcError("CATALOGUE_UNAVAILABLE", "Current promotion requires the catalogue authority", exit_code=2)
        if type(sequence) is not int or sequence != c["sequence"] or head_sha256 != c["head_sha256"]:
            raise ArcError("STALE_IMPORT", "The requested cutoff differs from the catalogue head", exit_code=2)
        if any(self.heads.get(name) != revision for name, revision in c["entries"].items()):
            raise ArcError("CATALOGUE_STALE", "A local correction has not reached the catalogue", exit_code=2)

    def import_binding(self, name, revision, sequence, head_sha256):
        self.freshness(sequence, head_sha256)
        if self.catalogue["entries"].get(name) != revision or not self.eligible(revision):
            raise ArcError("STALE_IMPORT", "Catalogue imports must use the active eligible revision", exit_code=2)
        return {"revision": revision, "catalogue_sequence": sequence, "catalogue_head": head_sha256}

    def promotion(self, revision, sequence, head_sha256):
        self.freshness(sequence, head_sha256)
        if not self.eligible(revision):
            raise ArcError("UNSUPPORTED_REVISION", "The exact target is not currently eligible", exit_code=2)
        approval = self.approvals[revision]
        return {"origin": "DEVELOPMENT_FIXTURE", "fixture_eligible": True, "status": "GATE_ELIGIBLE", "revision": revision,
                "assessment_sha256": approval["assessment_sha256"], "proof_sha256": approval["proof_sha256"],
                "approval_sha256": approval["approval_sha256"],
                "catalogue_sequence": sequence, "catalogue_head": head_sha256}

    def commit_promotion(self, revision, sequence, head_sha256):
        receipt = self.promotion(revision, sequence, head_sha256)
        receipt["status"] = "FIXTURE_PROMOTION_COMMITTED"
        self.state["promotions"][key(receipt)] = receipt
        return receipt
