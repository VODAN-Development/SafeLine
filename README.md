# SafeLine

SafeLine records incidents of sexual violence in humanitarian contexts. Reporters enter records in a web form, reviewers inspect the CSV and publish an approved release to AllegroGraph, and administrators inspect the field configuration and model.

## Follow one field

Open `config/direct-hds.json` and find `victim_age`. Its title is **Victim age**, its type is `integer`, and its limits are 0 and 130. The reporter sees a number box. Flask accepts a whole number in that range and saves it under the CSV header `victim_age` in the encrypted report store. At publication the value is first de-identified to an age band such as `35-49`, and the converter puts it on the linked victim-details resource using `hds:reportedAgeGroup`. pySHACL then checks the entire RDF release against the shared and local rules. Only the release statements go to the database.

```mermaid
flowchart TD
    F["Field configuration"] --> H["Reporter form and input checks"]
    H --> C["Encrypted reports CSV"]
    C --> D["De-identify each report"]
    D --> R["Direct CSV to RDF"]
    F --> R
    O["Official CDM and shared SHACL · GitHub, cache or fallback"] --> M["Shared vocabulary and validation rules"]
    L["SafeLine release rules"] --> M
    F --> T["Check configured class and property names"]
    M --> T
    T --> V["Validate with pySHACL"]
    R --> V
    V --> A["Replace one named graph in AllegroGraph over HTTPS"]
```

## Run locally

1. Activate a Python 3.12 virtual environment and run `python -m pip install -r requirements.txt`.
2. Copy `.env.example` to `.env`. Set a private `SECRET_KEY` and a separate password for each enabled role. An empty `ADMIN_PASSWORD` disables the administrator login.
3. Generate the two data keys and put them in `.env`. Back up `CSV_ENCRYPTION_KEY`: without it the stored reports cannot be decrypted.
   ```sh
   python -c "from cryptography.fernet import Fernet; print('CSV_ENCRYPTION_KEY=' + Fernet.generate_key().decode())"
   python -c "import secrets; print('DEID_KEY=' + secrets.token_hex(32))"
   ```
4. Run `python app.py` and open <https://127.0.0.1:5000>. Without `TLS_CERT_FILE`/`TLS_KEY_FILE` a temporary self-signed certificate is used, so accept the browser warning (on macOS turn off AirPlay Receiver, which also uses port 5000). Capturing and reviewing reports work with the local configuration, including while GitHub is unavailable.

### Persistent development database

Use Docker Compose v2 with a local Docker Engine or Docker Desktop running Linux containers. In `.env` set `AG_BASE_URL` (for example `http://127.0.0.1:10035`), `AG_USER`, `AG_PASSWORD` and `AG_REPO`. Set `AG_RELEASE_GRAPH` to the graph you intend to replace, for example `urn:safeline:dev:release`.

```sh
python scripts/start_local_allegrograph.py
```

Compose starts AllegroGraph 9.0.3 on loopback. The launcher passes the port from `AG_BASE_URL`, waits for the authenticated repository listing and creates the named repository if absent. Open WebView at the displayed address. Use `docker compose stop` between sessions and rerun the launcher to resume. The named volumes retain data and configuration. Removing the volumes deletes that state.

**Upgrading the patch 36 development container.** If the old launcher created a container named `safeline-dev-agraph`, stop and rename it once before running the new launcher:

```sh
docker stop safeline-dev-agraph
docker rename safeline-dev-agraph safeline-dev-agraph-before-compose
```

Compose uses the same physical volumes, `safeline-dev-agraph-data` and `safeline-dev-agraph-etc`. Keep the old container stopped while Compose uses them. Retain the credentials for that existing database. The disposable acceptance test runs independently of this service.

## Maintain the form

Each member of `fields` in `config/direct-hds.json` represents one CSV column. Field order is the write order. The form, server-side input checks and converter read the file directly. `entities` names each resource's class, its link from the incident and the stable prefix for its identifier. Changing a prefix changes existing resource identifiers on the next release.

```json
"victim_age": {
  "title": "Victim age", "type": "integer", "minimum": 0, "maximum": 130,
  "entity": "Victim", "term": "hds:reportedAgeYears", "legacyMissing": "None"
}
```

- **Capture.** Set `title`, `type`, and optionally `required`, `enum`, `minimum`, `maximum`, `minLength`, `default` or `multiline`. Supported types are `string`, `integer`, `number`, `boolean`, `date` and `date-time`. The latter two are calendar dates and RFC 3339 timestamps with timezones. Each input type has one RDF datatype in the converter.
- **Presentation.** `section` defaults to the entity name. The top-level `sections` object can supply a title, description and collapsed state. `date_received` is prefilled with today and editable. With `visible: false` and `generate: "today"`, the server assigns `date_recorded` on submission. The optional source type, date and link describe the document underlying the report.
- **RDF.** Set the owning `entity` and property `term`. Known prefixes are `hds:`, `dc:`, `foaf:`, `geo:`, `schema:` and `dcterms:`. Full IRIs are accepted. The incident ID identifies the resource itself. `legacyMissing` handles historical missing markers. `omitFromRdf` omits a configured value. `sexualViolenceCategories` lists the local categories that receive the official sexual-violence classification.

To approve an additional field, agree on its meaning, choose an unused column name and add its entry. Reuse a property in the shared vocabulary. If a new term is needed, agree its meaning with the CDM maintainers and test the proposed pair locally. Review the applicable SHACL rules, reopen the form and test capture and publication with a synthetic record. A stale browser form receives HTTP 409 if the configuration changed. New model terms alone never enable capture or publication of a new column. For a custom patch 36 profile, transfer the effective types, choices, bounds and required flags into the new field entries before using it.

### Ontology Browser

Sign in as **Ontology administrator**. The first view shows what the application collects by form section, with the input type, choices, bounds, defaults and automatically recorded fields. An actual configuration entry illustrates how to add a field. Under **Advanced**, expand the shared CDM, shared shapes or SafeLine release shapes to inspect their full Turtle, including SKOS concepts and relations. Use the browser's Find command in an open panel. Source inspection reads only vocabulary, validation rules and field definitions. Configuration changes are made in the JSON file.

### Model selection and updates

Before the central PR is approved, set `HDS_MODEL_SOURCE=ontology/hds-cdm.ttl` in your existing .env and restart. This is the default for a fresh installation. Both proposed files are bundled in `ontology/`. They extend [upstream revision b9e51dcc](https://github.com/VODAN-Development/HDS-Centralized-Common-Data-Model/tree/b9e51dcc65a71054bec7120987033ece63e163a8). The upstream license is in [ontology/HDS-LICENSE](ontology/HDS-LICENSE).

After the proposed terms and shapes are present on central `main`, change `HDS_MODEL_SOURCE` to the official archive URL shown in `.env.example`, restart, and use **Refresh model now** to bypass any pre-merge cache. An explicitly selected pre-merge revision is incompatible and blocks publication. The application never switches to a different vocabulary to hide a missing term.

With the official archive selected, the loader follows these steps.

1. Model inspection and publication reuse a parsed model in memory, then a recent archive on disk. A manual administrator refresh bypasses both timers.
2. On refresh, download the official archive. The cache records the received revision. Check the configured class and property identifiers against the CDM. A missing term names the problem and stops publication, including after a restart. Correct the field configuration or upstream model and retry. A change to a type, class relationship or SHACL rule may require a manual configuration or data change.
3. If GitHub cannot be reached, use the cached archive regardless of age. Without a readable ZIP use the local pair. A received archive with unreadable Turtle or missing required files raises an error. The browser displays the selected source, revision and check times.
4. At publication, pySHACL evaluates all shared and local rules on the release plus the vocabulary, which supplies the incident concepts and their memberships. SafeLine publishes only release triples. There is no SHACL-to-form translation.

| Optional setting | Default |
| --- | --- |
| `SAFELINE_DIRECT_MAPPING` | `config/direct-hds.json` |
| `HDS_MODEL_SOURCE` | `ontology/hds-cdm.ttl` (proposed pair). The official GitHub branch archive remains selectable |
| `HDS_MODEL_FALLBACK` | `ontology/hds-cdm.ttl` with `hds-cdm-shapes.ttl` alongside |
| `HDS_MODEL_REFRESH_SECONDS` | `3600` seconds per process, including after an outage. Zero checks each model request |
| `HDS_MODEL_CACHE_DIR` | `instance/hds-models`, containing `official.zip` |
| `SAFELINE_RELEASE_CSV` | Empty: the encrypted `reports.csv.enc`. Otherwise a plaintext CSV file |

Remove the obsolete HDS_SHARED_SHAPES override. Local CDMs use the companion filename in their own directory. Restart after editing deployment settings or local Turtle. Project-relative model paths resolve from the project directory. Environment variables override `.env` for the application. The local development launcher reads its credentials from the project `.env`.

## How to read a shared-CDM release

The 24 CSV columns and their order are unchanged. The incident ID supplies the incident's RDF identifier. The field configuration in [direct-hds.json](config/direct-hds.json) lists the exact bindings.

### Occurrence and registration

`incident_date` gives a calendar day on which the incident reportedly occurred. For example, a witness may have observed an ongoing incident without knowing when it began. The shared CDM therefore defines `hds:incidentDate` as `xsd:date`. De-identified SafeLine releases publish only its month, as `hds:incidentMonth` (`xsd:gYearMonth`). [schema:startDate](https://schema.org/startDate) describes a known beginning. The proposed shared shape accepts either `xsd:date` or `xsd:dateTime` for that property. SafeLine cannot infer a beginning from the incident day or time-of-day category.

SafeLine stores one registration per incident ID. These four properties on `hds:Incident` describe how the report entered the register. Neither registration date establishes when the incident happened. De-identified releases publish only `hds:reportingOrganisationId` and, instead of the two dates, a `hds:reportingDelay` band (see [Security](#security)).

| CSV column | RDF property | Meaning |
| --- | --- | --- |
| `org_id` | `hds:reportingOrganisationId` | Identifier supplied for the reporting organisation. It implies no involvement in the incident. |
| `input_by` | `hds:enteredByText` | Person who entered the report, who may differ from the reporter or source author. |
| `date_received` | `hds:dateReportReceived` | Day the organisation received the report. |
| `date_recorded` | `hds:dateReportRecorded` | Day SafeLine registered the report. |

### People and sources

`hds:VictimDetails` and `hds:PerpetratorDetails` can each summarise several people. A single age, gender or affiliation does not establish that every person shares it. An age need not be an average. The victim count belongs to the incident. The perpetrator count belongs to the group described by the linked details.

SafeLine links a `foaf:Document` through `hds:sourceDocument` only if at least one published source field has a value. `pub_type` describes the document's type, `pub_date` its publication day and `pub_link` where to find it; de-identification publishes only `pub_type`. Missing columns, empty cells and whitespace alone supply no source information. On republication, empty document placeholders disappear from the replaced graph. Documents with any recorded detail retain their identifiers.

### Shared and local validation

| Rule | Shared HDS validation | SafeLine release policy |
| --- | --- | --- |
| Incident classification and counts | Existing scheme-membership rule; victim count is a nonnegative integer. The sexual-violence concept points to the optional violence-type property. | Explicit incident type; at most one count and one domain, limited to sexual violence when emitted. |
| Dates and incident categories | Day-precision incident/receipt/registration dates; text for time of day and violence type. A known start may be a date or timestamp. The end must be a timestamp if supplied. | One value per date; the form's closed violence and time-of-day lists. |
| Place | Optional place-name strings; latitude between −90 and 90, longitude between −180 and 180 on locations. | One float per coordinate on an explicitly typed location. |
| Victim and perpetrator details | Typed detail links; nonnegative integer age in years and perpetrator count; text for gender and affiliation. | At most one age/count, age at most 130, and the form's gender options. |
| Source document | Document link and free-text locator; source publication date may have date or timestamp precision. | One publication date at day precision. |

`ontology/safeline-shapes.ttl` contains the local rules. The data-entry defaults, per-column capture rules and classification of specific input choices stay in `config/direct-hds.json`. The AllegroGraph integer ceiling stays in the upload check because it is a database limit.

**Releases before patch 39.** Previously published named graphs keep the old IRIs. To switch consumers, rebuild from the approved CSV into a separate named graph, compare totals and detail queries, then change the consumer's graph and queries. Keep the original data and vocabulary for reproducibility.

**Verification for patch 40.** Patch 39 was independently confirmed with all 12 tests passing and all captured values preserved. All 12 SafeLine regression tests and all 30 regression tests from central revision `b9e51dcc` passed. The central validator accepted the reference vocabulary and shapes, including meta-SHACL. The 24-column fixture produced the same 33 statements as patch 39 with all source fields populated. The six detail queries returned populated results and the aggregate returned one incident and two victims. The pre-merge vocabulary was rejected when explicitly selected. Live AllegroGraph acceptance still requires the separate Docker test. When merging centrally, the incident-domain table in the upstream README can list `hds:violenceType` under sexual violence.

## Security

- **HTTPS.** Plain HTTP is redirected (308, which keeps POST bodies), HSTS is set, and session cookies are `Secure`, `HttpOnly` and `SameSite=Lax`. For production, provide a real certificate (`TLS_CERT_FILE`/`TLS_KEY_FILE`) or set `TRUST_PROXY=1` behind a TLS-terminating proxy. Publication refuses an `AG_BASE_URL` that is not `https://`, except `http://` to localhost for the development database. The AllegroGraph certificate is always verified (`UPSTREAM_CA_BUNDLE` adds a CA, e.g. for a self-signed certificate) and redirects are not followed, so credentials are never downgraded to HTTP.
- **Encryption at rest (R3.3).** Reports are stored in `reports.csv.enc` as one Fernet token (AES-128-CBC + HMAC-SHA256) under `CSV_ENCRYPTION_KEY`. Plaintext exists only in memory. On first use an old plaintext `reports.csv` is encrypted, verified and removed. Export a decrypted copy with `python encrypted_csv.py > export.csv`; that file is plaintext again, so delete it when done.
- **De-identification (R3.4).** Every release is de-identified before conversion; publication is refused without a valid `DEID_KEY` (at least 32 characters, different from `SECRET_KEY`). The rules per column are in `DEID_RULES` in `deidentify.py`; a column without a rule is never published.

| Published as | Columns |
| --- | --- |
| Unchanged | `org_id`, `country`, `state`, `incident_time_range`, `violence_type`, `num_victims`, `victim_gender`, `num_perpetrators`, `pub_type` |
| Keyed pseudonym `SL-…` (HMAC-SHA256) | `incident_id`; stable, so a corrected report replaces its previous version |
| Month (`xsd:gYearMonth`) as `hds:incidentMonth` | `incident_date` |
| Band `<1 month`, `1-6 months`, `>6 months` as `hds:reportingDelay` | `date_received`, measured from `incident_date` |
| Age band (`0-11` … `60+`) as `hds:reportedAgeGroup` | `victim_age` |
| Centre of a 0.5° grid cell (PRIO-GRID) | `latitude`, `longitude` |
| Not published | `input_by`, `date_recorded`, `town`, `village`, `camp`, `short_desc`, `perp_affiliation`, `pub_date`, `pub_link` |

When you add a field to `config/direct-hds.json`, add its rule to `DEID_RULES` too. `release_profile()` derives the published field definitions from the configuration, and the bundled CDM proposal (`ontology/hds-cdm.ttl`) and the shapes describe the de-identified terms.

## CSV, privacy and publication

- Capture writes the encrypted CSV atomically. Historical headers can be reordered, shorter, or prefixed with a byte-order mark. Missing new columns stay blank in old records. Unknown or duplicate columns, malformed rows, busy files and duplicate identifiers block saving. If a stopped process leaves a lock file, stop all workers before clearing it.
- Renaming or removing a column requires deliberate reconciliation. Preserve stable identifiers and RDF bindings if republishing history. Counts of zero survive conversion. The victim count uses `hds:victimCount`; the incident date is published as its month, and the source type remains on the linked source document.
- Reviewers see the decrypted reports. Publication de-identifies and publishes them, or a plaintext CSV selected by `SAFELINE_RELEASE_CSV` if set. Keep the approved CSV, `DEID_KEY`, field configuration, CDM revision and both sets of shapes to reproduce a release.
- Invalid data blocks the database write. Valid data replaces only `AG_RELEASE_GRAPH` in a single SPARQL request. Run `queries/hds-incident-counts.rq` without inference to check incident and victim totals. Run the seven queries in `sample_queries.sparql` separately for details.

## Read and test the code

Follow a submission through `app.py` (role and route), `templates/form.html` (HTML controls), `schema.py` (typed values and limits), `report_csv.py` (safe save) and `encrypted_csv.py` (encryption at rest). Follow publication through `hds_model.py` (model selection), `deidentify.py` (de-identification) and `csv_reports_to_rdf.py` (triples and validation). An RDF triple links a subject to a value via a property. A SHACL shape tests rules about those triples. The reference CSV and expected RDF in `tests/fixtures/` show a complete example.

```sh
python -m unittest discover -s tests -v
python tests/run_local_allegrograph.py
```

The first command runs the offline functional tests. Five cover the model, cache, fallback and CSV-to-RDF release. Twelve exercise the Flask routes for sign-in, HTTPS, encrypted form capture, model inspection, de-identification and publication. They use temporary files and the bundled proposed CDM and shapes. The publication test runs the outgoing SPARQL in an in-memory RDF dataset and reads back the incident and victim totals.

The second command runs the separate live acceptance scenario. It requires Docker and uses a disposable, loopback-only AllegroGraph 9.0.3. It tests publication, repeat publication, a correction, invalid releases, isolation of other graphs and persistence after restart. For the persistent environment, restart the service and confirm its repository and aggregate survive. Use synthetic data for these checks.

See [LICENSE](LICENSE) for reuse terms.
