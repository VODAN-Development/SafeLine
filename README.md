# SafeLine

SafeLine is a reporting application for incidents of sexual violence in humanitarian contexts. It converts structured reports into validated RDF for the Humanitarian Data Space (HDS), using a shared Common Data Model (CDM) and a SafeLine-specific extension.

## How it works

Start with one field, `victim_age`. In `config/direct-hds.json` it belongs to a victim and names the RDF property `safeline:age`. The extension declares an integer and the local SHACL rules allow 0–130. From those inputs SafeLine generates the field's JSON Schema. Jinja uses it to render a number box. Python uses it to interpret the submitted text and save the number under the CSV header `victim_age`. At publication the converter puts the value on the incident's victim node and SHACL checks the complete release.

```mermaid
flowchart TD
    G["Official GitHub archive"] -->|Validated download| C["official.zip"]
    C --> M["Active model and field profile in memory"]
    F["Local CDM and companion shapes"] -->|Offline or fallback| M
    L["SafeLine extension, rules and approved fields"] --> M
    M --> B["Administrator browser and refresh"]
    M --> S["Generated input schema"]
    S --> H["Reporter form and input checks"]
    H --> D["Reports CSV"]
    D --> R["Direct RDF conversion"]
    A["Optional approved CSV"] --> R
    S -->|Class, property and datatype| R
    M --> V["Shared and local SHACL validation"]
    R --> V
    V -->|Release triples only| P["AllegroGraph named graph"]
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
| `ontology/hds-cdm.ttl` | Offline copy of the official shared HDS vocabulary. |
| `ontology/hds-cdm-shapes.ttl` | Matching official shared SHACL for the offline CDM. |
| `ontology/safeline-extension.ttl` | SafeLine-specific classes, properties and links. The loader combines the extension and the selected CDM in one RDF graph. |
| `ontology/safeline-shapes.ttl` | SafeLine validation rules, including allowed values, required properties and numeric limits. |
| `config/direct-hds.json` | Selects the fields SafeLine uses and configures their entity, RDF term and application-specific behavior. |

### Official HDS model

By default SafeLine reads both Turtle files from one GitHub archive of the upstream `main` branch. Both files therefore come from the same commit, even if the branch changes during a request. The bundled offline copies match [revision b9e51dcc](https://github.com/VODAN-Development/HDS-Centralized-Common-Data-Model/tree/b9e51dcc65a71054bec7120987033ece63e163a8). Their license is included in [ontology/HDS-LICENSE](ontology/HDS-LICENSE).

The profile uses the official `hds:Incident`, `hds:victimCount`, `hds:incidentDomain` and `hds:sexualViolence`, plus `schema:location`, `dcterms:Location` and `dcterms:description`. Shared SHACL supplies value types and class-specific constraints, including reusable shapes. Where the model permits plain and language-tagged text, the CSV supplies plain text.

| Existing input | Binding decision |
| --- | --- |
| Incident date | Keep the calendar date on the extension. The official `schema:startDate` expects a timestamp. |
| Number of victims | Use `hds:victimCount`. The CDM has a separate casualties field. |
| Camp name, operator, perpetrator affiliation | Keep the supplied literal values. The corresponding upstream relationships require identified resources. |
| Publication details | Keep the local publication node. The CSV does not establish that a source is an HDS situation report. |

Model loading checks shared SHACL against the vocabulary before accepting an update. Publication runs pySHACL once with the combined shared and local rules against the release plus that same vocabulary. This lets SHACL resolve concept membership and resource types from the vocabulary. The named graph receives only the release triples.

### Field configuration

The HDS CDM is shared by multiple applications. SafeLine explicitly approves each model field in the profile. The application adds a separate `incident_id` field and generates its value when the reporter leaves it blank.

The following entry binds the CSV column `victim_age` to a property of the victim.

```json
{
  "victim_age": {
    "entity": "Victim",
    "term": "safeline:age",
    "legacyMissing": "None"
  }
}
```

| Setting | Meaning |
| --- | --- |
| Field key (`victim_age`) | Stable identifier used in HTML, JSON and CSV. |
| `entity` | Entity to which the value belongs, such as `Victim`. |
| `term` | Explicit property identifier. Use a known prefix or a full IRI, such as a browser suggestion. |
| `section`, `title`, `multiline` | Group fields by section (defaults to the entity). A field title is a fallback when no ontology label is available. |
| `visible` | Defaults to true. A false value makes the field server-managed during capture. It still has its original CSV column and RDF binding. |
| `default`, `generate`, `captureRequired` | Optional capture defaults, generated values (such as today's date) and capture requirements. |
| `legacyMissing`, `omitFromRdf` | Optional handling of legacy missing values and values excluded from RDF. |

Both administrative dates use `"generate": "today"`, based on the server’s local calendar. The form prefills `date_received` when opened. Reporters may enter an earlier receipt date, and a blank value uses the submission date. With `"visible": false`, `date_recorded` is assigned when the report is submitted. Supplying this field in a form request is rejected. Publication reads the dates stored in the CSV, including historical records.

The top-level `sections` object configures group titles, descriptions and whether a group starts collapsed. The bundled profile sets these options on `Publication`, the section inherited by `pub_type`, `pub_date` and `pub_link`. Reporters can expand **Source / Publication details** to describe the document underlying the incident report, or submit with all three fields blank.

The profile accepts the prefixes `hds:`, `safeline:`, `schema:`, `geo:` and `dcterms:`. These abbreviate the actual identifiers used in the model. The SHACL files and reporting queries use the same identifiers directly. The `sexualViolenceCategories` list selects which reported categories also receive the official sexual-violence classification.

### Inspect the model as an administrator

Set a separate `ADMIN_PASSWORD` in `.env` and restart Flask. Choose **Ontology administrator** at sign-in to open **Ontology Browser** (`/ontology`). An empty password disables this role. The account can inspect the vocabulary and copy configuration entries. Report capture, review and publication require their respective roles.

Use **Classes** to expand one class and its properties, **Properties** to browse by use, **Concept schemes** to follow membership and directed links, or **SHACL shapes** to inspect targets and rules by source. Search and filters apply within the selected view. Each property entry belongs to a specific class. Its usage status, constraints and copyable profile entry apply to that class. For example, approving a label on Incident leaves the label on Location available. Expand a property to see its IRI, definition when supplied, domain, range, literal datatype and applicable direct-property constraints. Definitions identify the shared HDS CDM or SafeLine extension that supplies them. Constraints identify the local SafeLine or shared HDS shapes. The browser uses the same active CDM selection, including cache and fallback, as the form.

- **Form field** shows the existing CSV key and its current profile entry.
- **Used in RDF** identifies links and classifications that the converter assigns.
- **Available to add** offers an entry for a scalar field that passes the pipeline's field checks. **Copy JSON** copies a one-entry object. Merge its member into the profile’s `fields` object, restart the application and reopen the form. You can choose a shorter, unused field key before first use.
- **Unsupported** explains why the pipeline cannot offer a binding, for example an unsupported datatype, entity or cardinality.

The status panel shows the active source, the upstream commit ID when supplied, the last accepted download and the last network check by this process (UTC). A fresh disk read can show a download time with no network check in this process. **Refresh model now** runs the same compatibility checks immediately, including during a retry delay. With a local-only source it rereads the local files. The browser reads the profile without editing it. Full-graph SHACL validation still runs at publication. In the reporting form, **(required)** marks fields that need a value and **(generated if blank)** identifies required values the server can supply.

### Change or add a field

1. Reuse an existing property from the CDM or declare a missing SafeLine-specific property in the extension.
2. Define any necessary constraints in SHACL.
3. Add the field binding to `fields` in `config/direct-hds.json` if it is not already approved.
4. Restart the application and reopen the form to see the updated control. The next successful submission writes the current headers to CSV. Publication uses the same field bindings.

For example, the extension declares `safeline:age` as an integer, and the local SHACL shape restricts it to 0–130. The generated form uses a numeric input with those limits. No Python or HTML changes are needed to change the bounds.

Export the active schema for inspection:

```sh
python input_schema.py --output safeline-input.schema.json
```

Each form field represents a single value at a direct RDF property. The generator translates applicable SHACL datatype, required-value, choice, length and inclusive numeric constraints. The schema generator reads class targets, direct property paths, the official one-level incident groups and reusable value shapes. A CSV text cell supports the official choice between plain and language-tagged text by using plain text. Richer alternatives or multiple required values cannot become one form control. The SHACL view still displays the original rules and the complete shapes run on every release.

### Optional settings in `.env`

Model paths are relative to the project root unless absolute. Process environment variables take precedence over the project’s .env file.

| Variable | Default | Purpose |
| --- | --- | --- |
| `HDS_MODEL_SOURCE` | Official GitHub main archive (URL in .env.example) | Use the official GitHub archive or a local Turtle file with hds-cdm-shapes.ttl in the same directory. |
| `HDS_MODEL_FALLBACK` | `ontology/hds-cdm.ttl` | Local CDM to check if the download and disk cache are both unusable. |
| `HDS_MODEL_REFRESH_SECONDS` | `3600` | Minimum time in seconds between automatic checks, including retries. Set to 0 to check on every remote model request. |
| `HDS_MODEL_CACHE_DIR` | `instance/hds-models` | Directory for the validated official.zip archive. Its modification time records download freshness. |
| `SAFELINE_EXTENSION` | `ontology/safeline-extension.ttl` | Local SafeLine ontology extension. |
| `SAFELINE_DIRECT_MAPPING` | `config/direct-hds.json` | Approved field profile. |
| `SAFELINE_RELEASE_CSV` | `reports.csv` in the working directory | Input for reviewer publication. |

### What happens on a model request?

1. **Memory.** Reuse the current vocabulary and generated schema until the refresh interval expires. A normal form submission performs no file checks on this path.
2. **Disk.** If `official.zip` is recent, parse and validate its pair for the current profile. Its age is measured from the download, even after restarting.
3. **GitHub.** If needed, download one official archive and validate it. Replace the disk file only after success. The administrator's refresh button skips the two freshness checks.
4. **Old cache.** If the download or its validation fails, try the last accepted archive regardless of age.
5. **Local files.** If the cache is absent or unusable, validate the bundled pair or configured fallback. If this also fails, stop capture and release. An explicitly local primary source goes directly to its local pair.

Restart after editing the profile, extension, local rules or deployment settings. SafeLine keeps an active snapshot per process and does not watch local files. A process using fallback waits one interval before checking again. Restarting clears that delay. Separate workers may check upstream independently. A model change does not republish existing data.

## CSV compatibility and publication

- SafeLine reads UTF-8 CSV files by column name and accepts reordered headers and a byte-order mark (BOM). Newly approved columns are empty for older reports. Existing values are preserved when the CSV is rewritten safely.
- Unknown or duplicate columns, malformed quoting, inconsistent row widths and a submitted ID already present in the file block saving. A stale form receives HTTP 409 and must be reloaded. A simultaneous save also receives HTTP 409 and can be retried.
- Renamed or removed fields require explicit CSV reconciliation. If a SHACL release rule requires a missing value, complete the affected records before publishing. The profile’s `captureRequired` setting applies only when submitting the form. Changing an RDF binding does not automatically migrate historical semantics.
- Before upload, SafeLine validates the RDF against the configured shapes and checks the AllegroGraph integer limit. A validation failure returns HTTP 422 before any database write. A valid release replaces only the named graph identified by `AG_RELEASE_GRAPH`.

To check publication, run `queries/hds-incident-counts.rq` in AllegroGraph with inference disabled and find the row for your graph. Execute each `SELECT` in `sample_queries.sparql` separately for detail reports using the bundled vocabulary.

Use synthetic data for local testing. De-identify the release input upstream. Before publishing real data, agree on the approved de-identified release input and the precision of location and source information. Retain the model revision, extension, shapes and field profile used for each release.

## Reading the code

Follow `form` and `submit` in `app.py` first. Flask connects a URL to a Python function. A GET asks for a page; a POST submits data or requests a change. Jinja fills an HTML template with the values passed by that function. The signed session cookie carries the user's role between requests.

In RDF, one **triple** says something about a subject using a property and a value. An **IRI** identifies a resource or property; a **literal** holds a value such as an integer. **Turtle** is a text notation for these statements. The ontology declares classes and properties using RDF Schema and OWL; SKOS groups vocabulary concepts into schemes. SafeLine reads these declarations directly. **JSON Schema** checks a submitted record; **SHACL** checks a graph; **SPARQL** queries or updates graph data.

Try tracing `victim_age` from the configuration through `input_schema.field_schema`, the form, `schema.parse_value`, and `csv_reports_to_rdf.csv_to_hds_graph`. The all-fields fixture in `tests/fixtures/` gives a worked CSV and its expected RDF.

## Code structure

| File | Responsibility |
| --- | --- |
| `app.py` | Flask routes, role checks and publication to AllegroGraph. |
| `hds_mapping.py` | Identify report entities and expand the field profile’s RDF prefixes. |
| `hds_model.py` | Load the CDM and extension, check compatibility and manage the remote cache. |
| `ontology_browser.py` | Describe the active terms, trace constraints to their sources and suggest field bindings. |
| `input_schema.py` | Generate JSON Schema from the model, field profile and SHACL. |
| `templates/base.html`, `templates/form.html` | Shared Bootstrap layout and schema-driven reporter controls. |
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

- Patch 36 uses one cache, `official.zip`. On the first run it fetches the official pair or uses the local fallback. Older hashed JSON caches are ignored. If you previously used separate model and shape URLs, select the official archive or place both files in a local directory, set `HDS_MODEL_SOURCE` to the CDM path and clear `HDS_SHARED_SHAPES`. A nonempty obsolete shape setting stops model loading so a custom validation policy cannot silently disappear.
- For a custom patch-34 profile, keep the CSV keys, capture options and classification categories. Replace each bare term with its actual property IRI or prefixed name, then remove `namespace` and `termOverrides`. The bundled profile shows all 23 property bindings. Local SHACL and custom queries must name those actual terms explicitly.
- The official HDS namespace replaces the provisional namespace. Existing CSV column names and report identifiers are preserved. Previously published graphs still contain their original IRIs. Regenerate into a separate named graph and compare counts and detail queries before switching consumers.
- If an interrupted save leaves a `reports.csv.lock` file, stop all app workers before clearing it. Handle any leftover temporary CSV as report data.

</details>

See [LICENSE](LICENSE) for reuse terms.
