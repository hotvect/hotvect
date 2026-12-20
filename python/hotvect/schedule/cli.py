"""CLI argument handling and output for the Python scheduling API."""

import json

from hotvect.input_revisions import parse_time
from hotvect.schedule import evaluation as evaluation_schedule
from hotvect.schedule import training as schedule


def register_parser(parser):
    workstreams = parser.add_subparsers(dest="schedule_workstream", required=True, metavar="<schedule-workstream>")
    training = workstreams.add_parser(
        "training",
        help="Coordinate input-driven training and parameter production",
    )
    register_training_parser(training)
    evaluation = workstreams.add_parser("evaluation", help="Replay logged serving selections and evaluate slots")
    register_evaluation_parser(evaluation)


def register_training_parser(parser):
    subparsers = parser.add_subparsers(dest="schedule_command", required=True, metavar="<schedule-command>")
    tick_parser = subparsers.add_parser(
        "tick",
        help="Discover committed inputs, reconcile eligible targets, submit jobs, and return",
        description="Perform one scheduling pass and exit without waiting for training jobs to finish.",
    )
    tick_parser.add_argument("--dry-run", action="store_true", help="Show actions without submitting or writing state")
    retry_parser = subparsers.add_parser("retry", help="Attempt the latest eligible training once")
    backfill_parser = subparsers.add_parser("backfill", help="Submit ready generations in a cutoff range once")
    for action in (retry_parser, backfill_parser):
        action.add_argument("--algorithm", metavar="NAME[@VERSION]", help="Select an algorithm name or exact version")
        action.add_argument("--dry-run", action="store_true", help="Show actions without submitting or writing state")
    backfill_parser.add_argument(
        "--from", dest="start", required=True, type=parse_time, help="Inclusive ISO date or timestamp"
    )
    backfill_parser.add_argument("--through", type=parse_time, help="Inclusive bound; defaults to invocation time")
    status_parser = subparsers.add_parser(
        "status",
        help="Show recorded logical targets and job names without changing anything",
        description="Read-only JSON view of the latest tick record; does not refresh jobs or discover inputs.",
    )
    status_parser.add_argument(
        "--algorithm",
        metavar="NAME[@VERSION]",
        help="Show targets for this exact algorithm name or name@version",
    )
    subparsers.add_parser(
        "explain",
        help="Run the tick checks read-only and show blockers and proposed actions",
        description="Use live discovery, recovery, readiness and job planning without submitting jobs, "
        "registering parameters or writing tick state. Reads metadata, never request rows.",
    )


def execute(args):
    config = schedule.ScheduleConfig.read()
    api = {"training": schedule, "evaluation": evaluation_schedule}[args.schedule_workstream]
    if args.schedule_command == "status":
        filters = {"algorithm": args.algorithm} if args.schedule_workstream == "training" else {"slot": args.slot}
        result = api.status(config, **filters)
    elif args.schedule_command == "retry":
        result = schedule.retry(config, algorithm=args.algorithm, dry_run=args.dry_run)
    elif args.schedule_command == "backfill":
        filters = {"algorithm": args.algorithm} if args.schedule_workstream == "training" else {"slot": args.slot}
        result = api.backfill(config, start=args.start, through=args.through, dry_run=args.dry_run, **filters)
    else:
        options = {"dry_run": args.schedule_command == "explain" or args.dry_run}
        if args.schedule_workstream == "evaluation":
            options["slot"] = args.slot
        result = api.tick(config, **options)
    print(json.dumps(result, sort_keys=True, indent=None if args.schedule_command == "tick" else 2))
    return 1 if isinstance(result, dict) and result.get("errors") else 0


def register_evaluation_parser(parser):
    subparsers = parser.add_subparsers(dest="schedule_command", required=True, metavar="<schedule-command>")
    tick = subparsers.add_parser(
        "tick",
        help="Submit ready current slot periods and reconcile outstanding evaluation jobs",
        description="Perform one evaluation pass and exit without waiting for evaluation jobs to finish. "
        "Uses committed inputs without running training or calling EMS.",
    )
    tick.add_argument("--dry-run", action="store_true", help="Show actions without submitting or writing state")
    backfill = subparsers.add_parser("backfill", help="Fill missing or failed evaluations in a cutoff range once")
    backfill.add_argument(
        "--from", dest="start", required=True, type=parse_time, help="Inclusive ISO date or timestamp"
    )
    backfill.add_argument("--through", type=parse_time, help="Inclusive bound; defaults to invocation time")
    backfill.add_argument("--dry-run", action="store_true", help="Show actions without submitting or writing state")
    explain = subparsers.add_parser(
        "explain",
        help="Check evaluation inputs and jobs without submitting or writing",
        description="Check committed request partitions, EMS history exports and outstanding jobs without submitting "
        "jobs or writing state. Does not read request rows or call EMS.",
    )
    for selecting in (tick, backfill, explain):
        selecting.add_argument("--slot", metavar="NAME", help="Evaluate only this configured root slot")
    status_parser = subparsers.add_parser(
        "status",
        help="Show outstanding evaluations and the latest slot reports",
        description="Read-only JSON view of evaluation recovery and reports; does not poll SageMaker.",
    )
    status_parser.add_argument("--slot", metavar="NAME", help="Show evaluation for this configured root slot")
