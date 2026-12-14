"""Web entry points: sign in, capture a report, review it, publish a release, inspect the model.

Every user has a personal account with one or more roles (roles.py, ROLES.md).
Each route checks one permission with @requires(...).
"""
from collections import Counter
from functools import wraps
import os

from flask import Flask, abort, g, render_template, request, redirect, url_for, session, jsonify
from werkzeug.datastructures import MultiDict
from datetime import date, datetime, timezone
from rdflib import URIRef
from urllib.parse import urlsplit
from csv_reports_to_rdf import ReleaseValidationError, validated_graph
import csv
import hashlib
import io
import json
import requests
from secrets import token_urlsafe, compare_digest
from threading import Lock
from hds_mapping import load_profile, project_settings
from hds_model import ModelError, load_active_model
from report_csv import ReportCsvError, read_header, read_records, save_report, write_lock
from schema import validate_and_transform
from deidentify import DeidentificationError, deidentify_row
from encrypted_csv import EncryptedCSV
from reviews import REVIEW_STATUSES, append_review, latest_reviews, now_iso
from roles import (
    INSPECT_MODEL, MANAGE_USERS, RELEASE_DATA, REVIEW_REPORTS, ROLES, SUBMIT_REPORT, VIEW_AGGREGATES,
    VIEW_ALL_REPORTS, VIEW_OWN_REPORTS, has_permission,
)
from users import UserError, UserStore, users_path

# Flask signs session cookies with SECRET_KEY. Keep passwords out of the cookie.
# Startup settings identify the publication server. Users sign in with personal accounts (users.json).
startup = project_settings()
AG_BASE_URL = startup.get("AG_BASE_URL")
AG_REPO = startup.get("AG_REPO")
AG_USER = startup.get("AG_USER")
AG_PASSWORD = startup.get("AG_PASSWORD")

USERS = UserStore(users_path(startup))

# Counts below this number are shown as "<5" to analysts, so that a single
# rare case cannot be singled out (small-count suppression).
SMALL_COUNT_THRESHOLD = 5

# --- HTTPS / TLS settings -------------------------------------------------
# Certificate + key used when Flask serves TLS itself (python app.py).
TLS_CERT_FILE = startup.get("TLS_CERT_FILE")
TLS_KEY_FILE = startup.get("TLS_KEY_FILE")
# Set to 1 when running behind a TLS-terminating reverse proxy (nginx, Render, ...)
# so the X-Forwarded-Proto header is trusted to detect HTTPS.
TRUST_PROXY = startup.get("TRUST_PROXY", "0") == "1"
# Optional CA bundle for verifying upstream servers (e.g. a self-signed AllegroGraph cert).
# Certificate verification is always on; this only changes which CAs are trusted.
UPSTREAM_CA_BUNDLE = startup.get("UPSTREAM_CA_BUNDLE") or True

# The app connects URLs to the functions decorated below. Jinja looks in templates/ for their pages.
app = Flask(__name__)
app.secret_key = startup.get("SECRET_KEY")

if TRUST_PROXY:
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

# Session cookie is only ever sent over HTTPS and is not readable from JS
app.config.update(
    SESSION_COOKIE_SECURE=True,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    PREFERRED_URL_SCHEME="https",
)


@app.before_request
def enforce_https():
    """Redirect any plain-HTTP request to HTTPS (308 keeps POST bodies intact)."""
    if not request.is_secure:
        return redirect(request.url.replace("http://", "https://", 1), code=308)


@app.after_request
def set_security_headers(response):
    """Tell browsers to only ever use HTTPS for this site."""
    response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return response


# Hosts where plain http:// is allowed: traffic to them never leaves this machine
# (e.g. the local AllegroGraph started by scripts/start_local_allegrograph.py).
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


def require_https(url, service_name):
    """Refuse to talk to an upstream service over anything other than HTTPS.

    Exception: http:// to this machine itself (loopback), for local development.
    """
    parsed = urlsplit(url or "")
    if parsed.scheme.lower() == "https":
        return url
    if parsed.scheme.lower() == "http" and parsed.hostname in LOOPBACK_HOSTS:
        return url
    raise ValueError(f"{service_name} URL must use https:// (got: {url!r})")


# Reports are stored encrypted at rest (Fernet, R3.3). Plaintext only exists in memory.
LEGACY_PLAINTEXT_CSV = "reports.csv"
CSV_FILE = "reports.csv.enc"
REVIEWS_FILE = "reviews.csv.enc"
_store = None
_review_store = None
_store_lock = Lock()


def report_store():
    """Return the encrypted report store, opening it on first use.

    Opening it lazily keeps importing this module free of side effects (tests,
    tooling). The first use also encrypts an old plaintext reports.csv once and
    removes it, holding the same writer lock as save_report so no report saved
    by another worker in the meantime can be overwritten.
    """
    global _store
    with _store_lock:
        if _store is None:
            store = EncryptedCSV(CSV_FILE, startup.get("CSV_ENCRYPTION_KEY"))
            with write_lock(store.path):
                if store.migrate_plaintext(LEGACY_PLAINTEXT_CSV):
                    print(f"Encrypted {LEGACY_PLAINTEXT_CSV} -> {CSV_FILE} and removed the plaintext file.")
            _store = store
    return _store


def review_store():
    """Return the encrypted store of review decisions (same key as the reports)."""
    global _review_store
    with _store_lock:
        if _review_store is None:
            _review_store = EncryptedCSV(REVIEWS_FILE, startup.get("CSV_ENCRYPTION_KEY"))
    return _review_store


def read_report_rows():
    """All stored reports as dictionaries (decrypted in memory only)."""
    text = report_store().read_text()
    if not text:
        return [], []
    # strict raises on malformed quoting; newline="" lets csv handle quoted line breaks.
    reader = csv.reader(io.StringIO(text, newline=""), strict=True)
    headers = read_header(reader)
    return headers, list(read_records(reader, headers))

def form_version(profile):
    """Return a fingerprint of the field configuration to detect a form left open across an edit."""
    # A configuration edit can change the meaning of an existing form field.
    content = json.dumps(profile, sort_keys=True).encode("utf-8")
    # Hash stable JSON bytes so the same field definitions give the same identifier on every worker.
    return hashlib.sha256(content).hexdigest()


@app.before_request
def load_current_user():
    """Look the user up on every request, so deactivating an account or
    changing roles takes effect immediately."""
    g.user = None
    username = session.get("username")
    if username:
        user = USERS.get(username)
        if user and user.get("active"):
            g.user = user
        else:
            session.clear()


def wants_json():
    return request.method == "POST" or request.headers.get("X-Requested-With") == "XMLHttpRequest"


def requires(permission):
    """Route decorator: only users whose roles grant this permission get in."""
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if g.user is None:
                if wants_json():
                    return jsonify(success=False, message="Please log in."), 401
                return redirect(url_for("login"))
            if not has_permission(g.user, permission):
                if wants_json():
                    return jsonify(success=False, message="Your role does not allow this."), 403
                abort(403)
            return view(*args, **kwargs)
        return wrapped
    return decorator


def can(permission):
    return has_permission(g.get("user"), permission)


@app.context_processor
def inject_helpers():
    # Lets templates show only the menu items and buttons a user may use
    return {"current_user": g.get("user"), "can": can, "ROLES": ROLES}


def home_for(user):
    for permission, endpoint in [
        (SUBMIT_REPORT, "form"),
        (VIEW_ALL_REPORTS, "reports"),
        (VIEW_AGGREGATES, "analysis"),
        (MANAGE_USERS, "admin_users"),
        (INSPECT_MODEL, "ontology_browser"),
    ]:
        if has_permission(user, permission):
            return url_for(endpoint)
    return url_for("logout")


@app.route("/", methods=["GET", "POST"])
def login():
    """Show the sign-in page on GET. On POST, check the account and send the user to their start page."""
    if request.method == "POST":
        user = USERS.authenticate(request.form.get("username"), request.form.get("password"))
        if user is None:
            return render_template("login.html", error=True), 401
        # A fresh session on every sign-in; only the username is stored in the signed cookie.
        session.clear()
        session["username"] = user["username"]
        return redirect(home_for(user))
    if g.user:
        return redirect(home_for(g.user))
    return render_template("login.html", no_users=USERS.is_empty())


@app.errorhandler(403)
def forbidden(_):
    return render_template("error.html", message="Your role does not give access to this page."), 403


@app.post("/ontology/refresh", endpoint="refresh_ontology")
@app.get("/ontology")
@requires(INSPECT_MODEL)
def ontology_browser():
    """Show the configured fields and original Turtle sources to a signed-in administrator."""
    # Both routes render the same snapshot. A POST from the refresh button also
    # requires a token from this signed session before bypassing the timer.
    refresh = request.method == "POST"
    token = session.get("refresh_token")
    if refresh:
        submitted = request.form.get("token", "")
        if not token or not compare_digest(submitted.encode(), token.encode()):
            return "Invalid refresh request.", 403
    # Create a token on the first page visit; a third-party form cannot read the signed-in page.
    elif not token:
        session["refresh_token"] = token_urlsafe(24)
    try:
        profile = load_profile()
        active = load_active_model(profile, force=refresh)
        # Native HTML disclosures let the administrator inspect the original vocabulary and rules on demand.
        # RDFLib renders each source separately as Turtle, including its classes, concepts and relations.
        sources = {}
        for label, graph in active.sources.items():
            sources[label] = graph.serialize(format="turtle")
        page = render_template("ontology.html", active=active, profile=profile, sources=sources,
                               sections=group_fields(profile))
    except ModelError as exc:
        page = render_template("ontology.html", error=str(exc))
        return page, 422, {"Cache-Control": "no-store"}
    except Exception:
        app.logger.exception("Could not load the field configuration or model")
        page = render_template("ontology.html", error="Cannot read the configured model or fields. Check the server log.")
        return page, 422, {"Cache-Control": "no-store"}
    # A shared computer should not keep the administrator's page in its browser cache.
    return page, 200, {"Cache-Control": "no-store"}


def group_fields(profile):
    """Group configured fields in file order for the reporting form and administrator overview."""
    sections = {}
    for name, field in profile["fields"].items():
        # A presentation section can differ from the RDF entity, for example report dates on the incident.
        section = field.get("section") or field["entity"]
        if section not in sections:
            sections[section] = {}
        sections[section][name] = field
    return sections


@app.template_filter("utc_time")
def utc_time(timestamp):
    """Format a Unix time for the status panel; a local-only model has no remote check time."""
    if not timestamp:
        return "Unavailable"
    return datetime.fromtimestamp(timestamp, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def possible_authors():
    """Active users of the same organisation who can author a record."""
    org = g.user.get("org_id", "")
    return [
        u for u in USERS.all()
        if u["active"] and u.get("org_id", "") == org
        and (has_permission(u, SUBMIT_REPORT) or has_permission(u, REVIEW_REPORTS))
    ]


@app.route("/form")
@requires(SUBMIT_REPORT)
def form():
    """Render the configured fields for a signed-in collector in section order."""
    try:
        profile = load_profile()
        return render_template("form.html", sections=group_fields(profile), section_options=profile["sections"],
                               today=date.today().isoformat(), version=form_version(profile),
                               authors=possible_authors())
    except (OSError, KeyError, ValueError):
        app.logger.exception("Could not read the field configuration")
        return "Reporting configuration unavailable.", 422


def is_own(report, username):
    return username in (report.get("entered_by"), report.get("authored_by"))


@app.route("/reviewer")
def reviewer():
    # Old address, kept so existing bookmarks still work
    return redirect(url_for("reports"))


@app.route("/reports")
def reports():
    """Collectors see the reports they entered or authored; reviewers and stewards see all, with review status."""
    if g.user is None:
        return redirect(url_for("login"))
    if can(VIEW_ALL_REPORTS):
        scope = "all"
    elif can(VIEW_OWN_REPORTS):
        scope = "own"
    else:
        abort(403)
    try:
        headers, rows = read_report_rows()
        reviews = latest_reviews(review_store())
    except (RuntimeError, ReportCsvError):
        app.logger.exception("Could not decrypt the reports")
        return "Cannot decrypt the stored reports. Check CSV_ENCRYPTION_KEY.", 500
    except csv.Error:
        return "Cannot display this CSV. Check the header and row widths.", 409

    username = g.user["username"]
    if scope == "own":
        rows = [r for r in rows if is_own(r, username)]
    for row in rows:
        review = reviews.get(row.get("incident_id"), {})
        row["_status"] = review.get("status", "")
        row["_reviewed_by"] = review.get("reviewed_by", "")
        row["_comment"] = review.get("comment", "")
        row["_own"] = is_own(row, username)
    return render_template("reviewer.html", headers=headers, rows=rows, scope=scope, statuses=REVIEW_STATUSES)


@app.route("/reports/<incident_id>/review", methods=["POST"])
@requires(REVIEW_REPORTS)
def review_report(incident_id):
    """Record a reviewer's decision. Nobody reviews a record they entered or authored (four-eyes)."""
    try:
        _, rows = read_report_rows()
    except (RuntimeError, ReportCsvError, csv.Error):
        app.logger.exception("Could not read the reports")
        return jsonify(success=False, message="Cannot read the stored reports."), 500
    report = next((r for r in rows if r.get("incident_id") == incident_id), None)
    if report is None:
        return jsonify(success=False, message="Report not found."), 404
    if is_own(report, g.user["username"]):
        return jsonify(success=False, message="You cannot review a report you entered or authored."), 403

    status = request.form.get("status", "")
    comment = request.form.get("comment", "")
    if status not in REVIEW_STATUSES:
        return jsonify(success=False, message="Unknown review status."), 400
    if status != "verified" and not comment.strip():
        return jsonify(success=False, message="Please explain what needs to change."), 400
    try:
        append_review(review_store(), incident_id, status, comment, g.user["username"])
    except ReportCsvError as exc:
        return jsonify(success=False, message=str(exc)), 409
    return jsonify(success=True, message=f"{incident_id} marked as {REVIEW_STATUSES[status].lower()}.")


@app.route("/submit", methods=["POST"])
@requires(SUBMIT_REPORT)
def submit():
    """Validate posted form controls and save one report. Return JSON with a success flag or field errors."""

    try:
        profile = load_profile()
    except Exception:
        app.logger.exception("Could not read the field configuration")
        return jsonify(success=False, message="Reporting configuration unavailable."), 422
    # Reject a stale form before interpreting its values with a newer configuration.
    version = request.args.get("schema")
    if version is not None and version != form_version(profile):
        return jsonify(success=False, message="The field configuration has changed. Reload the form before submitting."), 409

    # The record author is chosen from a list of colleagues, not a configured field.
    submitted = MultiDict(request.form)
    author = submitted.pop("authored_by", "").strip() or g.user["username"]
    # request.form can contain several values for one name. The validator checks that before saving.
    record, errors = validate_and_transform(submitted, profile["fields"])
    if author not in {u["username"] for u in possible_authors()}:
        errors.append("Record author must be an active user of your organisation.")
    if errors:
        return jsonify(success=False, message="Validation failed", errors=errors), 400

    # Provenance comes from the login, never from the form (R4.1).
    record["entered_by"] = g.user["username"]
    record["entered_at"] = now_iso()
    record["authored_by"] = author
    if g.user.get("org_id"):
        record["org_id"] = g.user["org_id"]
    try:
        save_report(report_store(), record, profile["fields"])
    except ReportCsvError as exc:
        return jsonify(success=False, message=str(exc)), 409
    except (csv.Error, UnicodeError):
        return jsonify(success=False, message="The existing CSV has invalid quoting, field size or encoding."), 409
    except (OSError, RuntimeError):
        app.logger.exception("Could not save report CSV")
        return jsonify(success=False, message="Could not save the report. Check the file and retry."), 503

    # The browser reads this JSON result without navigating away from the form.
    return jsonify({"success": True, "message": f"Report {record['incident_id']} submitted successfully."})

@app.route("/logout")
def logout():
    """Clear the signed session, including the user and refresh token, and return to sign-in."""
    session.clear()
    return redirect(url_for("login"))

def only_verified(csv_text, verified_ids):
    """Keep the header and the rows whose latest review is "verified"."""
    if not csv_text:
        return csv_text, 0
    reader = csv.reader(io.StringIO(csv_text, newline=""), strict=True)
    headers = read_header(reader)
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(headers)
    released = 0
    for row in read_records(reader, headers):
        if row["incident_id"] in verified_ids:
            writer.writerow([row[h] for h in headers])
            released += 1
    return output.getvalue(), released


@app.route("/convert_and_upload_allegrograph", methods=["POST"])
@requires(RELEASE_DATA)
def convert_and_upload_allegrograph():
    """Validate the verified reports and replace the configured named graph. Return a JSON status to the steward."""

    settings = project_settings()
    graph_name = settings.get("AG_RELEASE_GRAPH")
    if not all([AG_BASE_URL, AG_REPO, AG_USER, AG_PASSWORD, graph_name]):
        return jsonify(success=False, message="Configure AllegroGraph and AG_RELEASE_GRAPH."), 500
    try:
        if not urlsplit(graph_name).scheme:
            raise ValueError("Expected an absolute graph IRI")
        # n3() quotes the absolute identifier as a SPARQL graph name, e.g. <urn:demo>.
        target = URIRef(graph_name).n3()
    except Exception:
        return jsonify(success=False, message="Invalid release graph IRI."), 500

    # The AllegroGraph API is only reached over HTTPS (or loopback during development).
    try:
        require_https(AG_BASE_URL, "AllegroGraph")
    except ValueError as exc:
        return jsonify(success=False, message=str(exc)), 500

    try:
        release_csv = settings.get("SAFELINE_RELEASE_CSV")
        if release_csv:
            # Explicit override: a plaintext CSV chosen by the operator.
            with open(release_csv, newline="", encoding="utf-8-sig") as source:
                csv_text = source.read()
        else:
            # Default: the encrypted reports, decrypted in memory only.
            csv_text = report_store().read_text()
        # Only verified reports are released (R4.1).
        verified = {i for i, r in latest_reviews(review_store()).items() if r.get("status") == "verified"}
        csv_text, released = only_verified(csv_text, verified)
        if not released:
            return jsonify(success=False, message="There are no verified reports to release."), 422
        # Every row is de-identified before conversion (R3.4); fails closed without DEID_KEY.
        graph = validated_graph(csv_text, for_allegrograph=True)
    except (ReleaseValidationError, ModelError, DeidentificationError, ReportCsvError) as exc:
        return jsonify(success=False, message=str(exc)), 422
    except Exception:
        return jsonify(success=False, message="Model loading, conversion or validation failed."), 422

    # The API belongs to /repositories; /webview is the AllegroGraph administration page.
    base_url = AG_BASE_URL.rstrip("/").removesuffix("/webview")
    url = f"{base_url}/repositories/{AG_REPO}"
    # N-Triples writes each subject, property and value on one line. Send the two
    # SPARQL operations in a single update to replace only this named release.
    triples = graph.serialize(format="nt")
    update = f"CLEAR SILENT GRAPH {target}; INSERT DATA {{ GRAPH {target} {{ {triples} }} }}"
    try:
        # Send the query and credentials to the configured repository; bound the time the reviewer waits.
        # verify: TLS certificate is always checked. allow_redirects=False so a
        # redirect can never silently downgrade the upload (and credentials) to HTTP.
        response = requests.post(url, data={"query": update, "infer": "false"},
                                 auth=(AG_USER, AG_PASSWORD), timeout=20,
                                 verify=UPSTREAM_CA_BUNDLE, allow_redirects=False)
        # Turn an HTTP error response into the same error path as a connection failure.
        response.raise_for_status()
        # Redirects are not followed, and raise_for_status ignores them: a 3xx means nothing was stored.
        if response.status_code >= 300:
            raise requests.exceptions.HTTPError(f"Unexpected redirect {response.status_code}")
    except requests.exceptions.RequestException:
        return jsonify(success=False, message="AllegroGraph release request failed."), 502
    return jsonify(success=True, message=f"{released} verified report(s) de-identified and uploaded to AllegroGraph.")


# ---------------------------------------------------------------------------
# Analyst: de-identified aggregates only
# ---------------------------------------------------------------------------

AGGREGATE_FIELDS = [
    ("violence_type", "Type of violence"),
    ("state", "State / region"),
    ("incident_date", "Month of incident"),
    ("victim_age", "Victim age group"),
    ("victim_gender", "Victim gender"),
    ("reporting_delay", "Reporting delay"),
]


def suppress(count):
    return f"<{SMALL_COUNT_THRESHOLD}" if 0 < count < SMALL_COUNT_THRESHOLD else str(count)


@app.route("/analysis")
@requires(VIEW_AGGREGATES)
def analysis():
    """Counts of verified reports, after the same de-identification as a release."""
    try:
        _, rows = read_report_rows()
        reviews = latest_reviews(review_store())
    except (RuntimeError, ReportCsvError, csv.Error):
        app.logger.exception("Could not read the reports")
        return "Cannot read the stored reports.", 500
    verified = [r for r in rows if reviews.get(r.get("incident_id"), {}).get("status") == "verified"]
    # Identifiers are never shown here, so a throwaway pseudonym key is enough.
    key = os.urandom(32)
    deidentified = [deidentify_row(r, key) for r in verified]

    tables = []
    for field, label in AGGREGATE_FIELDS:
        counts = Counter(row.get(field) or "Not recorded" for row in deidentified)
        tables.append({
            "label": label,
            "rows": [(value, suppress(n)) for value, n in sorted(counts.items(), key=lambda x: (-x[1], x[0]))],
        })
    return render_template("analysis.html", total=suppress(len(deidentified)), tables=tables,
                           threshold=SMALL_COUNT_THRESHOLD)


# ---------------------------------------------------------------------------
# Administrator: accounts and roles
# ---------------------------------------------------------------------------

@app.route("/admin/users", methods=["GET", "POST"])
@requires(MANAGE_USERS)
def admin_users():
    message, error = None, None
    if request.method == "POST":
        action = request.form.get("action")
        username = request.form.get("username", "").strip().lower()
        roles = request.form.getlist("roles")
        try:
            if action == "add":
                USERS.add(username, request.form.get("password", ""), roles,
                          org_id=request.form.get("org_id", ""),
                          full_name=request.form.get("full_name", ""))
                message = f"User '{username}' created."
            elif action == "set_roles":
                if username == g.user["username"] and "admin" not in roles:
                    raise UserError("You cannot remove your own administrator role.")
                USERS.set_roles(username, roles)
                message = f"Roles of '{username}' updated."
            elif action in ("activate", "deactivate"):
                if username == g.user["username"]:
                    raise UserError("You cannot deactivate your own account.")
                USERS.set_active(username, action == "activate")
                message = f"User '{username}' {action}d."
            elif action == "reset_password":
                USERS.set_password(username, request.form.get("password", ""))
                message = f"Password of '{username}' changed."
            else:
                raise UserError("Unknown action.")
        except UserError as exc:
            error = str(exc)
    return render_template("admin_users.html", users=USERS.all(), message=message, error=error)

if __name__ == "__main__":
    # Fail fast on a missing or wrong CSV_ENCRYPTION_KEY, and migrate an old plaintext file now.
    report_store()
    if TLS_CERT_FILE and TLS_KEY_FILE:
        ssl_context = (TLS_CERT_FILE, TLS_KEY_FILE)
    else:
        # Local development only: throwaway self-signed cert (needs the 'cryptography' package).
        print("WARNING: TLS_CERT_FILE/TLS_KEY_FILE not set, using a temporary self-signed certificate.")
        ssl_context = "adhoc"
    app.run(debug=False, ssl_context=ssl_context)