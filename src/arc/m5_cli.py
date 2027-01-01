"""Local fixture interface for the M5 protocol."""

from . import m5_fixtures as fixtures, m5_store


def commands(parser):
    modes = parser.add_subparsers(dest="m5_action", required=True)
    init = modes.add_parser("init", help="Freeze a new authorized development-fixture study")
    init.add_argument("--panel", choices=("primary", *fixtures.DIAGNOSTICS), required=True)
    init.add_argument("--charter", required=True)
    init.add_argument("--approval", required=True)
    act = modes.add_parser("act", help="Submit one scoped fixture operation")
    for arg in ("request-id", "assignment", "actor", "op"):
        act.add_argument("--" + arg, required=True)
    act.add_argument("--argument")
    seal = modes.add_parser("seal", help="Release the original frozen grades after closure")
    export = modes.add_parser("export", help="Read the sealed fixture dossier as the custodian")
    for command in (seal, export):
        command.add_argument("--actor", required=True)
    for command in (init, act, seal, export):
        command.add_argument("--study", required=True)


def execute(args, checkpoint):
    if args.m5_action == "init":
        return m5_store.init(args.study, args.panel, args.charter, args.approval)
    if args.m5_action == "act":
        request = m5_store.request_record(args.request_id, args.assignment, args.actor, args.op, args.argument)
        return m5_store.act(args.study, request, checkpoint=checkpoint)
    if args.m5_action == "seal":
        result = m5_store.seal(args.study, args.actor)
        return result if "status" in result else {"status": "SEALED", "report": result}
    return m5_store.export(args.study, args.actor)
