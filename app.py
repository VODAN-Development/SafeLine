"""Web entry points: sign in, capture a report, inspect the model or publish a release."""
from flask import Flask, g, render_template, request, redirect, url_for, session, jsonify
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
from report_csv import (ReportCsvError, delete_report, read_header, read_records, save_report, update_report,
                        write_lock)
from schema import validate_and_transform
from deidentify import DeidentificationError
from encrypted_csv import EncryptedCSV

# Flask signs session cookies with SECRET_KEY. Keep passwords out of the cookie.
# Startup settings give each role its own password and identify the publication server.
startup = project_settings()
AG_BASE_URL = startup.get("AG_BASE_URL")
AG_REPO = startup.get("AG_REPO")
AG_USER = startup.get("AG_USER")
AG_PASSWORD = startup.get("AG_PASSWORD")

REPORTER_PASS = startup.get("REPORTER_PASSWORD")
REVIEWER_PASS = startup.get("REVIEWER_PASSWORD")
ADMIN_PASS = startup.get("ADMIN_PASSWORD")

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
_store = None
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

def form_version(profile):
    """Return a fingerprint of the field configuration to detect a form left open across an edit."""
    # A configuration edit can change the meaning of an existing form field.
    content = json.dumps(profile, sort_keys=True).encode("utf-8")
    # Hash stable JSON bytes so the same field definitions give the same identifier on every worker.
    return hashlib.sha256(content).hexdigest()


@app.route("/", methods=["GET", "POST"])
def login():
    """Show the role selector on GET. On POST, check the selected password and redirect a signed-in user."""
    # GET displays the page. POST carries the role and password as named form controls.
    if request.method == "POST":
        role = request.form.get("role")
        password = request.form.get("password")

        # Each role maps to a server-side credential and the name of its landing route.
        roles = {"reporter": (REPORTER_PASS, "form"), "reviewer": (REVIEWER_PASS, "reviewer"),
                 "admin": (ADMIN_PASS, "ontology_browser")}
        if role in roles:
            expected, endpoint = roles[role]
            if expected and password == expected:
                # Flask signs the session on the response. The next request can trust this role; the password stays here.
                session["role"] = role
                return redirect(url_for(endpoint))
    return render_template("login.html", error=request.method == "POST", admin_enabled=bool(ADMIN_PASS))


@app.post("/ontology/refresh", endpoint="refresh_ontology")
@app.get("/ontology")
def ontology_browser():
    """Show the configured fields and original Turtle sources to a signed-in administrator."""
    if not ADMIN_PASS or session.get("role") != "admin":
        return "Administrator access required.", 403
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


@app.template_global()
def stored(name, field):
    """Value of a stored report for the edit form; older rows mark a missing number as e.g. "None"."""
    report = g.get("editing_report") or {}
    value = report.get(name, "")
    return "" if value == field.get("legacyMissing") else value


@app.template_filter("utc_time")
def utc_time(timestamp):
    """Format a Unix time for the status panel; a local-only model has no remote check time."""
    if not timestamp:
        return "Unavailable"
    return datetime.fromtimestamp(timestamp, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


@app.route("/form")
def form():
    """Render the configured fields for a signed-in reporter in section order."""
    if session.get("role") != "reporter":
        return redirect(url_for("login"))
    try:
        profile = load_profile()
        return render_template("form.html", sections=group_fields(profile), section_options=profile["sections"],
                               today=date.today().isoformat(), version=form_version(profile),
                               action=url_for("submit", schema=form_version(profile)))
    except (OSError, KeyError, ValueError):
        app.logger.exception("Could not read the field configuration")
        return "Reporting configuration unavailable.", 422


@app.route("/reviewer")
def reviewer():
    """Show the signed-in reviewer the current CSV header and values, including historical columns."""
    if session.get("role") != "reviewer":
        return redirect(url_for("login"))

    rows = []
    headers = []
    try:
        # Decrypted in memory only
        text = report_store().read_text()
    except (RuntimeError, ReportCsvError):
        app.logger.exception("Could not decrypt the reports")
        return "Cannot decrypt the stored reports. Check CSV_ENCRYPTION_KEY.", 500
    if text:
        try:
            # strict raises on malformed quoting; newline="" lets csv handle quoted line breaks.
            reader = csv.reader(io.StringIO(text, newline=""), strict=True)
            headers = read_header(reader)
            rows = list(read_records(reader, headers))
        except (ReportCsvError, csv.Error):
            return "Cannot display this CSV. Check the header and row widths.", 409
    return render_template("reviewer.html", headers=headers, rows=rows)


@app.route("/submit", methods=["POST"])
def submit():
    """Validate posted form controls and save one report. Return JSON with a success flag or field errors."""
    if session.get("role") != "reporter":
        return jsonify({"success": False, "message": "Unauthorized"}), 403

    try:
        profile = load_profile()
    except Exception:
        app.logger.exception("Could not read the field configuration")
        return jsonify(success=False, message="Reporting configuration unavailable."), 422
    # Reject a stale form before interpreting its values with a newer configuration.
    version = request.args.get("schema")
    if version is not None and version != form_version(profile):
        return jsonify(success=False, message="The field configuration has changed. Reload the form before submitting."), 409

    # request.form can contain several values for one name. The validator checks that before saving.
    record, errors = validate_and_transform(request.form, profile["fields"])
    if errors:
        return jsonify(success=False, message="Validation failed", errors=errors), 400
    try:
        incident_id = save_report(report_store(), record, profile["fields"])
    except ReportCsvError as exc:
        return jsonify(success=False, message=str(exc)), 409
    except (csv.Error, UnicodeError):
        return jsonify(success=False, message="The existing CSV has invalid quoting, field size or encoding."), 409
    except (OSError, RuntimeError):
        app.logger.exception("Could not save report CSV")
        return jsonify(success=False, message="Could not save the report. Check the file and retry."), 503

    # The browser reads this JSON result without navigating away from the form.
    return jsonify(success=True, message=f"Report {incident_id} submitted successfully.", incident_id=incident_id)


def find_report(incident_id):
    """Return the stored report with this ID as a dictionary, or None."""
    text = report_store().read_text()
    if not text:
        return None
    reader = csv.reader(io.StringIO(text, newline=""), strict=True)
    headers = read_header(reader)
    return next((row for row in read_records(reader, headers) if row["incident_id"] == incident_id), None)


@app.get("/reviewer/reports/<incident_id>/edit")
def edit_report(incident_id):
    """Show a stored report in the reporting form so the reviewer can correct it."""
    if session.get("role") != "reviewer":
        return redirect(url_for("login"))
    try:
        profile = load_profile()
        report = find_report(incident_id)
    except (RuntimeError, ReportCsvError, csv.Error):
        app.logger.exception("Could not read the reports")
        return "Cannot read the stored reports.", 500
    except (OSError, KeyError, ValueError):
        app.logger.exception("Could not read the field configuration")
        return "Reporting configuration unavailable.", 422
    if report is None:
        return "Report not found.", 404
    g.editing_report = report
    return render_template("form.html", sections=group_fields(profile), section_options=profile["sections"],
                           today=date.today().isoformat(), version=form_version(profile), report=report,
                           action=url_for("save_edited_report", incident_id=incident_id, schema=form_version(profile)))


@app.post("/reviewer/reports/<incident_id>/edit")
def save_edited_report(incident_id):
    """Validate the corrected form and replace the report's values. The ID and server-set fields stay."""
    if session.get("role") != "reviewer":
        return jsonify(success=False, message="Unauthorized"), 403
    try:
        profile = load_profile()
    except Exception:
        app.logger.exception("Could not read the field configuration")
        return jsonify(success=False, message="Reporting configuration unavailable."), 422
    version = request.args.get("schema")
    if version is not None and version != form_version(profile):
        return jsonify(success=False, message="The field configuration has changed. Reload the form before saving."), 409

    fields = profile["fields"]
    record, errors = validate_and_transform(request.form, fields)
    if errors:
        return jsonify(success=False, message="Validation failed", errors=errors), 400
   
    changes = {name: record.get(name, "") for name, field in fields.items() if field.get("visible", True)}
    try:
        update_report(report_store(), incident_id, changes, fields)
    except ReportCsvError as exc:
        status = 404 if str(exc) == "Report not found." else 409
        return jsonify(success=False, message=str(exc)), status
    except (csv.Error, UnicodeError):
        return jsonify(success=False, message="The existing CSV has invalid quoting, field size or encoding."), 409
    except (OSError, RuntimeError):
        app.logger.exception("Could not update report CSV")
        return jsonify(success=False, message="Could not save the changes. Check the file and retry."), 503
    return jsonify(success=True, message=f"Report {incident_id} updated. AllegroGraph changes at the next upload.")


@app.post("/reviewer/reports/<incident_id>/delete")
def remove_report(incident_id):
    """Delete one report from the encrypted store."""
    if session.get("role") != "reviewer":
        return jsonify(success=False, message="Unauthorized"), 403
    try:
        delete_report(report_store(), incident_id, load_profile()["fields"])
    except ReportCsvError as exc:
        status = 404 if str(exc) == "Report not found." else 409
        return jsonify(success=False, message=str(exc)), status
    except (csv.Error, UnicodeError):
        return jsonify(success=False, message="The existing CSV has invalid quoting, field size or encoding."), 409
    except (OSError, RuntimeError, KeyError, ValueError):
        app.logger.exception("Could not delete from report CSV")
        return jsonify(success=False, message="Could not delete the report. Check the file and retry."), 503
    app.logger.info("Report %s deleted by the reviewer", incident_id)
    return jsonify(success=True, message=f"Report {incident_id} deleted. AllegroGraph changes at the next upload.")

@app.route("/logout")
def logout():
    """Clear the signed session, including its role and refresh token, and return to sign-in."""
    session.clear()
    return redirect(url_for("login"))

@app.route("/convert_and_upload_allegrograph", methods=["POST"])
def convert_and_upload_allegrograph():
    """Validate the selected release CSV and replace the configured named graph. Return a JSON status to the reviewer."""
    if session.get("role") != "reviewer":
        return jsonify({"success": False, "message": "Unauthorized"}), 403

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
    return jsonify(success=True, message="Validated release uploaded to AllegroGraph.")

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