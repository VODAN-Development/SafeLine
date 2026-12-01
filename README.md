# SafeLine

SafeLine is a reporting application for incidents of sexual violence in humanitarian contexts. It converts structured reports into validated RDF for the Humanitarian Data Space (HDS), using a shared Common Data Model (CDM) and a SafeLine-specific extension.

## How it works

SafeLine generates a JSON Schema (Draft 2020-12) when a reporter opens or submits the form and when a reviewer publishes a release. The schema describes the approved fields, their input constraints and their RDF bindings.

```mermaid
flowchart TD
    M["Shared CDM and SafeLine extension"] --> S["Generated input schema"]
    H["SHACL shapes"] --> S
    P["SafeLine field profile"] --> S
    S --> F["Reporter form and input validation"]
    F --> C["reports.csv"]
    C -->|Default publication input| R["CSV to RDF"]
    A["Approved release CSV"] -->|Optional override| R
    S -->|RDF bindings| R
    R --> V["Release validation"]
    H --> V
    V -->|Valid release| G["AllegroGraph named graph"]
```

The **reporter** submits a record to `reports.csv`. The **reviewer** sees that file and can publish a complete release. The upload reads the file selected by `SAFELINE_RELEASE_CSV`, which defaults to `reports.csv`. If you select a separate release CSV, verify its contents before uploading. The review screen still displays `reports.csv`.

## Local setup

From the project root, with a Python 3.12 virtual environment active, install the dependencies:

```sh
python -m pip install -r requirements.txt
```

Copy `.env.example` to `.env`. Set a private `SECRET_KEY` and separate `REPORTER_PASSWORD` and `REVIEWER_PASSWORD` values. Run `python app.py` and open <http://127.0.0.1:5000>. You can submit and review synthetic reports before starting AllegroGraph.

### Start AllegroGraph for publication

Start Docker Desktop with Linux containers or a local Docker Engine. In `.env`, set `AG_BASE_URL` to a loopback URL such as `http://127.0.0.1:10035`. Set `AG_REPO`, `AG_USER` and `AG_PASSWORD` for the development repository. For publication, also set `AG_RELEASE_GRAPH` to an absolute IRI such as `urn:safeline:dev:release`.

```sh
python scripts/start_local_allegrograph.py
```

The launcher starts or reuses the `safeline-dev-agraph` container (AllegroGraph 9.0.3), waits for the server and creates the repository if needed. Named volumes retain data and configuration. Stop the container with `docker stop safeline-dev-agraph` and rerun the launcher to resume.

## Configure the model and form

| File | Purpose |
| --- | --- |
| `ontology/hds-cdm.ttl` | Shared concepts and relationships from the supplied HDS CDM map. The bundled namespace is provisional until the official HDS Turtle is available. |
| `ontology/safeline-extension.ttl` | SafeLine-specific classes, properties and links. The loader combines the extension and the selected CDM in one RDF graph. |
| `ontology/safeline-shapes.ttl` | SafeLine validation rules, including allowed values, required properties and numeric limits. |
| `config/direct-hds.json` | Selects the fields SafeLine uses and configures their entity, RDF term and application-specific behavior. |

### Field configuration

The HDS CDM is shared by multiple applications. SafeLine explicitly approves each model field in the profile. The application adds a separate `incident_id` field and generates its value when the reporter leaves it blank.

The following entry binds the CSV column `victim_age` to a property of the victim.

```json
{
  "victim_age": {
    "entity": "Victim",
    "term": "age",
    "legacyMissing": "None"
  }
}
```

| Setting | Meaning |
| --- | --- |
| Field key (`victim_age`) | Stable identifier used in HTML, JSON and CSV. |
| `entity` | Entity to which the value belongs, such as `Victim`. |
| `term` | RDF property role or full IRI. |
| `section`, `title`, `multiline` | Optional form presentation settings. The title is a fallback when no ontology label is available. |
| `default`, `generate`, `captureRequired` | Optional capture defaults, generated values (such as today's date) and capture requirements. |
| `legacyMissing`, `omitFromRdf` | Optional handling of legacy missing values and values excluded from RDF. |

The top-level `namespace` and `termOverrides` settings control the resolution of RDF terms. `sexualViolenceCategories` identifies which violence categories receive the shared sexual-violence classification in RDF.

### Change or add a field

1. Reuse an existing property from the CDM or declare a missing SafeLine-specific property in the extension.
2. Define any necessary constraints in SHACL.
3. Add the field binding to `fields` in `config/direct-hds.json` if it is not already approved.
4. Reopen the form to see the updated control. The next successful submission writes the current headers to CSV. Publication uses the same field bindings.

For example, the extension declares `safeline:age` as an integer, and the local SHACL shape restricts it to 0–130. The generated form uses a numeric input with those limits. No Python or HTML changes are needed to change the bounds.

Export the active schema for inspection:

```sh
python input_schema.py --output safeline-input.schema.json
```

Each form field represents a single value at a direct RDF property. The generator translates applicable SHACL datatype, required-value, choice, length and inclusive numeric constraints. New entity types, repeated values or complex relationships may require implementation changes.

### Optional settings in `.env`

Model paths are relative to the project root unless absolute. The default configuration uses the bundled files.

| Variable | Default | Purpose |
| --- | --- | --- |
| `HDS_MODEL_SOURCE` | `ontology/hds-cdm.ttl` | Local Turtle file or raw HTTPS URL for the shared CDM. |
| `HDS_MODEL_FALLBACK` | `ontology/hds-cdm.ttl` | Local CDM to check if HTTPS retrieval fails before a cache exists. |
| `HDS_MODEL_CACHE_DIR` | `instance/hds-models` | Stores the last compatible remote CDM for each URL. |
| `SAFELINE_EXTENSION` | `ontology/safeline-extension.ttl` | Local SafeLine ontology extension. |
| `SAFELINE_DIRECT_MAPPING` | `config/direct-hds.json` | Approved field profile. |
| `HDS_SHARED_SHAPES` | Unset | Local Turtle file containing additional reviewed HDS shapes. |
| `SAFELINE_RELEASE_CSV` | `reports.csv` in the working directory | Input for reviewer publication. |

For an HTTPS source, SafeLine checks each download against the current extension, profile and shapes before caching the CDM. If retrieval fails or the downloaded model is incompatible, SafeLine rechecks the cached CDM when available. With an empty cache, a retrieval failure triggers the local fallback. A downloaded model that fails parsing or compatibility checks blocks processing when the cache is empty.

## CSV compatibility and publication

- SafeLine reads UTF-8 CSV files by column name and accepts reordered headers and a byte-order mark (BOM). Newly approved columns are empty for older reports. Existing values are preserved when the CSV is rewritten safely.
- Unknown or duplicate columns, malformed quoting, inconsistent row widths and a submitted ID already present in the file block saving. A stale form receives HTTP 409 and must be reloaded. A simultaneous save also receives HTTP 409 and can be retried.
- Renamed or removed fields require explicit CSV reconciliation. If a SHACL release rule requires a missing value, complete the affected records before publishing. The profile’s `captureRequired` setting applies only when submitting the form. Changing an RDF binding does not automatically migrate historical semantics.
- Before upload, SafeLine validates the RDF against the configured shapes and checks the AllegroGraph integer limit. A validation failure returns HTTP 422 before any database write. A valid release replaces only the named graph identified by `AG_RELEASE_GRAPH`.

To check publication, run `queries/hds-incident-counts.rq` in AllegroGraph with inference disabled and find the row for your graph. With custom term bindings, `python hds_mapping.py` prints the matching query to run. Execute each `SELECT` in `sample_queries.sparql` separately for detail reports using the bundled vocabulary.

Use synthetic data for local testing. De-identify the release input upstream. Before publishing real data, obtain the reviewed HDS ontology and matching shapes, confirm provisional field meanings and agree on the approved de-identified release input. Retain the model revision, extension, shapes and field profile used for each release.

## Code structure

| File | Responsibility |
| --- | --- |
| `app.py` | Flask routes, role checks and publication to AllegroGraph. |
| `hds_mapping.py` | Load field bindings and resolve RDF terms. |
| `hds_model.py` | Load the CDM and extension, check compatibility and manage the remote cache. |
| `input_schema.py` | Generate JSON Schema from the model, field profile and SHACL. |
| `templates/form.html` | Render the form dynamically using Jinja2. |
| `schema.py` | Parse values and validate submitted data. |
| `report_csv.py` | Read reports and safely update CSV files. |
| `csv_reports_to_rdf.py` | Convert CSV values into RDF and validate the release with SHACL. |

## Tests

```sh
python -m unittest discover -s tests -v
python tests/run_local_allegrograph.py
```

The first command runs the automated tests with synthetic data. The second requires Docker and uses a disposable AllegroGraph instance to check publication, republication, persistence after restart and isolation of other named graphs. It uses its own repository and credentials and removes the test container and volumes afterwards.

For manual acceptance, submit a synthetic report, inspect it as a reviewer, publish twice and verify the aggregate before and after restarting AllegroGraph.

<details>
<summary>Upgrading an existing installation</summary>

- Replace old `ontology/hds-provisional.ttl` paths in `.env` with `ontology/hds-cdm.ttl`. Keep remote sources pointed at the shared CDM.
- For a custom profile from before dynamic form generation, start with the bundled profile. Carry over the namespace, classification categories and term overrides. Preserve the entity assigned to each migrated field. Migrate former `additionalProperties` entries to `fields`, using their full IRI as both the field key and term to preserve old CSV headers.
- Some RDF terms changed when the shared CDM and extension were separated. Regenerate into a separate named graph and compare counts and detail queries before switching consumers.
- If an interrupted save leaves a `reports.csv.lock` file, stop all app workers before clearing it. Handle any leftover temporary CSV as report data.

</details>

See [LICENSE](LICENSE) for reuse terms.
