from flask import Flask, render_template, request, redirect, url_for, session, jsonify
from rdflib import URIRef
from urllib.parse import urlsplit
from csv_reports_to_rdf import ReleaseValidationError, validated_graph
import csv
import hashlib
import json
import os
import requests
from requests.auth import HTTPBasicAuth
from dotenv import load_dotenv
from input_schema import current_input_schema
from report_csv import ReportCsvError, read_header, read_records, save_report
from schema import validate_and_transform

# Load environment variables from .env
load_dotenv()

AG_BASE_URL = os.getenv("AG_BASE_URL")
AG_REPO = os.getenv("AG_REPO")
AG_USER = os.getenv("AG_USER")
AG_PASSWORD = os.getenv("AG_PASSWORD")

REPORTER_PASS = os.getenv("REPORTER_PASSWORD")
REVIEWER_PASS = os.getenv("REVIEWER_PASSWORD")

app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY")

CSV_FILE = "reports.csv"

def schema_version(schema):
    # A model update can change the meaning of an existing form field.
    content = json.dumps(schema, sort_keys=True).encode("utf-8")
    return hashlib.sha256(content).hexdigest()


@app.route("/", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        role = request.form.get("role")
        password = request.form.get("password")

        if role == "reporter" and REPORTER_PASS and password == REPORTER_PASS:
            session["role"] = role
            return redirect(url_for("form"))
        elif role == "reviewer" and REVIEWER_PASS and password == REVIEWER_PASS:
            session["role"] = role
            return redirect(url_for("reviewer"))
        else:
            return render_template("login.html", error=True)

    return render_template("login.html")

@app.route("/form")
def form():
    if "role" not in session or session["role"] != "reporter":
        return redirect(url_for("login"))
    try:
        schema = current_input_schema()
    except Exception:
        app.logger.exception("Could not load the reporting schema")
        return "Input model or shapes unavailable.", 422
    sections = {}
    for name, field in schema["properties"].items():
        sections.setdefault(field["x-section"], {})[name] = field
    return render_template("form.html", sections=sections, required=schema["required"],
                           version=schema_version(schema))

@app.route("/reviewer")
def reviewer():
    if "role" not in session or session["role"] != "reviewer":
        return redirect(url_for("login"))

    rows = []
    headers = []
    if os.path.exists(CSV_FILE) and os.path.getsize(CSV_FILE):
        try:
            with open(CSV_FILE, newline="", encoding="utf-8-sig") as source:
                reader = csv.reader(source, strict=True)
                headers = read_header(reader)
                rows = list(read_records(reader, headers))
        except (ReportCsvError, csv.Error, UnicodeError):
            return "Cannot display this CSV. Check the header, row widths and UTF-8 encoding.", 409
    return render_template("reviewer.html", role=session["role"], headers=headers, rows=rows)


@app.route("/submit", methods=["POST"])
def submit():
    if "role" not in session or session["role"] != "reporter":
        return jsonify({"success": False, "message": "Unauthorized"}), 403

    try:
        schema = current_input_schema()
    except Exception:
        app.logger.exception("Could not load the reporting schema")
        return jsonify(success=False, message="Input model or shapes unavailable."), 422
    version = request.args.get("schema")
    if version is not None and version != schema_version(schema):
        return jsonify(success=False, message="The form model has changed. Reload the form before submitting."), 409

    record, errors = validate_and_transform(request.form, schema)
    if errors:
        return jsonify(success=False, message="Validation failed", errors=errors), 400
    try:
        save_report(CSV_FILE, record, schema["properties"])
    except ReportCsvError as exc:
        return jsonify(success=False, message=str(exc)), 409
    except (csv.Error, UnicodeError):
        return jsonify(success=False, message="The existing CSV has invalid quoting, field size or encoding."), 409
    except OSError:
        app.logger.exception("Could not save report CSV")
        return jsonify(success=False, message="Could not save the report. Check the file and retry."), 503

    return jsonify({"success": True, "message": "Report submitted successfully."})

@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))

@app.route("/convert_and_upload_allegrograph", methods=["POST"])
def convert_and_upload_allegrograph():
    if session.get("role") != "reviewer":
        return jsonify({"success": False, "message": "Unauthorized"}), 403

    graph_name = os.getenv("AG_RELEASE_GRAPH")
    if not all([AG_BASE_URL, AG_REPO, AG_USER, AG_PASSWORD, graph_name]):
        return jsonify(success=False, message="Configure AllegroGraph and AG_RELEASE_GRAPH."), 500
    try:
        if not urlsplit(graph_name).scheme:
            raise ValueError("Expected an absolute graph IRI")
        target = URIRef(graph_name).n3()
    except Exception:
        return jsonify(success=False, message="Invalid release graph IRI."), 500

    try:
        graph = validated_graph(os.getenv("SAFELINE_RELEASE_CSV") or CSV_FILE, for_allegrograph=True)
    except ReleaseValidationError as exc:
        return jsonify(success=False, message=str(exc)), 422
    except Exception:
        return jsonify(success=False, message="Model loading, conversion or validation failed."), 422

    base_url = AG_BASE_URL.rstrip("/").removesuffix("/webview")
    url = f"{base_url}/repositories/{AG_REPO}"
    triples = graph.serialize(format="nt")
    update = f"CLEAR SILENT GRAPH {target}; INSERT DATA {{ GRAPH {target} {{ {triples} }} }}"
    try:
        response = requests.post(url, data={"query": update, "infer": "false"},
                                 auth=HTTPBasicAuth(AG_USER, AG_PASSWORD), timeout=20)
        response.raise_for_status()
    except requests.exceptions.RequestException:
        return jsonify(success=False, message="AllegroGraph release request failed."), 502
    return jsonify(success=True, message="Validated release uploaded to AllegroGraph.")

if __name__ == "__main__":
    app.run(debug=False)