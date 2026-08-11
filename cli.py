"""Command-line entry point.

    python -m csvloader --csv data/customers_messy.csv \
                        --schema config/customers.yml \
                        --db-url sqlite:///warehouse.db
"""

import argparse
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from . import db, report
from .config import SchemaError, load_schema
from .validate import validate


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="csvloader",
        description="Validate a CSV file and load the clean rows into a database.",
    )
    parser.add_argument("--csv", required=True, help="path to the input CSV file")
    parser.add_argument("--schema", required=True, help="path to the YAML schema")
    parser.add_argument(
        "--db-url",
        default="sqlite:///warehouse.db",
        help="sqlite:///file.db (default) or any SQLAlchemy URL",
    )
    parser.add_argument(
        "--mode",
        choices=["append", "replace"],
        default="append",
        help="append to the table or replace it (default: append)",
    )
    parser.add_argument(
        "--rejects",
        default="output/rejects.csv",
        help="where to write rejected rows (default: output/rejects.csv)",
    )
    parser.add_argument(
        "--report",
        default="output/report.md",
        help="where to write the markdown report (default: output/report.md)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="validate and report without writing to the database",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    try:
        schema = load_schema(args.schema)
    except SchemaError as exc:
        print(f"Schema error: {exc}", file=sys.stderr)
        return 2

    csv_path = Path(args.csv)
    if not csv_path.exists():
        print(f"CSV not found: {csv_path}", file=sys.stderr)
        return 2

    # dtype=str keeps every value as text so validation owns all type coercion.
    frame = pd.read_csv(csv_path, dtype=str, keep_default_na=False)

    try:
        result = validate(frame, schema)
    except ValueError as exc:
        print(f"Validation error: {exc}", file=sys.stderr)
        return 2

    over_threshold = result.reject_rate > schema.max_reject_rate
    loaded = 0

    if not args.dry_run and not over_threshold:
        db.create_table(args.db_url, schema)
        loaded = db.load_rows(args.db_url, schema.table, result.clean, args.mode)

    if over_threshold:
        status = "BLOCKED"
    elif args.dry_run:
        status = "DRY_RUN"
    elif result.rejects.empty:
        status = "OK"
    else:
        status = "OK_WITH_REJECTS"

    summary = {
        "run_id": uuid.uuid4().hex[:8],
        "finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source_file": str(csv_path),
        "target_table": schema.table,
        "rows_read": result.total,
        "rows_loaded": loaded,
        "rows_rejected": len(result.rejects),
        "reject_rate": round(result.reject_rate, 4),
        "status": status,
    }

    if not result.rejects.empty:
        rejects_path = Path(args.rejects)
        rejects_path.parent.mkdir(parents=True, exist_ok=True)
        result.rejects.to_csv(rejects_path, index=False)

    report.write_markdown(summary, result.issues, args.report)
    print(report.console_report(summary, result.issues))

    if over_threshold:
        print(
            f"Reject rate {result.reject_rate:.1%} exceeded the allowed "
            f"{schema.max_reject_rate:.1%} — nothing was loaded. "
            f"See {args.rejects}.",
            file=sys.stderr,
        )

    if not args.dry_run:
        db.create_table(args.db_url, schema)
        db.record_run(args.db_url, summary)

    return 1 if over_threshold else 0


if __name__ == "__main__":
    raise SystemExit(main())
