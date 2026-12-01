from flask import Flask, render_template, request, redirect, url_for, session, jsonify
from rdflib import URIRef
from urllib.parse import urlsplit
from csv_reports_to_rdf import ReleaseValidationError, validated_graph
import csv
import os
import requests
from requests.auth import HTTPBasicAuth
from dotenv import load_dotenv
from schema import CSV_HEADERS, validate_and_transform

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

# Create CSV with schema-driven headers if it does not exist
if not os.path.exists(CSV_FILE):
    with open(CSV_FILE, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(CSV_HEADERS)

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
    return render_template("form.html", role=session["role"])

@app.route("/reviewer")
def reviewer():
    if "role" not in session or session["role"] != "reviewer":
        return redirect(url_for("login"))

    rows = []
    display_headers = CSV_HEADERS  # Fallback

    if os.path.exists(CSV_FILE):
        # utf-8-sig safely ignores any invisible BOM characters
        with open(CSV_FILE, "r", encoding="utf-8-sig") as f:
            reader = csv.reader(f)
            try:
                # 1. Grab the physical headers from the file
                file_headers = next(reader)
                if file_headers:
                    display_headers = file_headers
                
                # 2. Map data specifically to physical headers
                for row_data in reader:
                    # Skip completely blank lines
                    if any(str(cell).strip() for cell in row_data):
                        # Pad the row data safely in case the row is shorter than headers
                        padded_data = row_data + [""] * (len(display_headers) - len(row_data))
                        row_dict = dict(zip(display_headers, padded_data))
                        rows.append(row_dict)
            except StopIteration:
                pass

    # Pass the physical headers extracted directly from the file
    return render_template("reviewer.html", role=session["role"], headers=display_headers, rows=rows)

@app.route("/submit", methods=["POST"])
def submit():
    if "role" not in session or session["role"] != "reporter":
        return jsonify({"success": False, "message": "Unauthorized"}), 403

    # Each static CSV column can hold one value. Check before get() picks the first.
    for field, values in request.form.lists():
        if field not in CSV_HEADERS:
            return jsonify(success=False, message="Unrecognized reporting field."), 400
        if len(values) != 1:
            return jsonify(success=False, message=f"Multiple values supplied for {field}."), 400

    try:
        validated, errors = validate_and_transform(request.form)
    except Exception:
        app.logger.exception("Could not validate the form against the input model")
        return jsonify(success=False, message="Input model or shapes unavailable."), 422

    if errors:
        return jsonify({"success": False, "message": "Validation failed", "errors": errors}), 400

    # csv.writer uses Python's True/False spelling; emit RDF boolean spelling.
    row = []
    for field in CSV_HEADERS:
        value = validated.get(field, "")
        if isinstance(value, bool):
            value = str(value).lower()
        row.append(value)

    # Check if the file is missing or completely empty
    file_has_content = os.path.exists(CSV_FILE) and os.path.getsize(CSV_FILE) > 0

    needs_line_break = False
    if file_has_content:
        with open(CSV_FILE, newline="", encoding="utf-8-sig") as existing:
            if next(csv.reader(existing), []) != CSV_HEADERS:
                return jsonify(success=False, message="Form CSV header differs from the static form."), 409

        # CSV permits the last record to end at EOF. Separate it from the next report.
        with open(CSV_FILE, "rb") as existing:
            existing.seek(-1, os.SEEK_END)
            needs_line_break = existing.read(1) not in (b"\r", b"\n")

    with open(CSV_FILE, "a", newline="", encoding="utf-8") as f:
        if needs_line_break:
            f.write("\r\n")
        writer = csv.writer(f)
        # If the file was deleted or is empty, write the headers first
        if not file_has_content:
            writer.writerow(CSV_HEADERS)
        writer.writerow(row)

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