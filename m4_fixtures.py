"""Frozen experiment plans and their allowlisted local scientific kernels."""

from . import delayed_analytic, delayed_heun
from .common import ArcError


CHARTER_SHA256 = "8dd4e0343862f6cc3e814fe5b30d6b390338f74a72371e1f9d489a72b5ecaa5c"
PROTOCOL_REVISION = "M4-REVISION-1"
PROTOCOL_SCHEMA = 2
ORIGIN = "DEVELOPMENT_FIXTURE"
DELAYED = "delayed-return"
AFFINE = "affine-motion"
NAMES = (DELAYED, AFFINE)
UNREGISTERED_SOURCE = "unregistered-literature"
SOURCES = {DELAYED: "synthetic-delayed-return-v1", AFFINE: "synthetic-affine-motion-v1"}
AUTHORIZATION = {"charter_sha256": CHARTER_SHA256, "protocol_revision": PROTOCOL_REVISION,
                 "decision": "SYNTHETIC_FIXTURE_ONLY", "scope": ORIGIN}


def experiment_case(name, beta, role):
    return {"id": name, "role": role,
            "parameters": {"alpha_T": 0.5, "beta_T": list(beta), "initial": [1.0, 0.0]}}


def observation(name, time, cost, evaluation_radius, numerical_allowance):
    return {"id": name, "time": time, "cost": cost,
            "observation_uncertainty": {"kind": "DECLARED_SYNTHETIC_RADIUS_PER_PREDICTION", "radius": evaluation_radius},
            "numerical_allowance_per_prediction": numerical_allowance}


def observation_claim(comparison, candidate, observable, relation):
    bound = 2 * candidate["numerical_allowance_per_prediction"]
    if relation != "EQUIVALENT":
        bound += 2 * candidate["observation_uncertainty"]["radius"]
    return {"id": f"{comparison}/{candidate['id']}", "comparison": comparison, "candidate": candidate["id"],
            "time": candidate["time"], "observable": observable, "relation": relation, "bound": bound}


def delayed_plan():
    cases = [experiment_case("positive-real", (0.5, 0), "REFERENCE_DELAY"),
             experiment_case("sign-reversal", (-0.5, 0), "COUNTEREXAMPLE"),
             experiment_case("zero-feedback", (0, 0), "SYNTHETIC_ABLATION"),
             experiment_case("imaginary-plus", (0, 0.5), "PHASE_CONTROL"),
             experiment_case("imaginary-minus", (0, -0.5), "PHASE_CONTROL"),
             experiment_case("no-delay", (0, 0), "MATCHED_ODE_SURROGATE")]
    candidates = [observation("pre-return", "1/2", 1, 0.01, 1e-5),
                  observation("first-post-return", "3/2", 2, 0.01, 1e-5),
                  observation("later-post-return", "7/4", 3, 0.01, 1e-5)]
    population = "excited-population"
    claims = [observation_claim("delay-vs-surrogate", candidates[0], population, "EQUIVALENT"),
              observation_claim("delay-vs-surrogate", candidates[1], population, "NEGATIVE"),
              observation_claim("wrong-sign", candidates[1], population, "POSITIVE")]
    claims.extend(observation_claim(control, candidate, population, "EQUIVALENT")
                  for control in ("zero-feedback", "opposite-imaginary-phases") for candidate in candidates)
    return {"knowledge_fixture": "delayed-dynamics", "literature_target": UNREGISTERED_SOURCE, "cutoff": 1, "duration": 2, "time_unit": "t/T",
            "model": {"revision": "conditional-single-excitation-v1", "state_unit": "dimensionless amplitude",
                      "equation": "a'(x) = -alpha_T*a(x) - beta_T*a(x-1) for x >= 1, feedback omitted for x < 1",
                      "matched_surrogate": "a'(x) = -alpha_T*a(x) for all x"},
            "assumptions": {"frame": "rotating", "initial": [1.0, 0.0], "history": "causal gate, no incoming excitation",
                            "drive": "zero, including incident prehistory", "sector": "one excitation", "delay": "T > 0",
                            "time_domain": "0 <= t/T <= 2", "fixture_damping": "alpha*T = 1/2"},
            "methods": {"analytical": "method-of-steps-v1", "numerical": "two-sided-grid-history-heun-v1"},
            "grids": [32, 64, 128, 256, 512], "cases": cases,
            "observable": {"id": population, "method": "SQUARED_MAGNITUDE", "unit": "dimensionless"},
            "tolerance": {"state": 5e-6, "observable": 1e-5, "order": [1.7, 2.3], "roundoff_floor": 1e-12},
            "candidates": candidates, "claim_predicates": claims, "preregistered_candidate": "first-post-return",
            "comparisons": [{"id": "delay-vs-surrogate", "left": "positive-real", "right": "no-delay",
                             "expected": "SELECTED", "required_candidate": "first-post-return"},
                            {"id": "wrong-sign", "left": "sign-reversal", "right": "no-delay",
                             "expected": "SELECTED", "required_candidate": "first-post-return"},
                            {"id": "zero-feedback", "left": "zero-feedback", "right": "no-delay", "expected": "INSUFFICIENT_DISCRIMINATION"},
                            {"id": "opposite-imaginary-phases", "left": "imaginary-plus", "right": "imaginary-minus",
                             "expected": "INSUFFICIENT_DISCRIMINATION"}],
            "resources": {"max_samples": 19000, "max_blob_bytes": 64 * 1024, "network_calls": 0, "model_calls": 0,
                          "additional_spend": 0}}


def affine_plan():
    candidates = [observation("initial", "0", 1, 0.05, 1e-10), observation("at-four-seconds", "4", 2, 0.05, 1e-10)]
    return {"knowledge_fixture": "affine-motion", "literature_target": None, "cutoff": 2, "duration": 4, "time_unit": "seconds",
            "model": {"revision": "constant-velocity-v1", "state_unit": "metres", "equation": "dx/dt = v"},
            "assumptions": {"position": 2.0, "velocity": "constant", "time_domain": "0 <= t <= 4 s"},
            "methods": {"analytical": "affine-closed-form-v1", "numerical": "constant-velocity-euler-v1"},
            "grids": [4, 8, 16, 32],
            "cases": [{"id": "moving", "role": "REFERENCE", "parameters": {"position": 2.0, "velocity": -1.5}},
                      {"id": "static", "role": "SURROGATE", "parameters": {"position": 2.0, "velocity": 0.0}}],
            "observable": {"id": "position", "method": "REAL_PART", "unit": "metres"},
            "tolerance": {"state": 1e-10, "observable": 1e-10, "order": [0.8, 1.2], "roundoff_floor": 1e-12},
            "candidates": candidates, "preregistered_candidate": "at-four-seconds",
            "claim_predicates": [observation_claim("motion-vs-static", candidates[0], "position", "EQUIVALENT"),
                                 observation_claim("motion-vs-static", candidates[1], "position", "NEGATIVE")],
            "comparisons": [{"id": "motion-vs-static", "left": "moving", "right": "static",
                             "expected": "SELECTED", "required_candidate": "at-four-seconds"}],
            "resources": {"max_samples": 900, "max_blob_bytes": 64 * 1024, "network_calls": 0, "model_calls": 0,
                          "additional_spend": 0}}


def plan(name):
    if name not in NAMES:
        raise ArcError("UNSUPPORTED_EXPERIMENT", "Choose a registered bounded experiment fixture", exit_code=2)
    protocol = delayed_plan() if name == DELAYED else affine_plan()
    source = {"revision": SOURCES[name], "origin": ORIGIN, "scope": "AUTHORED_SYNTHETIC_EQUATION",
              "literature_authority": False}
    return {"schema": PROTOCOL_SCHEMA, "fixture": name, "authorization": AUTHORIZATION, "origin": ORIGIN,
            "source": source, "physical_model_uncertainty": {"status": "NOT_MEASURED"}, **protocol}


def affine_analytical(parameters, grid):
    states = [[parameters["position"] + parameters["velocity"] * (index / grid), 0.0] for index in range(4 * grid + 1)]
    return {"states": states, "boundary": None}


def affine_numerical(parameters, grid):
    states = [[parameters["position"], 0.0]]
    increment = parameters["velocity"] / grid
    for _ in range(4 * grid):
        states.append([states[-1][0] + increment, 0.0])
    return {"states": states, "boundary": None}


KERNELS = {DELAYED: (delayed_analytic.solve, delayed_heun.solve, delayed_analytic.boundary_check),
           AFFINE: (affine_analytical, affine_numerical, None)}
