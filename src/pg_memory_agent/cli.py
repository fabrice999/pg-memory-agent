
"""Command-line interface for PG Memory Agent."""

import argparse
import json
import sqlite3
import sys

import psycopg

from pg_memory_agent import __version__
from pg_memory_agent.analyzer.baseline import analyze_baseline
from pg_memory_agent.collector.postgres import collect_configuration
from pg_memory_agent.collector.snapshot import (
    collect_snapshot,
    collect_interval,
)
from pg_memory_agent.config import load_settings
from pg_memory_agent.monitor.runner import run_monitor


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="pg-memory-agent",
        description="PostgreSQL memory monitoring and tuning agent",
    )

    parser.add_argument(
        "--version",
        action="version",
        version=__version__,
    )

    sub = parser.add_subparsers(
        dest="command",
        required=True,
    )

    # STATUS
    status = sub.add_parser(
        "status",
        help="Display PostgreSQL memory configuration",
    )
    status.add_argument("--conninfo")

    # METRICS
    metrics = sub.add_parser(
        "metrics",
        help="Collect Linux and PostgreSQL metrics",
    )
    metrics.add_argument("--conninfo")
    metrics.add_argument(
        "--interval", type=float, default=0
    )
    metrics.add_argument(
        "--queries", action="store_true"
    )

    # MONITOR
    monitor = sub.add_parser(
        "monitor",
        help="Continuously collect and persist metrics",
    )
    monitor.add_argument("--conninfo")
    monitor.add_argument(
        "--interval", type=float, default=10
    )
    monitor.add_argument(
        "--db-path", default="data/metrics.db"
    )
    monitor.add_argument(
        "--max-samples", type=int
    )

    # BASELINE: historical snapshots only
    baseline = sub.add_parser(
        "baseline",
        help="Analyze historical snapshots by ID range",
    )
    baseline.add_argument(
        "--from-id",
        type=int,
        required=True,
        help="First snapshot ID (inclusive)",
    )
    baseline.add_argument(
        "--to-id",
        type=int,
        required=True,
        help="Last snapshot ID (inclusive)",
    )
    baseline.add_argument(
        "--db-path",
        default="data/metrics.db",
    )
    baseline.add_argument(
        "--min-duration",
        type=float,
        default=5,
        help="Minimum observed duration in minutes",
    )

    args = parser.parse_args(argv)

    if args.command == "status":
        try:
            conninfo = load_settings(args.conninfo).conninfo
            result = collect_configuration(conninfo)

        except (psycopg.Error, RuntimeError) as exc:
            print(
                f"Unable to read PostgreSQL configuration: {exc}",
                file=sys.stderr,
            )
            return 1

        print(json.dumps(result, indent=2, default=str))
        return 0

    if args.command == "metrics":
        if not (
            args.interval == 0
            or 1 <= args.interval <= 3600
        ):
            parser.error(
                "--interval must be 0 or between 1 and 3600"
            )

        try:
            conninfo = load_settings(args.conninfo).conninfo

            if args.interval > 0:
                result = collect_interval(
                    conninfo, args.interval, args.queries
                )
            else:
                result = collect_snapshot(
                    conninfo, args.queries
                )

        except (psycopg.Error, RuntimeError, OSError) as exc:
            print(
                f"Unable to collect metrics: {type(exc).__name__}",
                file=sys.stderr,
            )
            return 1

        print(json.dumps(result, indent=2, default=str))
        return 0

    if args.command == "monitor":
        if not 1 <= args.interval <= 3600:
            parser.error(
                "--interval must be between 1 and 3600"
            )

        if args.max_samples is not None and args.max_samples < 1:
            parser.error("--max-samples must be positive")

        try:
            conninfo = load_settings(args.conninfo).conninfo

            run_monitor(
                conninfo=conninfo,
                interval=args.interval,
                db_path=args.db_path,
                max_samples=args.max_samples,
            )

        except (psycopg.Error, RuntimeError, OSError) as exc:
            print(
                f"Monitoring failed: {type(exc).__name__}",
                file=sys.stderr,
            )
            return 1

        return 0

    if args.command == "baseline":
        if args.from_id < 1 or args.to_id < args.from_id:
            parser.error("Invalid snapshot ID range")

        if args.min_duration <= 0:
            parser.error("--min-duration must be positive")

        try:
            result = analyze_baseline(
                db_path=args.db_path,
                from_id=args.from_id,
                to_id=args.to_id,
                min_duration_minutes=args.min_duration,
            )

        except (
            OSError,
            sqlite3.DatabaseError,
            ValueError,
        ) as exc:
            print(
                f"Baseline analysis failed: {exc}",
                file=sys.stderr,
            )
            return 1

        print(json.dumps(result, indent=2))
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())

