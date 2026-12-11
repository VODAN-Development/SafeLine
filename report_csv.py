"""Read report columns by name and save a complete CSV before replacing the old one."""
import csv
import io
from contextlib import contextmanager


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


def save_report(store, record, properties):
    """Write record under the configured column names in properties to the encrypted store.

    The CSV is decrypted, rebuilt and re-encrypted in memory; plaintext never touches the disk.
    The store is replaced only after every old row has been preserved.
    """
    with write_lock(store.path):
        output = io.StringIO(newline="")
        writer = csv.DictWriter(output, fieldnames=list(properties))
        # DictWriter fills absent historical columns with blanks and follows today's
        # header order, even when the previous CSV used a different order.
        writer.writeheader()
        previous_text = store.read_text()
        if previous_text:
            reader = csv.reader(io.StringIO(previous_text, newline=""), strict=True)
            columns = read_header(reader, properties)
            # Copy one record at a time. If any row is malformed, the stored CSV is still untouched.
            for previous in read_records(reader, columns):
                if previous["incident_id"] == record["incident_id"]:
                    raise ReportCsvError("This incident ID already exists.")
                writer.writerow(previous)
        row = record.copy()
        for column, value in row.items():
            if isinstance(value, bool):
                # CSV is text. Use the same lowercase boolean spelling understood by the form and RDF converter.
                row[column] = str(value).lower()
        writer.writerow(row)
        # Only a complete CSV is encrypted and atomically replaces the stored file.
        store.write_text(output.getvalue())
