"""Commands for the bounded offline comprehension prototype."""

from . import lit_content, m3_fixtures, m3_knowledge_fixture, m3_store
from .common import MAX_BYTES, ArcError


def commands(parser):
    options = parser.add_subparsers(dest="m3_operation", required=True)
    init = options.add_parser("init", help="Freeze a development fixture and its assessment contracts")
    init.add_argument("--fixture", choices=m3_fixtures.NAMES, required=True)
    compare = options.add_parser("compare", help="Run the paired deterministic fixture workflows")
    packet = options.add_parser("packet", help="Display the frozen input for one role")
    commit = options.add_parser("commit", help="Seal one first judgment")
    for command in (packet, commit):
        command.add_argument("--role", choices=("solver", "verifier"), required=True)
    answer = commit.add_mutually_exclusive_group(required=True)
    answer.add_argument("--file", help="Relative filename beneath the selected import root")
    answer.add_argument("--script", choices=m3_fixtures.ANSWER_SCRIPTS, help="Use an authored fixture judgment")
    commit.add_argument("--root", help="Operator-selected local directory for --file")
    assess = options.add_parser("assess", help="Check the key and both sealed first judgments")
    result = options.add_parser("case-result", help="Read a recorded paired fixture result")
    for command in (packet, commit, assess, result):
        command.add_argument("--case", required=True)
    graph = options.add_parser("knowledge", help="Apply a frozen correction-demonstration step")
    graph.add_argument("--step", choices=m3_knowledge_fixture.STEPS, required=True)
    graph.add_argument("--assessment-sha256", help="Exact successful assessment receipt for freeze-graph")
    historical = options.add_parser("history", help="Replay one dated historical knowledge state")
    historical.add_argument("--at", type=int, required=True)
    for command in (init, compare, packet, commit, assess, result, graph, historical):
        command.add_argument("--study", required=True)


def execute(args, checkpoint):
    op, study = args.m3_operation, args.study
    if op == "init":
        return m3_store.initialize(study, args.fixture)
    if op == "packet":
        return m3_store.role_packet(study, args.case, args.role)
    if op == "case-result":
        return m3_store.comparison_case(study, args.case)
    if op == "history":
        return m3_store.status(study, at=args.at)
    if op == "commit":
        if (args.file is None) != (args.root is None):
            raise ArcError("INVALID_ARGUMENT", "Select --root together with --file")
        raw = lit_content.selected_small(args.root, args.file, MAX_BYTES) if args.file is not None else None
        return m3_store.mutate(study, op, {"case": args.case, "role": args.role}, raw=raw, script=args.script,
                               checkpoint=checkpoint)
    request = {"case": args.case} if op == "assess" else {"step": args.step} if op == "knowledge" else {}
    if op == "knowledge" and args.assessment_sha256 is not None:
        request["assessment_sha256"] = args.assessment_sha256
    return m3_store.mutate(study, op, request, checkpoint=checkpoint)
