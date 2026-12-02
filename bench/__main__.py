"""Command line entry point.

    python -m bench setup              create bucket, workgroups and TPC-H tables
    python -m bench run                run queries on both engines and write a report
    python -m bench run --queries q01,q06 --iterations 1
    python -m bench dashboard          build docs/index.html (the GitHub Pages site)
    python -m bench teardown [--yes]   delete what setup created
"""

import argparse
import dataclasses

from bench import benchmark, dashboard, report, setup_data, teardown
from bench.config import load_settings


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m bench", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("setup", help="create bucket, workgroups, Glue tables")
    run_p = sub.add_parser("run", help="run the benchmark and write a report")
    run_p.add_argument("--queries", help="comma-separated ids, overrides BENCH_QUERIES")
    run_p.add_argument("--iterations", type=int, help="overrides BENCH_ITERATIONS")
    sub.add_parser("dashboard", help="build docs/index.html (the GitHub Pages site) from all reports")
    td = sub.add_parser("teardown", help="delete project resources")
    td.add_argument("--yes", action="store_true", help="actually delete (otherwise dry run)")
    args = parser.parse_args()

    settings = load_settings()

    if args.command == "setup":
        setup_data.run(settings)
    elif args.command == "run":
        overrides = {}
        if args.queries:
            overrides["queries"] = [q.strip() for q in args.queries.split(",") if q.strip()]
        if args.iterations:
            overrides["iterations"] = args.iterations
        settings = dataclasses.replace(settings, **overrides)
        executions, comparisons = benchmark.run(settings)
        out_dir = report.write(settings, executions, comparisons)
        print(f"\nReport: {out_dir / 'summary.md'}")
    elif args.command == "dashboard":
        print(f"Dashboard: {dashboard.build()}")
    elif args.command == "teardown":
        teardown.run(settings, confirmed=args.yes)


if __name__ == "__main__":
    main()
