"""Read report columns by name; add, edit or delete reports by rewriting the complete encrypted CSV."""
import csv
import io
import re
from contextlib import contextmanager
from datetime import date

# Prefix of generated incident IDs when a report has no organisation.
DEFAULT_ID_PREFIX = "SL"


class ReportCsvError(ValueError):
    """A report file cannot be safely read or updated."""


def read_header(reader, properties=None):
    """Return unique column names from a CSV reader. If properties are supplied, reject unapproved columns."""
    # Consume the header once so the following iteration starts at the first report.
    columns = next(reader, [])
    if "incident_id" not in columns:
        raise ReportCsvError("Missing incident_id column.")
    seen = set()
    for position, column in enumerate(columns, start=1):
        if column in seen:
            raise ReportCsvError(f"Duplicate CSV column at position {position}.")
        # Publication and saving supply the allowlist. The reviewer can still inspect an older file.
        if properties is not None and column not in properties:
            raise ReportCsvError(f"Unrecognized or unapproved CSV column at position {position}.")
        seen.add(column)
    return columns


def read_records(reader, columns):
    """Yield each CSV row as a dictionary using the given columns. Reject short or long rows before pairing cells."""
    for cells in reader:
        if not cells:
            continue
        if len(cells) != len(columns):
            raise ReportCsvError(f"CSV line {reader.line_num} has {len(cells)} values for {len(columns)} columns.")
        # Pair by header name after the width check so zip cannot truncate surplus cells.
        yield dict(zip(columns, cells))


@contextmanager
def write_lock(path):
    """Hold the writer lock for path across Flask workers on both Windows and Linux."""
    lock = path.with_name(path.name + ".lock")
    try:
        # Exclusive creation succeeds for exactly one writer; a second request gets a retryable conflict.
        lock.touch(exist_ok=False)
    except FileExistsError:
        raise ReportCsvError("Another report is being saved. Please retry.") from None
    try:
        yield
    finally:
        lock.unlink()


def _csv_cell(value):
    """CSV is text. Use the same lowercase boolean spelling understood by the form and RDF converter."""
    if isinstance(value, bool):
        return str(value).lower()
    return value


def _rewrite(store, properties, change):
    """Decrypt the CSV, let change() edit the list of rows, then re-encrypt the complete file.

    Runs under the writer lock. The CSV is rebuilt in memory under today's header
    (absent historical columns become blanks); plaintext never touches the disk.
    If any old row is malformed, or change() raises, the stored file is untouched.
    """
    with write_lock(store.path):
        rows = []
        previous_text = store.read_text()
        if previous_text:
            reader = csv.reader(io.StringIO(previous_text, newline=""), strict=True)
            columns = read_header(reader, properties)
            rows = list(read_records(reader, columns))
        result = change(rows)
        output = io.StringIO(newline="")
        writer = csv.DictWriter(output, fieldnames=list(properties))
        writer.writeheader()
        for row in rows:
            writer.writerow({column: _csv_cell(value) for column, value in row.items()})
        # Only a complete CSV is encrypted and atomically replaces the stored file.
        store.write_text(output.getvalue())
        return result


def id_prefix(org_id):
    """Organisation part of a generated incident ID: letters and digits only, upper case, at most 10."""
    prefix = re.sub(r"[^A-Za-z0-9]", "", org_id or "").upper()[:10]
    return prefix or DEFAULT_ID_PREFIX


def next_incident_id(rows, org_id, year):
    """Next free ID for this organisation and year, e.g. KCEI-2026-0007.

    The number counts per organisation and year. It is one higher than the highest
    number already used, so a deleted report never causes its ID to be reused.
    """
    stem = f"{id_prefix(org_id)}-{year}-"
    pattern = re.compile(re.escape(stem) + r"(\d+)$")
    used = [int(m.group(1)) for row in rows if (m := pattern.match(row.get("incident_id", "")))]
    return f"{stem}{max(used, default=0) + 1:04d}"


def save_report(store, record, properties):
    """Add record to the encrypted store and return its incident ID.

    Without an incident_id, the next ID for the report's organisation is assigned
    here, under the writer lock, so two reports saved at once never get the same ID.
    """
    def add(rows):
        if not record.get("incident_id"):
            record["incident_id"] = next_incident_id(rows, record.get("org_id"), date.today().year)
        if any(row["incident_id"] == record["incident_id"] for row in rows):
            raise ReportCsvError("This incident ID already exists.")
        rows.append(record.copy())
        return record["incident_id"]
    return _rewrite(store, properties, add)


def update_report(store, incident_id, changes, properties):
    """Replace the given fields of one stored report. The incident ID itself never changes."""
    def update(rows):
        for row in rows:
            if row["incident_id"] == incident_id:
                row.update({k: v for k, v in changes.items() if k != "incident_id"})
                return
        raise ReportCsvError("Report not found.")
    _rewrite(store, properties, update)


def delete_report(store, incident_id, properties):
    """Remove one report from the encrypted store."""
    def delete(rows):
        remaining = [row for row in rows if row["incident_id"] != incident_id]
        if len(remaining) == len(rows):
            raise ReportCsvError("Report not found.")
        rows[:] = remaining
    _rewrite(store, properties, delete)
