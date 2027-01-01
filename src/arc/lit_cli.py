"""CLI boundary for explicitly selected literature inputs and pilot acquisition."""
from . import lit_content as content
from . import lit_evidence as evidence
from . import lit_store as store
from . import lit_human_review, lit_live, lit_pdf


def commands(parser):
    operations = parser.add_subparsers(dest="literature_operation", required=True)
    init = operations.add_parser("init", help="Create a standalone literature study")
    init.add_argument("--namespace", choices=store.NAMESPACES, required=True)
    capture = operations.add_parser("capture", help="Import a saved synthetic adapter response")
    capture.add_argument("--request", required=True)
    capture.add_argument("--response")
    document = operations.add_parser("document", help="Import explicitly selected local document bytes")
    document.add_argument("--identifier", required=True)
    document.add_argument("--title", required=True)
    document.add_argument("--media", choices=store.MEDIA, required=True)
    document.add_argument("--access", choices=store.ACCESS, default="FULL_TEXT")
    document.add_argument("--rights", choices=store.RIGHTS, required=True)
    document.add_argument("--attestation", required=True)
    family = operations.add_parser("family", help="Record a declared group of related works")
    family.add_argument("--key", required=True)
    family.add_argument("--member", action="append", required=True)
    family.add_argument("--note", required=True)
    integrity = operations.add_parser("integrity", help="Record a saved synthetic integrity observation")
    cite = operations.add_parser("cite", help="Bind an explicitly proposed passage to document bytes")
    review = operations.add_parser("review", help="Run the scoped deterministic fixture source checks")
    inspect = operations.add_parser("candidate", help="Inspect a frozen passage candidate and its current status")
    show = operations.add_parser("show", help="Show source identity, provenance, access and conflicts")
    show.add_argument("--identifier", required=True)
    acquire = operations.add_parser("acquire", help="Report whether a live acquisition charter is available")
    acquire.add_argument("--charter-sha256", required=True)
    acquisition = operations.add_parser("acquisition", help="Inspect and replay the acquisition receipts")
    extract = operations.add_parser("pdf-extract", help="Extract an authorized local PDF by physical page")
    extract.add_argument("--document", required=True)
    extract.add_argument("--derivative-rights", required=True)
    identify = operations.add_parser("pdf-identify", help="Check the exact title and version stamp of a local arXiv PDF")
    identify.add_argument("--identifier", required=True)
    identify.add_argument("--version-date", required=True)
    identify.add_argument("--title", required=True)
    page = operations.add_parser("pdf-page", help="Read a text artifact for one physical PDF page")
    page.add_argument("--extraction", required=True)
    page.add_argument("--index", type=int, required=True)
    span = operations.add_parser("pdf-span", help="Bind a UTF-8 passage to an exact physical PDF page")
    plan = operations.add_parser("source-review-plan", help="Report review prerequisites for a source and claim")
    plan.add_argument("--identifier", required=True)
    plan.add_argument("--claim", required=True)
    assign = operations.add_parser("source-assign", help="Freeze two separate human-review assignments")
    assign.add_argument("--span", required=True)
    assign.add_argument("--proposer", required=True)
    assign.add_argument("--first", required=True)
    assign.add_argument("--second", required=True)
    assign.add_argument("--attestation", required=True)
    packet = operations.add_parser("source-packet", help="Read only the assigned first-review packet")
    commit = operations.add_parser("source-commit", help="Store a first judgment supplied by the assigned reviewer")
    handoff = operations.add_parser("source-review-status", help="Check review applicability and commitment counts")
    for command in (packet, commit, handoff):
        command.add_argument("--handoff", required=True)
    for command in (packet, commit):
        command.add_argument("--slot", choices=(1, 2), type=int, required=True)
        command.add_argument("--reviewer", required=True)
    for command in (extract, identify, page, span, plan, assign, packet, commit, handoff):
        command.add_argument("--study", required=True)
    for command in (identify, span, commit):
        command.add_argument("--root", required=True)
        command.add_argument("--file", required=True)
    for command in (init, capture, document, family, integrity, cite, review, inspect, show, acquire, acquisition):
        command.add_argument("--study", required=True)
    for command in (capture, document, integrity, cite):
        command.add_argument("--root", required=True)
        if command is not capture:
            command.add_argument("--file", required=True)
    for command in (review, inspect):
        command.add_argument("--candidate", required=True)


def execute(args):
    operation = args.literature_operation
    if operation == "init":
        return store.initialize(args.study, args.namespace)
    if operation == "acquire":
        result = lit_live.acquire(args.study)
        if result["state"] != "ROUTES_EXERCISED" or result["usable_captures"] == 0:
            return {**result, "status": "BLOCKED"}
        return result
    read_only = ("show", "candidate", "acquisition", "pdf-identify", "pdf-page", "source-review-plan", "source-packet",
                 "source-review-status")
    with store.open_literature(args.study, write=operation not in read_only) as study:
        if operation == "acquisition":
            return lit_live.acquisition_report(study)
        if operation == "show":
            return {"status": "SOURCE_INSPECTED", **study.header(), "source": study.source(args.identifier)}
        if operation == "candidate":
            return evidence.inspect_candidate(study, args.candidate)
        if operation == "review":
            return evidence.run_reviews(study, args.candidate)
        if operation == "pdf-extract":
            return lit_pdf.extract_document(study, args.document, args.derivative_rights)
        if operation == "pdf-identify":
            content.require(study.run()["namespace"] == "live", "PROVENANCE_CONFLICT", "Use a live literature study")
            return lit_pdf.identify_local_arxiv(args.root, args.file, args.identifier, args.version_date, args.title)
        if operation == "pdf-page":
            extracted = lit_pdf.inspect_extraction(study, args.extraction)
            content.require(0 <= args.index < len(extracted["pages"]), "MISSING_PDF_PAGE", "No such physical page")
            page = extracted["pages"][args.index]
            data = content.read_small(study.db, page["page_sha256"], lit_pdf.worker.MAX_PAGE_TEXT)
            return {"status": "PDF_PAGE_BOUND", **study.header(), "extraction": args.extraction,
                    "page": page, "text": data.decode("utf-8")}
        if operation == "source-review-plan":
            return lit_human_review.prepare(study, args.identifier, args.claim)
        if operation == "source-assign":
            return lit_human_review.assign(study, args.span, args.proposer, args.first, args.second, args.attestation)
        if operation == "source-packet":
            return lit_human_review.packet(study, args.handoff, args.slot, args.reviewer)
        if operation == "source-review-status":
            return lit_human_review.status(study, args.handoff)
        if operation == "family":
            return study.family(args.key, args.member, args.note)
        if operation == "document":
            with content.selected_file(args.root, args.file) as (file, size):
                return study.document(identifier=args.identifier, title=args.title, access=args.access, media=args.media,
                                      rights=args.rights, attestation=args.attestation, source_label=args.file,
                                      file=file, size=size)
        if operation == "capture":
            content.require(study.run()["namespace"] == "synthetic", "PROVENANCE_CONFLICT",
                            "Saved responses are accepted only in the synthetic namespace")
            spec = content.selected_small(args.root, args.request, content.MAX_REQUEST)
            response = content.selected_small(args.root, args.response, content.MAX_RESPONSE) if args.response else b""
            return study.capture(spec, response)
        raw = content.selected_small(args.root, args.file, content.MAX_REQUEST)
        if operation == "pdf-span":
            return lit_pdf.record_span(study, raw)
        if operation == "source-commit":
            return lit_human_review.commit(study, args.handoff, args.slot, args.reviewer, raw)
        return study.integrity(raw) if operation == "integrity" else evidence.record_candidate(study, raw)
