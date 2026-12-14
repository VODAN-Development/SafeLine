# SafeLine

SafeLine records incidents of sexual violence in humanitarian contexts and publishes incident data as RDF using the Humanitarian Data Space Common Data Model (HDS CDM).

| Role | Function |
| --- | --- |
| Reporter | Enter incident reports through the web form |
| Reviewer | Inspect the CSV and publish an approved release to AllegroGraph |
| Ontology administrator | Inspect the field configuration, ontology and SHACL shapes |

## Architecture

```mermaid
flowchart TD
    F["Field configuration"] --> H["Reporter form and input checks"]
    H --> C["Reports CSV"]
    C --> R["Direct CSV to RDF"]
    F --> R
    O["Official CDM and shared SHACL · GitHub, cache or fallback"] --> M["Shared vocabulary and validation rules"]
    L["SafeLine release rules"] --> M
    F --> T["Check configured class and property names"]
    M --> T
    T --> V["Validate with pySHACL"]
    R --> V
    V --> A["Replace one named graph in AllegroGraph"]
```

The form, server-side input validation and RDF converter use the same JSON field configuration. Before publication, pySHACL validates the RDF against the shared and local rules. Only the release triples are sent to the database.

## Run locally

1. Activate a Python 3.12 virtual environment and install the dependencies:

   ```sh
   python -m pip install -r requirements.txt
   ```

2. Copy `.env.example` to `.env`. Set a private `SECRET_KEY` and separate passwords for each enabled role. An empty `ADMIN_PASSWORD` disables the administrator login.
3. Start the application:

   ```sh
   python app.py
   ```

4. Open <http://127.0.0.1:5000>.

Reporting and reviewing work with the local configuration, even when GitHub is unavailable.

### AllegroGraph

Use Docker Compose v2 with a local Docker Engine or Docker Desktop running Linux containers. Configure the database in `.env`:

| Variable | Description |
| --- | --- |
| `AG_BASE_URL` | AllegroGraph URL, e.g. `http://127.0.0.1:10035` |
| `AG_USER` | Database username |
| `AG_PASSWORD` | Database password |
| `AG_REPO` | Repository name |
| `AG_RELEASE_GRAPH` | Named graph to replace, e.g. `urn:safeline:dev:release` |

```sh
python scripts/start_local_allegrograph.py
```

The launcher starts AllegroGraph 9.0.3 on loopback, waits for the authenticated repository listing and creates the repository if needed. Open WebView at the displayed address.

Use `docker compose stop` between sessions and rerun the launcher to resume. The named volumes retain data and configuration; removing them deletes that state.

If migrating from the previous development launcher, stop and rename the existing `safeline-dev-agraph` container before running the new launcher:

```sh
docker stop safeline-dev-agraph
docker rename safeline-dev-agraph safeline-dev-agraph-before-compose
```

Keep the old container stopped. Compose uses the existing `safeline-dev-agraph-data` and `safeline-dev-agraph-etc` volumes, so retain the database credentials.

## Form configuration

[config/direct-hds.json](config/direct-hds.json) defines the form fields, validation rules, CSV columns and RDF mappings. Each entry in `fields` represents a CSV column. Field order determines the CSV column order. The `entities` section defines each resource's class, relation to the incident and identifier prefix. Changing a prefix changes the corresponding RDF identifiers on the next release.

Example field entry:

```json
{
  "victim_age": {
    "title": "Victim age",
    "type": "integer",
    "minimum": 0,
    "maximum": 130,
    "entity": "Victim",
    "term": "hds:reportedAgeYears",
    "legacyMissing": "None"
  }
}
```

This creates a numeric input, validates the age, stores it under `victim_age` in the CSV and maps it to `hds:reportedAgeYears` in RDF.

| Setting | Purpose |
| --- | --- |
| `title`, `type` | Field label and input type |
| `required`, `enum` | Required fields and allowed values |
| `minimum`, `maximum`, `minLength` | Input constraints |
| `default`, `multiline` | Default value and multiline input |
| `section`, `visible`, `generate` | Form section, visibility and automatic values |
| `entity`, `term` | RDF entity and property |
| `legacyMissing`, `omitFromRdf` | Historical missing markers and values excluded from RDF |

Supported types are `string`, `integer`, `number`, `boolean`, `date` and `date-time` (RFC 3339 with timezone). The `sections` object controls section titles, descriptions and collapsed state.

The form prefills `date_received` with today's date, which the reporter can edit. The server assigns the hidden `date_recorded` field on submission.

RDF mappings accept the prefixes `hds:`, `dc:`, `foaf:`, `geo:`, `schema:` and `dcterms:`, or full IRIs. The `sexualViolenceCategories` setting determines which local categories receive the official sexual-violence classification.

To add a field, select an existing CDM property, add an entry with an unused column name and check the applicable SHACL rules. Coordinate new ontology terms with the CDM maintainers. Reopen the form and test capture and publication using synthetic data. A stale form receives HTTP 409 if the configuration has changed. Adding a term to the ontology does not automatically add a form field.

### Ontology Browser

Log in as **Ontology administrator** to inspect the collected fields, input types, choices, constraints, defaults and automatically recorded values. The page includes a configuration example for adding fields.

The **Advanced** view contains the full Turtle for the shared CDM, shared shapes and SafeLine shapes, including SKOS concepts and relations. Source inspection reads only vocabulary, validation rules and field definitions. Configuration changes are made in the JSON file.

## Ontology and SHACL

| File | Purpose |
| --- | --- |
| `ontology/hds-cdm.ttl` | Shared HDS classes, properties and concepts |
| `ontology/hds-cdm-shapes.ttl` | Shared HDS validation rules |
| `ontology/safeline-shapes.ttl` | SafeLine-specific release rules |

The bundled CDM and shapes extend [upstream revision b9e51dcc](https://github.com/VODAN-Development/HDS-Centralized-Common-Data-Model/tree/b9e51dcc65a71054bec7120987033ece63e163a8). Use the bundled model until the proposed terms and shapes are present in the central repository. The upstream license is in [ontology/HDS-LICENSE](ontology/HDS-LICENSE).

### Model selection and updates

SafeLine defaults to the local Turtle files. Once the proposed terms and shapes are available on central `main`, set `HDS_MODEL_SOURCE` to the official archive URL in `.env.example`, restart and select **Refresh model now** to bypass any older cache.

When using the official archive:

1. Reuse the loaded model in memory or a recent disk cache.
2. Download the archive when the refresh interval expires. Check that the configured classes and properties exist. Missing terms or invalid model files block publication.
3. If GitHub cannot be reached, use the cached archive regardless of age, or the local files if no readable cached ZIP exists.

The administrator can refresh the model manually. The browser displays the source, revision and check times. During publication, pySHACL validates the release together with the vocabulary, using both sets of shapes. Only release triples are published.

| Optional setting | Default |
| --- | --- |
| `SAFELINE_DIRECT_MAPPING` | `config/direct-hds.json` |
| `HDS_MODEL_SOURCE` | `ontology/hds-cdm.ttl` |
| `HDS_MODEL_FALLBACK` | `ontology/hds-cdm.ttl` and companion shapes |
| `HDS_MODEL_REFRESH_SECONDS` | `3600` seconds per process; zero checks each model request |
| `HDS_MODEL_CACHE_DIR` | `instance/hds-models` (contains `official.zip`) |
| `SAFELINE_RELEASE_CSV` | `reports.csv` in the working directory |

Remove any obsolete `HDS_SHARED_SHAPES` override. The shared shapes are loaded alongside the CDM. Restart after changing deployment settings or local Turtle files. Project-relative model paths resolve from the project directory. Environment variables override `.env` in the application; the local database launcher reads the project `.env`.

## RDF data and identification

Each incident ID supplies the incident's RDF identifier. SafeLine stores one registration per incident ID. Preserve identifiers and RDF bindings when republishing records. SafeLine generates the ID when a report is saved: the organisation ID, the year and a running number per organisation, for example `KCEI-2026-0007` (`SL` when no organisation is given). Numbers are never reused, also after a deletion. Reviewers can correct or delete a report on the reviewer page; its ID never changes. AllegroGraph shows edits and deletions after the next upload, because each upload replaces the whole release graph.

### Registration

| CSV column | RDF property | Meaning |
| --- | --- | --- |
| `org_id` | `hds:reportingOrganisationId` | Identifier of the reporting organisation; does not imply involvement in the incident |
| `input_by` | `hds:enteredByText` | Person who entered the report, not necessarily the reporter or source author |
| `date_received` | `hds:dateReportReceived` | Day the organisation received the report |
| `date_recorded` | `hds:dateReportRecorded` | Day SafeLine registered the report |

### Incident details and sources

- `hds:incidentDate` represents the reported occurrence date as `xsd:date`. It is not necessarily the known beginning (`schema:startDate`), and the receipt and registration dates do not establish when the incident happened.
- `hds:VictimDetails` and `hds:PerpetratorDetails` can describe several people. Reported characteristics do not necessarily apply to each person. The victim count belongs to the incident and the perpetrator count to the linked group.
- A `foaf:Document` is linked through `hds:sourceDocument` only if `pub_type`, `pub_date` or `pub_link` contains source information. Empty or whitespace-only fields supply no source information.

### Validation rules

| Rule | Shared HDS | SafeLine |
| --- | --- | --- |
| Incident classification and counts | Scheme membership; nonnegative integer victim count | Explicit incident type; at most one count and domain, limited to sexual violence when emitted |
| Dates and categories | Occurrence and registration dates; known start as date or timestamp, end as timestamp | Single dates and closed violence/time-of-day lists |
| Location | Optional place names; latitude from -90 to 90 and longitude from -180 to 180 | One float per coordinate on an explicitly typed location |
| Victim and perpetrator details | Typed links; nonnegative age and perpetrator count; text for gender and affiliation | Single age/count, age up to 130, configured gender options |
| Source document | Document link, free-text locator and publication date or timestamp | Single publication date at day precision |

SafeLine's data-entry defaults and choices remain in `config/direct-hds.json`. Database integer limits are checked during upload.

## CSV, privacy and publication

- Reports are saved atomically as UTF-8 CSV. Existing columns may be reordered or missing; new columns remain blank for old records. Unknown or duplicate columns, malformed rows, busy files and duplicate identifiers block saving. Stop all workers before clearing a leftover lock file. Renaming or removing columns requires deliberate reconciliation; counts of zero are retained during conversion.
- Reviewers see `reports.csv`. The publication action uses the approved file selected by `SAFELINE_RELEASE_CSV` if configured.
- De-identify data upstream and agree on location precision and release fields before publishing real records. Keep the approved CSV, field configuration, CDM revision and both sets of shapes for reproducibility.
- Invalid data blocks the database write. Valid releases replace only `AG_RELEASE_GRAPH` in a single SPARQL request.

If migrating existing releases to the newer RDF identifiers, rebuild the approved CSV into a separate named graph, compare totals and detail queries, and then update consumers. Keep the original data and vocabulary.

Use [queries/hds-incident-counts.rq](queries/hds-incident-counts.rq) without inference for incident and victim totals. Run the six queries in [sample_queries.sparql](sample_queries.sparql) separately for details.

## Main files

| File | Purpose |
| --- | --- |
| `app.py` | Flask routes and roles |
| `templates/form.html` | HTML form |
| `config/direct-hds.json` | Field configuration |
| `schema.py` | Typed input values and limits |
| `report_csv.py` | CSV storage |
| `hds_model.py` | Model selection |
| `csv_reports_to_rdf.py` | RDF conversion and SHACL validation |
| `tests/fixtures/` | Reference CSV and RDF |

## Testing

```sh
python -m unittest discover -s tests -v
```

The 12 offline functional tests cover model loading, caching, fallback, CSV conversion, sign-in, form capture, model inspection and publication. The publication test runs the outgoing SPARQL in an in-memory RDF dataset and checks incident and victim totals.

```sh
python tests/run_local_allegrograph.py
```

The live acceptance test requires Docker. It uses a disposable, loopback-only AllegroGraph 9.0.3 instance to test publication, repeat publication, corrections, invalid releases, graph isolation and persistence after restart.

Use synthetic data for testing.

## License

See [LICENSE](LICENSE).
