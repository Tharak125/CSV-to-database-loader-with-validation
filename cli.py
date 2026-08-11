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
from .config import SchemaError, TableSchema, load_schema
from .validate import ValidationResult, validate

MIN_HISTORY = 3          # runs needed before a baseline means anything
MIN_TREND_DELTA = 0.01   # ignore a jump this small, whatever the ratio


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
        choices=["append", "replace", "upsert"],
        default="append",
        help="append, replace the table, or upsert on the schema key "
             "(default: append)",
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
    parser.add_argument(
        "--fail-on-trend",
        action="store_true",
        help="exit non-zero when the reject rate spikes against recent runs",
    )
    parser.add_argument(
        "--no-trend",
        action="store_true",
        help="skip the trend check against the load_runs history",
    )
    return parser


def evaluate_trend(
    history: list[float], reject_rate: float, tolerance: float
) -> tuple[float | None, bool]:
    """Compare this run's reject rate against the recent baseline.

    Returns (baseline, alert). The baseline is None until there is enough
    history to be worth comparing against, which keeps a fresh database from
    alerting on its own first run.
    """
    if len(history) < MIN_HISTORY:
        return None, False

    baseline = sum(history) / len(history)
    threshold = max(baseline * tolerance, baseline + MIN_TREND_DELTA)
    return baseline, reject_rate > threshold


def write_target(
    args, schema: TableSchema, result: ValidationResult
) -> tuple[int, int]:
    """Write clean rows in the requested mode. Returns (loaded, updated)."""
    db.create_table(args.db_url, schema)

    if args.mode == "upsert":
        inserted, updated = db.upsert_rows(args.db_url, schema, result.clean)
        return inserted + updated, updated

    loaded = db.load_rows(args.db_url, schema.table, result.clean, args.mode)
    return loaded, 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    try:
        schema = load_schema(args.schema)
    except SchemaError as exc:
        print(f"Schema error: {exc}", file=sys.stderr)
        return 2

    if args.mode == "upsert" and not schema.key:
        print(
            "Upsert mode needs a 'key:' in the schema naming the column to "
            "match on.",
            file=sys.stderr,
        )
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

    baseline, trend_alert = None, False
    if not args.no_trend:
        history = db.recent_runs(args.db_url, schema.table, schema.trend_window)
        baseline, trend_alert = evaluate_trend(
            history, result.reject_rate, schema.trend_tolerance
        )

    loaded, updated = 0, 0
    if not args.dry_run and not over_threshold:
        loaded, updated = write_target(args, schema, result)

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
        "rows_updated": updated,
        "rows_rejected": len(result.rejects),
        "reject_rate": round(result.reject_rate, 4),
        "baseline_reject_rate": (
            round(baseline, 4) if baseline is not None else None
        ),
        "trend_alert": trend_alert,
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

    if trend_alert:
        print(
            f"Trend alert: {result.reject_rate:.1%} rejected against a "
            f"{baseline:.1%} baseline over the last "
            f"{schema.trend_window} runs.",
            file=sys.stderr,
        )

    if not args.dry_run:
        db.create_table(args.db_url, schema)
        db.record_run(args.db_url, summary)

    if over_threshold:
        return 1
    if trend_alert and args.fail_on_trend:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
