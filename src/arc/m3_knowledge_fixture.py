"""One worked correction diamond exercising the generic knowledge transitions."""

from .common import ArcError
from .knowledge import Graph, key
from .m3_knowledge_evidence import FixtureScience


STEPS = ("freeze-graph", "correct-source", "adjudicate-alternative", "authority-unavailable", "counterexample")


def denied(expected, function, *args, **kwargs):
    try:
        function(*args, **kwargs)
    except ArcError as error:
        if error.reason == expected:
            return error.reason
        raise
    raise ArcError("FIXTURE_CONFLICT", f"Fixture transition was expected to deny {expected}")


def transition(state, plan, step, save, read, assessment_sha, assessment):
    science = FixtureScience(plan, assessment_sha, assessment, read)
    graph = Graph(state["knowledge"], science)
    completed = state["knowledge_steps"]
    if len(completed) >= len(STEPS) or step != STEPS[len(completed)]:
        raise ArcError("KNOWLEDGE_ORDER", "Apply the next frozen correction step")
    catalog = graph.catalogue
    ids = state["knowledge_bindings"]
    report = {"step": step, "origin": "DEVELOPMENT_FIXTURE", "assessment_sha256": assessment_sha}

    def establish(record, evidence, *, supersedes=None):
        unit = record["unit"]
        name = unit["name"]
        ids[name] = graph.unit(name, unit["statement"], unit["scope"], kind=unit["kind"], evidence=evidence,
                               ancestry=unit["ancestry"], supersedes=supersedes, fact=unit["fact"])

    def proof(path, rule):
        return save(science.justification_artifact(graph.justification_context(path), rule))

    def current(name):
        promotion = graph.commit_promotion(ids[name], catalog["sequence"], catalog["head_sha256"])
        return dict(promotion, promotion_sha256=save(promotion))

    if step == "freeze-graph":
        ids["assessment_sha256"] = assessment_sha
        establish(science.assessed, save(science.assessed))
        for label in ("Q", "S", "S-shared", "S-narrow", "U", "C", "D"):
            record = science.frozen[label]
            establish(record, key(record))
        ids["and_path"] = graph.justification(ids["C"], [ids["P"], ids["Q"]])
        ids["s_path"] = graph.justification(ids["C"], [ids["S"]])
        ids["shared_path"] = graph.justification(ids["C"], [ids["S-shared"]])
        ids["narrow_path"] = graph.justification(ids["C"], [ids["S-narrow"]])
        ids["downstream_path"] = graph.justification(ids["D"], [ids["C"]])
        ids["and_proof"] = proof(ids["and_path"], "MODEL_MINUS_ABSOLUTE_ERROR")
        report["conjunctive_approval"] = graph.re_adjudicate(ids["and_path"], ids["and_proof"])
        ids["old_downstream_proof"] = proof(ids["downstream_path"], "LOWER_BOUND")
        report["downstream_approval"] = graph.re_adjudicate(ids["downstream_path"], ids["old_downstream_proof"])
        graph.link(ids["P"], ids["C"], "CONCEPTUAL")
        graph.link(ids["C"], ids["P"], "CONCEPTUAL")
        graph.link(ids["S"], ids["C"], "SIMILARITY")
        graph.catalogue_update(catalog["authority"], 1, None, {"Q": ids["Q"]})
        report.update(promotion=current("D"), conceptual_cycle="PERMITTED",
                      inferential_cycle=denied("INFERENTIAL_CYCLE", graph.justification, ids["C"], [ids["D"]]),
                      similarity_support=denied("NON_INFERENTIAL_EVIDENCE", graph.justification, ids["C"], [ids["S"]],
                                                relation="SIMILARITY"))
    elif step == "correct-source":
        ids["old_q"] = ids["Q"]
        old_head = catalog["head_sha256"]
        corrected = science.frozen["corrected-Q"]
        establish(corrected, key(corrected), supersedes=ids["old_q"])
        report["lagging_catalogue"] = denied("CATALOGUE_STALE", current, "U")
        report["out_of_order"] = denied("CATALOGUE_ORDER", graph.catalogue_update,
                                        catalog["authority"], 3, old_head, {"Q": ids["Q"]})
        graph.catalogue_update(catalog["authority"], 2, old_head, {"Q": ids["Q"]})
        report["stale_cutoff"] = denied("STALE_IMPORT", graph.import_binding, "Q", ids["old_q"], 1, old_head)
        report["stale_revision"] = denied("STALE_IMPORT", graph.import_binding, "Q", ids["old_q"], 2,
                                          catalog["head_sha256"])
        report["fresh_import"] = graph.import_binding("Q", ids["Q"], 2, catalog["head_sha256"])
        report["affected"] = {name: graph.holds[ids[name]]["reason"] for name in ("old_q", "C", "D")}
        report["disjoint_promotion"] = current("U")
    elif step == "adjudicate-alternative":
        report["original_argument"] = denied("STALE_PREMISE", graph.re_adjudicate, ids["and_path"], ids["and_proof"])
        report["same_ancestry"] = denied("SHARED_ANCESTRY", graph.re_adjudicate, ids["shared_path"])
        report["different_scope"] = denied("SCOPE_MISMATCH", graph.re_adjudicate, ids["narrow_path"])
        report["new_approval"] = graph.re_adjudicate(ids["s_path"], proof(ids["s_path"], "LOWER_BOUND"))
        report["downstream_pending"] = denied("UNSUPPORTED_REVISION", current, "D")
        report["old_proof"] = denied("JUSTIFICATION_BINDING_MISMATCH", graph.re_adjudicate, ids["downstream_path"],
                                     ids["old_downstream_proof"])
        report["downstream_approval"] = graph.re_adjudicate(ids["downstream_path"], proof(ids["downstream_path"], "LOWER_BOUND"))
        report["downstream_after_adjudication"] = current("D")
    elif step == "authority-unavailable":
        catalog["available"] = False
        report["current_promotion"] = denied("CATALOGUE_UNAVAILABLE", current, "D")
    elif step == "counterexample":
        # A known fixture authority can attest the same head after recovery.
        catalog["available"] = True
        graph.freshness(catalog["sequence"], catalog["head_sha256"])
        report["counterexample_sha256"] = save(science.counterexample_artifact(ids["C"]))
        report["affected"] = graph.counterexample(ids["C"], report["counterexample_sha256"])
        report["positive_support_held"] = denied("DECISIVE_COUNTEREXAMPLE", graph.re_adjudicate, ids["s_path"])
        report["downstream_held"] = denied("UNSUPPORTED_REVISION", current, "D")
        report["disjoint_promotion"] = current("U")

    completed.append(step)
    report["catalogue_sequence"] = catalog["sequence"]
    return report
