"""M4 experiment transitions in the canonical ARC study and audit journal."""

from math import exp
import sys

from . import m3_store, m4_experiment, m4_fixtures, m4_sources
from .common import ArcError, digest, encode, is_digest
from .store import open_study


def require_dependency(study, run, m3_plan, state, binding):
    current = m3_store.require_approval_at_state(study, run, m3_plan, state, **binding)
    if current["revision"] != state["knowledge_bindings"].get("D"):
        raise ArcError("KNOWLEDGE_DEPENDENCY_MISMATCH", "This fixture requires its exact designated knowledge revision", exit_code=2)
    return dict(current, role="FIXTURE_ELIGIBILITY_PREREQUISITE")


def current_dependency(study, run, m3_plan, state, experiment):
    if experiment["source_hold"] is not None:
        return {"status": "HELD", "reason": "SOURCE_REVISION_HELD", "source_hold": experiment["source_hold"]}
    registered = experiment["registered_approval"]
    binding = {key: registered[key] for key in ("revision", "promotion_sha256")}
    try:
        current = require_dependency(study, run, m3_plan, state, binding)
    except ArcError as error:
        if error.exit_code != 2:
            raise
        return {"status": "HELD", "reason": error.reason}
    if current != registered:
        return {"status": "HELD", "reason": "KNOWLEDGE_DEPENDENCY_MISMATCH"}
    return current


def freeze(study, run, m3_plan, state, request, save):
    if "experiment" in state:
        raise ArcError("EXPERIMENT_FROZEN", "The study already has its bounded experiment", exit_code=2)
    if request["charter_sha256"] != m4_fixtures.CHARTER_SHA256:
        raise ArcError("EXPERIMENT_AUTHORIZATION_REQUIRED", "Use the PI-authorized charter SHA-256", exit_code=2)
    plan = m4_fixtures.plan(request["fixture"])
    m4_sources.require_synthetic_source(plan, request["source"])
    if plan["knowledge_fixture"] != m3_plan["fixture"]:
        raise ArcError("KNOWLEDGE_DEPENDENCY_MISMATCH", "This experiment requires a compatible fixture study", exit_code=2)
    m4_experiment.validate_budget(plan)
    binding = {key: request[key] for key in ("revision", "promotion_sha256")}
    approval = require_dependency(study, run, m3_plan, state, binding)
    refs = {f"{name}_sha256": save(plan[name]) for name in ("source", "model", "assumptions")}
    approval_sha = save(approval)
    mapping = m4_sources.mapping_for(plan)
    protocol = dict(plan, **refs, m3_approval_sha256=approval_sha, literature_mapping_sha256=save(mapping))
    protocol_sha = save(protocol)
    state["experiment"] = {"protocol_sha256": protocol_sha, "registered_approval": approval,
                           "source_sha256": refs["source_sha256"], "source_hold": None, "literature_branch": mapping["status"],
                           "data_sha256": None, "result_sha256": None}
    return {"status": "EXPERIMENT_PLANNED", "origin": plan["origin"], "protocol_sha256": protocol_sha,
            **refs, "registered_approval": approval, "literature_branch": mapping["status"]}


def runtime_identity():
    samples = [exp(-index / 1024).hex() for index in range(1025)]
    return {"platform": sys.platform, "python": sys.version, "float_mantissa_bits": sys.float_info.mant_dig,
            "math_exp_sha256": digest(encode(samples))}


def trajectory_refs(index):
    return {checksum for case in index["series"].values() for route in case.values() for checksum in route.values()}


def compute(study, plan, experiment, save, previous):
    protocol_sha = experiment["protocol_sha256"]
    current_runtime = runtime_identity()
    sealed = None
    writer = save
    if previous is not None:
        data_sha = previous.get("data_sha256")
        recorded_runtime = previous.get("runtime_identity")
        if (previous.get("protocol_sha256") != protocol_sha or not is_digest(data_sha)
                or not isinstance(recorded_runtime, dict) or recorded_runtime.keys() != current_runtime.keys()):
            raise ArcError("SEMANTIC_MISMATCH", "The recorded compute receipt lacks its protocol or runtime identity")
        sealed = m3_store.read_record(study, data_sha)
        if sealed.get("protocol_sha256") != protocol_sha or sealed.get("runtime_identity") != recorded_runtime:
            raise ArcError("SEMANTIC_MISMATCH", "Frozen experiment data or runtime identity lost its protocol binding")
        for checksum in trajectory_refs(sealed):
            study.read_artifact(checksum)
        if recorded_runtime != current_runtime:
            raise ArcError("EXPERIMENT_REPLAY_ENVIRONMENT_MISMATCH", "Replay needs the recorded numerical runtime identity", exit_code=2,
                           trajectory_integrity="VERIFIED", semantic_replay="UNSUPPORTED_ENVIRONMENT",
                           numerical_equivalence="NOT_CHECKED", recorded_runtime=recorded_runtime,
                           current_runtime=current_runtime)

        def writer(record):
            return digest(encode(record))

    index = dict(m4_experiment.save_trajectories(plan, protocol_sha, writer), runtime_identity=current_runtime)
    if sealed is not None and index != sealed:
        raise ArcError("EXPERIMENT_REPLAY_MISMATCH", "Recomputed trajectory digests differ from the intact frozen trajectories",
                       trajectory_integrity="VERIFIED", semantic_replay="MISMATCH", numerical_equivalence="NOT_CHECKED")
    experiment["data_sha256"] = save(index)
    return {"status": "EXPERIMENT_DATA_FROZEN", "origin": plan["origin"], "protocol_sha256": protocol_sha,
            "data_sha256": experiment["data_sha256"], "runtime_identity": current_runtime,
            "resources": {field: index[field] for field in ("samples", "numerical_solves", "analytical_solves",
                                                             "network_calls", "model_calls", "additional_spend")}}


def apply(study, run, m3_plan, state, operation, request, save, recorded_output_sha256=None):
    previous = None
    if recorded_output_sha256 is not None and operation in {"m4:plan", "m4:compute"}:
        if not is_digest(recorded_output_sha256):
            raise ArcError("SEMANTIC_MISMATCH", "The recorded experiment output needs an exact digest")
        previous = m3_store.read_record(study, recorded_output_sha256)
    if operation == "m4:plan" and set(request) == {"fixture", "source", "charter_sha256", "revision", "promotion_sha256"}:
        if previous is not None:
            protocol_sha = previous.get("protocol_sha256")
            if not is_digest(protocol_sha):
                raise ArcError("SEMANTIC_MISMATCH", "The recorded experiment plan lacks its protocol binding")
            recorded_plan = m3_store.read_record(study, protocol_sha)
            if recorded_plan.get("schema") == 1:
                raise ArcError("M4_HISTORICAL_PROTOCOL", "Replay original M4 evidence with its preserved review package", exit_code=2,
                               semantic_replay="HISTORICAL_RUNTIME_REQUIRED")
        return freeze(study, run, m3_plan, state, request, save)
    experiment = state.get("experiment")
    if experiment is None:
        raise ArcError("EXPERIMENT_PLAN_REQUIRED", "Freeze the bounded experiment before executing a stage", exit_code=2)
    protocol_sha = experiment["protocol_sha256"]
    plan = m3_store.read_record(study, protocol_sha)
    if operation == "m4:compute" and not request:
        return compute(study, plan, experiment, save, previous)
    if operation == "m4:hold-source" and set(request) == {"source_sha256", "reason"}:
        if request["source_sha256"] != experiment["source_sha256"] or request["reason"] not in ("CORRECTED", "WITHDRAWN"):
            raise ArcError("SOURCE_MODEL_MISMATCH", "Hold the exact registered source revision with a correction disposition", exit_code=2)
        if experiment["source_hold"] is not None:
            raise ArcError("SOURCE_ALREADY_HELD", "The original source hold is sealed", exit_code=2)
        experiment["source_hold"] = dict(request)
        return {"status": "SOURCE_HELD", "origin": plan["origin"], **request}
    if operation == "m4:commit" and not request:
        if experiment["data_sha256"] is None:
            raise ArcError("EXPERIMENT_DATA_REQUIRED", "Both computation paths must be sealed before comparison", exit_code=2)
        index = m3_store.read_record(study, experiment["data_sha256"])
        analysis = m4_experiment.evaluate(plan, index, lambda checksum: m3_store.read_record(study, checksum))
        approval = current_dependency(study, run, m3_plan, state, experiment)
        if approval["status"] == "HELD":
            status, reason = "BLOCKED", approval["reason"]
        elif analysis["status"] != "PASS":
            status, reason = "UNRESOLVED", "NUMERICAL_TOLERANCE_FAILURE"
        elif analysis["observation_checks"] != "PASS":
            status, reason = "UNRESOLVED", "OBSERVATION_CHECK_FAILURE"
        else:
            status, reason = "EXPERIMENT_RESULT_COMMITTED", "SYNTHETIC_COMPUTATIONAL_AGREEMENT"
        result = {"record_type": "EXPERIMENT_RESULT_AT_COMMIT", "origin": plan["origin"], "status": status, "reason": reason,
                  "protocol_sha256": protocol_sha, "data_sha256": experiment["data_sha256"], "analysis_sha256": save(analysis),
                  "source_sha256": plan["source_sha256"], "model_sha256": plan["model_sha256"],
                  "assumptions_sha256": plan["assumptions_sha256"], "m3_approval_sha256": plan["m3_approval_sha256"],
                  "dependency_at_commit": approval, "literature_branch": experiment["literature_branch"]}
        experiment["result_sha256"] = save(result)
        return dict(result, result_sha256=experiment["result_sha256"])
    raise ArcError("UNSUPPORTED_OPERATION", "Invalid bounded experiment transition")


def report(study, session):
    run, m3_plan, state, identity, _, _ = session
    experiment = state.get("experiment")
    if experiment is None:
        return {"status": "EXPERIMENT_NOT_PLANNED", **identity}
    result_sha = experiment["result_sha256"]
    result = m3_store.read_record(study, result_sha) if result_sha else None
    dependency = current_dependency(study, run, m3_plan, state, experiment)
    if dependency["status"] == "HELD":
        current = dependency
    elif result is None:
        current = {"status": "PENDING_RESULT"}
    elif result["status"] != "EXPERIMENT_RESULT_COMMITTED":
        current = {"status": "HELD", "reason": result["reason"]}
    else:
        current = {"status": "CURRENT_SYNTHETIC_RESULT", "approval": dependency}
    return {"status": "EXPERIMENT_STATUS", **identity, "origin": m4_fixtures.ORIGIN, "literature_branch": experiment["literature_branch"],
            "protocol_sha256": experiment["protocol_sha256"], "data_sha256": experiment["data_sha256"],
            "result_sha256": result_sha, "historical_result": result, "current": current}


def status(path):
    with open_study(path) as study:
        return report(study, m3_store.inspect(study))


def evidence(path):
    """Retrieve only the explicitly bound, synthetic experiment records."""
    with open_study(path) as study:
        summary = report(study, m3_store.inspect(study))
        if summary["status"] == "EXPERIMENT_NOT_PLANNED":
            raise ArcError("EXPERIMENT_PLAN_REQUIRED", "This study has no experiment records", exit_code=2)
        protocol = m3_store.read_record(study, summary["protocol_sha256"])
        refs = {summary["protocol_sha256"], *(protocol[field] for field in (
            "source_sha256", "model_sha256", "assumptions_sha256", "m3_approval_sha256", "literature_mapping_sha256"))}
        if summary["data_sha256"] is not None:
            refs.add(summary["data_sha256"])
            raw = m3_store.read_record(study, summary["data_sha256"])
        refs.update(trajectory_refs(raw))
        if summary["result_sha256"] is not None:
            refs.update((summary["result_sha256"], summary["historical_result"]["analysis_sha256"]))
        return summary, {checksum: study.read_artifact(checksum) for checksum in sorted(refs)}
