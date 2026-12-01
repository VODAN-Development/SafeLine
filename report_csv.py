"""Read report columns by name and save a complete CSV before replacing the old one."""
import csv
from pathlib import Path
from tempfile import NamedTemporaryFile


class ReportCsvError(ValueError):
    """A report file cannot be safely read or updated."""


def read_header(reader, properties=None):
    columns = next(reader, [])
    if "incident_id" not in columns:
        raise ReportCsvError("Missing incident_id column.")
    seen = set()
    for position, column in enumerate(columns, start=1):
        if column in seen:
            raise ReportCsvError(f"Duplicate CSV column at position {position}.")
        if properties is not None and column not in properties:
            raise ReportCsvError(f"Unrecognized or unapproved CSV column at position {position}.")
        seen.add(column)
    return columns


def read_records(reader, columns):
    for cells in reader:
        if not cells:
            continue
        if len(cells) != len(columns):
            raise ReportCsvError(f"CSV line {reader.line_num} has {len(cells)} values for {len(columns)} columns.")
        yield dict(zip(columns, cells))


def save_report(filename, record, properties):
    path = Path(filename)
    # Serialize writers across Flask workers on both Windows and Linux.
    lock = path.with_name(path.name + ".lock")
    try:
        lock.touch(exist_ok=False)
    except FileExistsError:
        raise ReportCsvError("Another report is being saved. Please retry.") from None

    temporary = None
    try:
        with NamedTemporaryFile(mode="w", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp",
                                encoding="utf-8", newline="", delete=False) as output:
            temporary = Path(output.name)
            writer = csv.DictWriter(output, fieldnames=list(properties))
            writer.writeheader()
            if path.exists() and path.stat().st_size:
                with path.open(newline="", encoding="utf-8-sig") as source:
                    reader = csv.reader(source, strict=True)
                    columns = read_header(reader, properties)
                    for previous in read_records(reader, columns):
                        if previous["incident_id"] == record["incident_id"]:
                            raise ReportCsvError("This incident ID already exists.")
                        writer.writerow(previous)
            row = record.copy()
            for column, value in row.items():
                if isinstance(value, bool):
                    row[column] = str(value).lower()
            writer.writerow(row)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        lock.unlink()
