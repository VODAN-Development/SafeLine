"""Web entry points: sign in, capture a report, inspect the model or publish a release."""
from flask import Flask, render_template, request, redirect, url_for, session, jsonify
from datetime import date, datetime, timezone
from rdflib import URIRef
from urllib.parse import urlsplit
from csv_reports_to_rdf import ReleaseValidationError, validated_graph
import csv
import hashlib
import json
import os
import requests
from secrets import token_urlsafe, compare_digest
from hds_mapping import load_profile, project_settings
from hds_model import ModelError, load_active_model
from report_csv import ReportCsvError, read_header, read_records, save_report
from schema import validate_and_transform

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

# The app connects URLs to the functions decorated below. Jinja looks in templates/ for their pages.
app = Flask(__name__)
app.secret_key = startup.get("SECRET_KEY")

CSV_FILE = "reports.csv"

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
                               today=date.today().isoformat(), version=form_version(profile))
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
    if os.path.exists(CSV_FILE) and os.path.getsize(CSV_FILE):
        try:
            with open(CSV_FILE, newline="", encoding="utf-8-sig") as source:
                # strict raises on malformed quoting; newline="" in open lets csv handle quoted line breaks.
                reader = csv.reader(source, strict=True)
                headers = read_header(reader)
                rows = list(read_records(reader, headers))
        except (ReportCsvError, csv.Error, UnicodeError):
            return "Cannot display this CSV. Check the header, row widths and UTF-8 encoding.", 409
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
        save_report(CSV_FILE, record, profile["fields"])
    except ReportCsvError as exc:
        return jsonify(success=False, message=str(exc)), 409
    except (csv.Error, UnicodeError):
        return jsonify(success=False, message="The existing CSV has invalid quoting, field size or encoding."), 409
    except OSError:
        app.logger.exception("Could not save report CSV")
        return jsonify(success=False, message="Could not save the report. Check the file and retry."), 503

    # The browser reads this JSON result without navigating away from the form.
    return jsonify({"success": True, "message": "Report submitted successfully."})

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

    try:
        graph = validated_graph(settings.get("SAFELINE_RELEASE_CSV") or CSV_FILE, for_allegrograph=True)
    except (ReleaseValidationError, ModelError) as exc:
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
        response = requests.post(url, data={"query": update, "infer": "false"},
                                 auth=(AG_USER, AG_PASSWORD), timeout=20)
        # Turn an HTTP error response into the same error path as a connection failure.
        response.raise_for_status()
    except requests.exceptions.RequestException:
        return jsonify(success=False, message="AllegroGraph release request failed."), 502
    return jsonify(success=True, message="Validated release uploaded to AllegroGraph.")

if __name__ == "__main__":
    app.run(debug=False)