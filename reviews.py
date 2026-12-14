"""Review decisions on reports (R4.1), stored encrypted in reviews.csv.enc.

Reviews are append-only: a decision is a new row, never an edit, so the history
of who verified what, and when, is kept separately from authorship (as the role
guide requires). The latest review of a report is its current status.

Comments can describe the incident, so the file is encrypted with the same key
as the reports (CSV_ENCRYPTION_KEY, R3.3).
"""
import csv
import io
from datetime import datetime, timezone

from report_csv import write_lock

REVIEW_STATUSES = {
    "verified": "Verified",
    "needs_correction": "Needs correction",
    "rejected": "Rejected",
}
REVIEW_HEADERS = ["incident_id", "status", "comment", "reviewed_by", "reviewed_at"]


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def read_reviews(store):
    """All review rows, oldest first."""
    text = store.read_text()
    if not text:
        return []
    return list(csv.DictReader(io.StringIO(text, newline="")))


def latest_reviews(store):
    """{incident_id: latest review row}"""
    latest = {}
    for row in read_reviews(store):
        latest[row["incident_id"]] = row
    return latest


def append_review(store, incident_id, status, comment, reviewed_by):
    if status not in REVIEW_STATUSES:
        raise ValueError(f"Unknown review status '{status}'.")
    with write_lock(store.path):
        output = io.StringIO(newline="")
        writer = csv.DictWriter(output, fieldnames=REVIEW_HEADERS)
        writer.writeheader()
        writer.writerows(read_reviews(store))
        writer.writerow({
            "incident_id": incident_id,
            "status": status,
            "comment": (comment or "").strip(),
            "reviewed_by": reviewed_by,
            "reviewed_at": now_iso(),
        })
        store.write_text(output.getvalue())
