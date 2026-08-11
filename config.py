"""Load and sanity-check the YAML schema that drives validation."""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

SUPPORTED_TYPES = {"string", "integer", "float", "boolean", "date"}


class SchemaError(Exception):
    """Raised when the schema file itself is malformed."""


@dataclass
class ColumnRule:
    name: str
    dtype: str = "string"
    required: bool = False      # value must be present (not null/empty)
    unique: bool = False
    min: Any = None
    max: Any = None
    allowed: list = field(default_factory=list)
    regex: str | None = None
    date_format: str = "%Y-%m-%d"


@dataclass
class TableSchema:
    table: str
    columns: list[ColumnRule]
    max_reject_rate: float = 0.10   # watchdog threshold: fail the run above this
    allow_extra_columns: bool = True

    @property
    def column_names(self) -> list[str]:
        return [c.name for c in self.columns]


def load_schema(path: str | Path) -> TableSchema:
    path = Path(path)
    if not path.exists():
        raise SchemaError(f"Schema file not found: {path}")

    raw = yaml.safe_load(path.read_text()) or {}

    if "table" not in raw:
        raise SchemaError("Schema must define a 'table' name.")
    if not raw.get("columns"):
        raise SchemaError("Schema must define at least one column.")

    columns = []
    for name, rules in raw["columns"].items():
        rules = rules or {}
        dtype = rules.get("type", "string")
        if dtype not in SUPPORTED_TYPES:
            raise SchemaError(
                f"Column '{name}': unsupported type '{dtype}'. "
                f"Supported: {sorted(SUPPORTED_TYPES)}"
            )
        columns.append(
            ColumnRule(
                name=name,
                dtype=dtype,
                required=rules.get("required", False),
                unique=rules.get("unique", False),
                min=rules.get("min"),
                max=rules.get("max"),
                allowed=rules.get("allowed", []) or [],
                regex=rules.get("regex"),
                date_format=rules.get("date_format", "%Y-%m-%d"),
            )
        )

    return TableSchema(
        table=raw["table"],
        columns=columns,
        max_reject_rate=float(raw.get("max_reject_rate", 0.10)),
        allow_extra_columns=bool(raw.get("allow_extra_columns", True)),
    )
