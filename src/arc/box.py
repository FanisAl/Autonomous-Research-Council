from fractions import Fraction
from itertools import combinations
from pathlib import Path
import re

from .common import AUTHORITY, ArcError, decode, digest, encode, read_limited


FIXTURE = "box2"
CHECKER = "box2-exact/1"
SOURCE_VERSION = "box2-source/1"
SOURCE_DEFINITION_SHA256 = "b8ee06e015d50206c142f243b0e80ea55216e381ea2458cbba28302da30d3102"
CASE_NAMES = ("correct", "zero-mode", "missing-source", "deficient-witness")
FIXTURE_FILES = Path(__file__).parent / "fixtures" / FIXTURE
RATIONAL = re.compile(r"-?\d{1,7}(?:/[1-9]\d{0,6})?", re.ASCII)


def read_fixture(name):
    if name not in CASE_NAMES:
        raise ArcError("INVALID_ARGUMENT", f"Unknown {FIXTURE} case: {name}")
    return (
        read_limited(FIXTURE_FILES / f"{name}.json", "INVALID_FIXTURE"),
        read_limited(FIXTURE_FILES / "source.json", "INVALID_FIXTURE"),
    )


def exact_number(value):
    if type(value) is int and abs(value) <= 9_999_999:
        return Fraction(value)
    if isinstance(value, str) and RATIONAL.fullmatch(value):
        return Fraction(value)
    raise ArcError("INVALID_FIXTURE", "Expected a bounded integer or rational")


def exact_vector(values):
    if not isinstance(values, list) or len(values) != 2:
        raise ArcError("INVALID_FIXTURE", "Expected a two-component vector")
    return tuple(exact_number(value) for value in values)


def read_case(data):
    case = decode(data, "INVALID_FIXTURE")
    if set(case) != {"origin", "locator", "matrix", "roots", "vectors"} or case["origin"] != "fixture":
        raise ArcError("INVALID_FIXTURE", "Unexpected case fields or origin")
    locator = case["locator"]
    roots, vectors = case["roots"], case["vectors"]
    if not isinstance(locator, str) or not re.fullmatch(r"[a-z0-9._-]{1,80}", locator):
        raise ArcError("INVALID_FIXTURE", "Invalid source locator")
    if not isinstance(roots, list) or not isinstance(vectors, list) or len(roots) > 8 or len(vectors) > 8:
        raise ArcError("INVALID_FIXTURE", "Expected bounded root and vector lists")
    matrix = case["matrix"]
    if not isinstance(matrix, list) or len(matrix) != 2:
        raise ArcError("INVALID_FIXTURE", "Expected a two-row operator")
    return locator, tuple(map(exact_vector, matrix)), tuple(map(exact_number, roots)), tuple(map(exact_vector, vectors))


def root_polynomial(roots):
    coefficients = [Fraction(1)]
    for root in roots:
        expanded = [Fraction(0)] * (len(coefficients) + 1)
        for index, coefficient in enumerate(coefficients):
            expanded[index] += coefficient
            expanded[index + 1] -= coefficient * root
        coefficients = expanded
    return coefficients


def determinant(first, second):
    return first[0] * second[1] - first[1] * second[0]


def check_vectors(matrix, roots, vectors):
    pairs = []
    for root, vector in zip(roots, vectors):
        residual = [sum(weight * value for weight, value in zip(row, vector)) - root * component
                    for row, component in zip(matrix, vector)]
        nonzero = any(vector)
        pairs.append({"root": str(root), "vector": list(map(str, vector)), "residual": list(map(str, residual)),
                      "nonzero": nonzero, "verified": nonzero and not any(residual)})
    rank = int(any(any(vector) for vector in vectors))
    if any(determinant(a, b) for a, b in combinations(vectors, 2)):
        rank = 2
    verified = len(roots) == len(vectors) == 2 and rank == 2 and all(pair["verified"] for pair in pairs)
    return {"disposition": "VERIFIED" if verified else "WITNESS_FAILED",
            "rank": rank, "pairs": pairs, "vector_count": len(vectors)}


def evaluate(case_bytes, source_bytes):
    locator, matrix, roots, vectors = read_case(case_bytes)
    source = decode(source_bytes, "INVALID_FIXTURE")
    if digest(encode(source)) != SOURCE_DEFINITION_SHA256:
        raise ArcError("INVALID_FIXTURE", "The source definition does not match the pinned box2 source")
    paragraph = source["paragraphs"].get(locator)
    result = {
        "schema": 1, "origin": "fixture", "checker": CHECKER,
        "approval_authority": AUTHORITY, "model_calls": 0,
        "source": {"version": SOURCE_VERSION, "locator": locator, "note_sha256": digest(source_bytes),
                   "definition_sha256": SOURCE_DEFINITION_SHA256,
                   "passage_sha256": digest(encode(paragraph)) if paragraph is not None else None,
                   "lookup": "FOUND" if paragraph is not None else "ABSENT", "rights": source["rights"]},
        "matrix": [list(map(str, row)) for row in matrix],
        "execution": "BLOCKED", "binding": "SOURCE_BLOCKED", "reason": "SOURCE_BLOCKED",
        "spectrum": {"disposition": "SKIPPED", "coefficients": None},
        "witness": {"disposition": "SKIPPED"},
    }
    if paragraph is None:
        return result

    # Endpoints contribute zero. Each row is assembled from the stencil at that interior node.
    stencil = paragraph["stencil"]
    count = paragraph["interior_nodes"]
    offset = 1
    bound = tuple(tuple(stencil[j - i + offset] for j in range(count)) for i in range(count))
    result["source"]["units"] = paragraph["units"]
    result["source"]["regime"] = paragraph["regime"]
    result["expected_matrix"] = [list(row) for row in bound]
    if matrix != bound:
        result["reason"] = "MODEL_BINDING_MISMATCH"
        return result

    trace = matrix[0][0] + matrix[1][1]
    constant = determinant(*matrix)
    coefficients = [Fraction(1), -trace, constant]
    submitted = root_polynomial(roots)
    supported = coefficients == submitted
    witnesses = check_vectors(matrix, roots, vectors)
    result.update(binding="BOUND", witness=witnesses)
    result["spectrum"] = {
        "disposition": "SUPPORTED_IN_SCOPE" if supported else "REFUTED",
        "coefficients": list(map(str, coefficients)), "constant": str(constant),
        "submitted_coefficients": list(map(str, submitted)), "submitted_roots": list(map(str, roots)),
    }
    if not supported:
        result.update(execution="COMPLETED", reason="SPECTRAL_REFUTATION")
    elif witnesses["disposition"] != "VERIFIED":
        result.update(reason="WITNESS_FAILED")
    else:
        result.update(execution="COMPLETED", reason="CHECKS_VERIFIED")
    return result


def dispositions(checks):
    return {"binding": checks["binding"], "spectrum": checks["spectrum"]["disposition"],
            "witness": checks["witness"]["disposition"]}


def dossier(checks, checks_sha256, case_sha256):
    scientific = dispositions(checks)
    source = checks["source"]
    summary = "\n".join(f"- {name}: {value}" for name, value in scientific.items())
    return (
        "# ARC box2 diagnostic dossier\n\n"
        "Origin: fixture. Scope: the two-node dimensionless Dirichlet operator.\n"
        f"Execution: {checks['execution']} ({checks['reason']}).\n"
        f"Authority: {AUTHORITY}. Model calls: 0.\n\n"
        f"{summary}\n\n"
        f"Source {source['version']} at {source['locator']} ({source['lookup']}).\n"
        f"Source SHA-256: {source['note_sha256']}\n"
        f"Case SHA-256: {case_sha256}\n"
        f"Check SHA-256: {checks_sha256}\n"
        "Evidence covers the bundled synthetic problem and its stated boundary convention.\n"
    ).encode()


def science_manifest(checker, checks, artifacts):
    return {
        "schema": 1, "fixture": FIXTURE, "checker": checker, "origin": "fixture",
        "approval_authority": AUTHORITY, "model_calls": 0,
        "execution": checks["execution"], "reason": checks["reason"],
        "scientific": dispositions(checks), "artifacts": artifacts,
    }

