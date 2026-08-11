"""Human-readable output for a load run."""

from pathlib import Path

WIDTH = 52


def _trend_line(summary: dict) -> str | None:
    baseline = summary.get("baseline_reject_rate")
    if baseline is None:
        return None
    verdict = "ALERT" if summary.get("trend_alert") else "normal"
    return f"  Trend         : {baseline:.1%} baseline → {verdict}"


def console_report(summary: dict, issues: dict) -> str:
    lines = [
        "",
        "=" * WIDTH,
        f"  Load run {summary['run_id']}",
        "=" * WIDTH,
        f"  Source        : {summary['source_file']}",
        f"  Target table  : {summary['target_table']}",
        f"  Rows read     : {summary['rows_read']}",
        f"  Rows loaded   : {summary['rows_loaded']}",
    ]

    if summary.get("rows_updated"):
        lines.append(f"  Rows updated  : {summary['rows_updated']}")

    lines += [
        f"  Rows rejected : {summary['rows_rejected']} "
        f"({summary['reject_rate']:.1%})",
        f"  Status        : {summary['status']}",
    ]

    trend = _trend_line(summary)
    if trend:
        lines.append(trend)

    if issues:
        lines.append("-" * WIDTH)
        lines.append("  Top validation failures:")
        top = sorted(issues.items(), key=lambda kv: kv[1], reverse=True)[:5]
        for rule, count in top:
            lines.append(f"    {count:>5}  {rule}")

    lines.append("=" * WIDTH)
    lines.append("")
    return "\n".join(lines)


def write_markdown(summary: dict, issues: dict, path: str | Path) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    rows = "\n".join(
        f"| {key.replace('_', ' ').title()} | {value} |"
        for key, value in summary.items()
    )
    text = [
        f"# Load report — {summary['run_id']}",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        rows,
        "",
    ]

    if summary.get("trend_alert"):
        baseline = summary.get("baseline_reject_rate", 0.0)
        text += [
            "> **Trend alert** — this run rejected "
            f"{summary['reject_rate']:.1%} of rows against a baseline of "
            f"{baseline:.1%} over recent runs. The feed itself may have "
            "changed upstream.",
            "",
        ]

    if issues:
        text += [
            "## Validation failures",
            "",
            "| Count | Rule |",
            "| --- | --- |",
        ]
        for rule, count in sorted(issues.items(), key=lambda kv: kv[1], reverse=True):
            text.append(f"| {count} | {rule} |")
        text.append("")

    path.write_text("\n".join(text))
