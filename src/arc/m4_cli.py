"""CLI for the bounded offline M4 experiment."""

from . import m3_store, m4_fixtures, m4_sources, m4_store


def commands(parser):
    options = parser.add_subparsers(dest="m4_operation", required=True)
    plan = options.add_parser("plan", help="Freeze an authorized experiment and its current M3 dependency")
    plan.add_argument("--fixture", choices=m4_fixtures.NAMES, required=True)
    plan.add_argument("--source", choices=(*m4_fixtures.SOURCES.values(), m4_fixtures.UNREGISTERED_SOURCE), required=True)
    plan.add_argument("--charter-sha256", required=True)
    plan.add_argument("--revision", required=True)
    plan.add_argument("--promotion-sha256", required=True)
    compute = options.add_parser("compute", help="Seal independent analytical and numerical trajectories")
    commit = options.add_parser("commit", help="Compare the sealed data and recheck current approval")
    status = options.add_parser("status", help="Show the historical result and current applicability")
    hold = options.add_parser("hold-source", help="Hold the exact source revision after correction or withdrawal")
    hold.add_argument("--source-sha256", required=True)
    hold.add_argument("--reason", choices=("CORRECTED", "WITHDRAWN"), required=True)
    options.add_parser("sources", help="Show the redacted literature mapping and its validation status")
    for command in (plan, compute, commit, status, hold):
        command.add_argument("--study", required=True)


def execute(args, checkpoint):
    operation = args.m4_operation
    if operation == "sources":
        return m4_sources.literature_mapping()
    if operation == "status":
        return m4_store.status(args.study)
    request = {}
    if operation == "plan":
        request = {key: getattr(args, key) for key in ("fixture", "source", "charter_sha256", "revision", "promotion_sha256")}
    elif operation == "hold-source":
        request = {"source_sha256": args.source_sha256, "reason": args.reason}
    return m3_store.mutate(args.study, "m4:" + operation, request, checkpoint=checkpoint)
