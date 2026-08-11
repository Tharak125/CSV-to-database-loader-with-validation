"""Human-readable output for a load run."""

from pathlib import Path


def console_report(summary: dict, issues: dict) -> str:
    lines = [
        "",
        "=" * 52,
        f"  Load run {summary['run_id']}",
        "=" * 52,
        f"  Source        : {summary['source_file']}",
        f"  Target table  : {summary['target_table']}",
        f"  Rows read     : {summary['rows_read']}",
        f"  Rows loaded   : {summary['rows_loaded']}",
        f"  Rows rejected : {summary['rows_rejected']} "
        f"({summary['reject_rate']:.1%})",
        f"  Status        : {summary['status']}",
    ]

    if issues:
        lines.append("-" * 52)
        lines.append("  Top validation failures:")
        top = sorted(issues.items(), key=lambda kv: kv[1], reverse=True)[:5]
        for rule, count in top:
            lines.append(f"    {count:>5}  {rule}")

    lines.append("=" * 52)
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
