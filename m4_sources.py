"""Redacted literature anchors and the explicit scientific attribution gate."""

from . import m4_fixtures
from .common import ArcError


def literature_mapping():
    return {"record_type": "SOURCE_MAPPING_REGISTER", "status": "BLOCKED",
            "reason": "INDEPENDENT_SOURCE_MAPPINGS_MISSING", "count_of_qualifying_reader_commitments": 0,
            "admission": "SYNTHETIC_PROTOTYPE_ONLY"}


def require_synthetic_source(plan, requested):
    if requested is not None and requested == plan["literature_target"]:
        record = literature_mapping()
        raise ArcError(record["reason"], "Independent commitments for the exact literature mapping are unavailable", exit_code=2)
    if requested != plan["source"]["revision"]:
        raise ArcError("SOURCE_MODEL_MISMATCH", "The source revision does not define the selected experiment model", exit_code=2)


def mapping_for(plan):
    if plan["literature_target"] == m4_fixtures.UNREGISTERED_SOURCE:
        return literature_mapping()
    return {"record_type": "SOURCE_MAPPING_REGISTER", "status": "NOT_APPLICABLE", "admission": "SYNTHETIC_PROTOTYPE_ONLY"}
