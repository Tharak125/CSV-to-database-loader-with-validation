# CSV-to-Database Loader

A command-line tool that validates a CSV file against a YAML schema, loads the
clean rows into a database, and quarantines the bad rows with an explanation of
exactly what was wrong with each one.

The point is not moving data — `pandas.read_csv().to_sql()` is one line. The
point is what happens when the file is dirty: nothing silently becomes `NULL`,
nothing gets truncated, and a load that looks wrong gets blocked before it
reaches the table.

## What it does

| Stage | Behaviour |
| --- | --- |
| Read | Loads every column as text so the validator owns all type coercion |
| Validate | Checks each row against the schema and collects *all* failures for that row |
| Quarantine | Writes rejected rows to `rejects.csv` with source line number and reasons |
| Guard | Blocks the load entirely if the reject rate exceeds the configured threshold |
| Load | Inserts clean rows into the target table (append or replace) |
| Audit | Records every run in a `load_runs` table and writes a markdown report |

## Quickstart

```bash
git clone https://github.com/<your-username>/csv-to-db-loader.git
cd csv-to-db-loader

python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt

# Load a clean file
PYTHONPATH=src python -m csvloader \
  --csv data/customers_clean.csv \
  --schema config/customers.yml \
  --db-url sqlite:///output/warehouse.db
```

Three sample files are included so the behaviour is visible immediately:

| File | Result |
| --- | --- |
| `data/customers_clean.csv` | All rows load, status `OK` |
| `data/customers_partial.csv` | 10 of 11 rows load, status `OK_WITH_REJECTS` |
| `data/customers_messy.csv` | 80% reject rate trips the guard, status `BLOCKED`, nothing loads |

Running the messy file:

```
====================================================
  Load run 2e867414
====================================================
  Source        : data/customers_messy.csv
  Target table  : customers
  Rows read     : 10
  Rows loaded   : 0
  Rows rejected : 8 (80.0%)
  Status        : BLOCKED
----------------------------------------------------
  Top validation failures:
        1  email: pattern mismatch
        1  full_name: missing required value
        1  signup_date: bad date
        1  age: below minimum
        1  plan: value not allowed
====================================================
```

The process exits with code `1` when a load is blocked, so it can be dropped
into a cron job or a scheduler step and fail loudly.

## Defining a schema

Validation rules live in YAML, not in Python, so adding a new feed means adding
a config file rather than changing code.

```yaml
table: customers
max_reject_rate: 0.20        # block the load above this failure rate
allow_extra_columns: true

columns:
  customer_id:
    type: integer
    required: true
    unique: true
    min: 1

  email:
    type: string
    required: true
    unique: true
    regex: "[^@\\s]+@[^@\\s]+\\.[A-Za-z]{2,}"

  signup_date:
    type: date
    date_format: "%Y-%m-%d"

  plan:
    type: string
    allowed: ["free", "pro", "enterprise"]
```

### Supported rules

| Rule | Applies to | Meaning |
| --- | --- | --- |
| `type` | all | `string`, `integer`, `float`, `boolean`, `date` |
| `required` | all | Value must be present and non-blank |
| `unique` | all | No repeated value within the file |
| `min` / `max` | numbers, dates | Inclusive bounds |
| `allowed` | all | Value must appear in the list |
| `regex` | all | Value must fully match the pattern |
| `date_format` | dates | `strptime` format, defaults to `%Y-%m-%d` |

## CLI reference

| Flag | Default | Purpose |
| --- | --- | --- |
| `--csv` | required | Input CSV file |
| `--schema` | required | YAML schema file |
| `--db-url` | `sqlite:///warehouse.db` | SQLite path or any SQLAlchemy URL |
| `--mode` | `append` | `append` or `replace` the target table |
| `--rejects` | `output/rejects.csv` | Where rejected rows are written |
| `--report` | `output/report.md` | Where the markdown report is written |
| `--dry-run` | off | Validate and report without touching the database |

## Rejected rows

Rejects keep every original column plus two extras, so the file can be handed
back to whoever owns the source data:

| `_source_line` | `_reasons` |
| --- | --- |
| 4 | `email: 'not-an-email' does not match pattern ...` |
| 5 | `full_name: required value is missing` |
| 9 | `customer_id: duplicate value '2'` |

A row is checked against every rule before it is rejected, so one pass surfaces
all of its problems rather than one at a time.

## Using PostgreSQL

SQLite needs nothing installed. Any other database goes through SQLAlchemy,
which is imported lazily and kept optional:

```bash
pip install "sqlalchemy>=2.0" psycopg2-binary

PYTHONPATH=src python -m csvloader \
  --csv data/customers_clean.csv \
  --schema config/customers.yml \
  --db-url postgresql+psycopg2://user:password@localhost:5432/warehouse
```

Do not commit real credentials — pass the URL from an environment variable.

## Project structure

```
csv-to-db-loader/
├── config/customers.yml        # validation rules
├── data/                       # sample CSVs (clean, partial, messy)
├── src/csvloader/
│   ├── config.py               # schema parsing
│   ├── validate.py             # row-level validation engine
│   ├── db.py                   # SQLite / SQLAlchemy loading + audit table
│   ├── report.py               # console and markdown reports
│   └── cli.py                  # argument parsing and orchestration
├── tests/test_validate.py      # 12 tests covering each rule type
└── .github/workflows/ci.yml    # runs tests on 3.10 and 3.12
```

## Tests

```bash
pytest -q
```

## Design notes

- **Everything is read as text first.** Letting pandas infer types is how a
  `customer_id` column silently becomes a float and `00123` becomes `123`.
- **Failures are grouped by rule, listed by row.** The summary answers "is this
  feed healthy?"; the rejects file answers "which row do I fix?".
- **The threshold is per-schema.** A reference feed can demand 0% failures while
  a noisy third-party feed tolerates 20%.
- **The audit table is the watchdog's memory.** Every run writes a row, so the
  reject rate can be trended over time.

## Possible extensions

- Cross-column rules (e.g. `end_date` must follow `start_date`)
- Upsert mode keyed on the primary key instead of plain append
- Trend alerting when the reject rate rises against the `load_runs` history
- Airflow or Prefect wrapper for scheduled feeds
