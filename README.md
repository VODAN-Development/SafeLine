# SafeLine

SafeLine records incidents of sexual violence in humanitarian contexts and converts CSV reports to RDF using the Humanitarian Data Space Common Data Model (HDS CDM).

- Reporters submit incident reports.
- Reviewers inspect the reports and publish an approved dataset to AllegroGraph.
- Administrators inspect the form configuration, ontology and SHACL shapes.

## Architecture

```mermaid
flowchart TD
    F["Field configuration (JSON)"] --> H["Reporting form and input validation"]
    H --> C["CSV"]
    C --> R["CSV to RDF"]
    F --> R
    R --> V["SHACL validation"]
    O["HDS CDM (Turtle)"] --> V
    S["Shared and SafeLine SHACL shapes"] --> V
    V --> A["AllegroGraph"]
```

The form and RDF converter use the same field configuration. Before publication, SafeLine checks that the configured RDF terms exist in the CDM and validates the data against the shared and local SHACL rules. Only validated report data is published.

## Local setup

Requirements: Python 3.12 and, for local RDF storage, Docker with Docker Compose v2.

1. Activate a Python virtual environment and install the dependencies:

   ```sh
   python -m pip install -r requirements.txt
   ```

2. Copy `.env.example` to `.env`. Set `SECRET_KEY`, `REPORTER_PASSWORD`, `REVIEWER_PASSWORD` and, optionally, `ADMIN_PASSWORD`. Use separate passwords for the different roles. An empty administrator password disables that role.

3. Start the application:

   ```sh
   python app.py
   ```

4. Open <http://127.0.0.1:5000>.

### AllegroGraph

Set the following variables in `.env`:

| Variable | Description |
| --- | --- |
| `AG_BASE_URL` | AllegroGraph URL, e.g. `http://127.0.0.1:10035` |
| `AG_REPO` | Repository name |
| `AG_USER` | Database username |
| `AG_PASSWORD` | Database password |
| `AG_RELEASE_GRAPH` | Named graph for the release, e.g. `urn:safeline:dev:release` |

Start the local AllegroGraph 9.0.3 instance:

```sh
python scripts/start_local_allegrograph.py
```

The script starts Docker Compose and creates the repository if needed. Open WebView at the displayed address. Use `docker compose stop` to stop the service and run the script again to resume. Data and configuration are stored in named Docker volumes. Removing those volumes deletes the stored data.

## Form configuration

[config/direct-hds.json](config/direct-hds.json) defines the form fields, validation rules, CSV columns and RDF mappings. The `entities` section defines the RDF classes, links and identifier prefixes. The order of the fields determines the CSV column order.

For example, the victim age field is defined as:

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

This creates a numeric form field, stores its value in the `victim_age` CSV column and maps it to `hds:reportedAgeYears` during RDF conversion.

| Setting | Purpose |
| --- | --- |
| `title`, `type` | Field label and input type |
| `required`, `enum` | Required fields and allowed values |
| `minimum`, `maximum`, `minLength` | Input constraints |
| `default`, `multiline` | Default value and text input layout |
| `section`, `visible`, `generate` | Form layout, visibility and automatic values |
| `entity`, `term` | RDF resource and property |
| `legacyMissing`, `omitFromRdf` | Values to exclude from RDF |

Supported types are `string`, `integer`, `number`, `boolean`, `date` and `date-time`. The top-level `sections` object controls the form sections. `date_received` defaults to today and is editable; `date_recorded` is assigned by the server.

To add a field, select an existing CDM property, add an entry with a unique CSV column name and check the applicable SHACL rules. If the property does not exist, agree on its definition with the CDM maintainers first. Reopen the form and test the new field using synthetic data. Changing the ontology alone does not add fields to the form.

### Ontology Browser

Log in as **Ontology administrator** to view the current form fields, input types, constraints and configuration examples. The **Advanced** view contains the shared CDM and both sets of SHACL shapes. The browser is read-only; changes to the form are made in the JSON file.

## Ontology and SHACL

SafeLine uses the [shared HDS CDM](https://github.com/VODAN-Development/HDS-Centralized-Common-Data-Model).

| File | Purpose |
| --- | --- |
| `ontology/hds-cdm.ttl` | Shared classes, properties and concepts |
| `ontology/hds-cdm-shapes.ttl` | Shared validation rules |
| `ontology/safeline-shapes.ttl` | SafeLine-specific release constraints |

The shared rules define general constraints, such as nonnegative counts and valid coordinates. The local rules restrict the data to SafeLine's field choices, bounds and single-value constraints.

The bundled CDM includes proposed shared terms for incident reporting. Use the local model until these terms and their shapes are available in the central repository. The upstream license is included in [ontology/HDS-LICENSE](ontology/HDS-LICENSE).

### Model loading

By default, SafeLine uses the local Turtle files. To use the central repository, set `HDS_MODEL_SOURCE` to the official archive URL in `.env.example` and restart the app.

When using GitHub, SafeLine reuses the loaded model and then the disk cache until the refresh interval expires. If the download fails, it uses the cached archive or the local files when no readable cache exists. An incompatible downloaded model blocks publication rather than silently reverting to an older vocabulary.

An administrator can bypass the refresh interval with **Refresh model now**. The browser shows the active source, revision and update times.

| Optional setting | Default |
| --- | --- |
| `SAFELINE_DIRECT_MAPPING` | `config/direct-hds.json` |
| `HDS_MODEL_SOURCE` | `ontology/hds-cdm.ttl` |
| `HDS_MODEL_FALLBACK` | `ontology/hds-cdm.ttl` |
| `HDS_MODEL_CACHE_DIR` | `instance/hds-models` |
| `HDS_MODEL_REFRESH_SECONDS` | `3600` seconds |
| `SAFELINE_RELEASE_CSV` | `reports.csv` |

The shared shapes are loaded from the same directory or archive as the CDM. Restart the application after changing deployment settings or local Turtle files.

## RDF data

Each CSV record represents an incident. The incident ID determines its RDF identifier. Related resources hold location, victim details, perpetrator details and source document information.

- `hds:incidentDate` describes the reported occurrence date, not necessarily the start of the incident.
- `hds:dateReportReceived` and `hds:dateReportRecorded` describe the receipt and registration of the report.
- Victim and perpetrator details may describe groups of people. Recorded characteristics do not necessarily apply to each person in the group.
- A source document is included only when source information is available.

## Release and queries

Reporters save records to `reports.csv`. Reviewers can inspect the records and publish them. Set `SAFELINE_RELEASE_CSV` to publish a separate approved CSV instead.

The converter matches values by CSV column name. Unknown or duplicate columns, invalid data and failed SHACL validation prevent publication. A successful release replaces only the named graph specified by `AG_RELEASE_GRAPH`.

Before publishing real reports, remove identifying information as appropriate and review location precision and release fields.

Use [queries/hds-incident-counts.rq](queries/hds-incident-counts.rq) for incident and victim totals and [sample_queries.sparql](sample_queries.sparql) for example detail queries.

## Main files

| File | Purpose |
| --- | --- |
| `app.py` | Flask routes, authentication and publication |
| `config/direct-hds.json` | Field configuration |
| `templates/form.html` | Dynamic reporting form |
| `schema.py` | Input validation |
| `report_csv.py` | CSV storage |
| `hds_mapping.py` | RDF term mappings and configuration loading |
| `hds_model.py` | Model loading and caching |
| `csv_reports_to_rdf.py` | RDF conversion and SHACL validation |
| `tests/` | Functional and integration tests |

## Testing

Run the functional tests:

```sh
python -m unittest discover -s tests -v
```

Run the live AllegroGraph integration test (requires Docker):

```sh
python tests/run_local_allegrograph.py
```

Use synthetic records for testing.

## License

See [LICENSE](LICENSE).
