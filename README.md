# SafeLine

SafeLine records incidents through a static reporting form and publishes validated RDF directly in the Humanitarian Data Space Common Data Model (HDS CDM).

## Local setup

Use Python 3.12 and install the project dependencies in an activated virtual environment with `python -m pip install -r requirements.txt`. Copy `.env.example` to `.env`. Set a private session key and separate reporter and reviewer passwords. From the project root, run `python app.py` and open http://127.0.0.1:5000.

### AllegroGraph development repository

Start Docker Desktop with Linux containers or a local Docker Engine. Set AG_BASE_URL, AG_REPO, AG_USER, AG_PASSWORD and AG_RELEASE_GRAPH in .env. Use a loopback URL such as http://127.0.0.1:10035 and an absolute release graph identifier such as urn:safeline:dev:release. Run:

```sh
python scripts/start_local_allegrograph.py
```

The launcher starts or reuses AllegroGraph 9.0.3 in safeline-dev-agraph. Its named volumes retain repository data and configuration. Stop it with `docker stop safeline-dev-agraph`; run the launcher again to resume. To verify development storage, publish a synthetic release, record the aggregate for its named graph, stop and resume the container, then repeat the query before publishing again.

## Static release workflow

1. Sign in as a reporter. Submitting the form appends one row to reports.csv in the working directory.
2. Sign in as a reviewer. Use the AllegroGraph upload button. For synthetic testing the input defaults to reports.csv. Set SAFELINE_RELEASE_CSV to select an approved release file. De-identification is an upstream responsibility.
3. The converter loads the shared CDM and local extension and checks the classes, properties and value types used by SafeLine. It builds explicit RDF statements with stable identifiers and the terms in config/direct-hds.json.
4. The release must satisfy the configured shared shapes and the local SafeLine rules. Invalid data produces HTTP 422 before upload. A valid AllegroGraph publication replaces the configured named graph. The other named graphs remain available.
5. Run queries/hds-incident-counts.rq with inference disabled for the default mapping. For a custom mapping, `python hds_mapping.py` prints the corresponding aggregate. Run each SELECT in sample_queries.sparql separately for detail reports using the bundled vocabulary.

## Model configuration

The backend reads three Turtle files:

- `ontology/hds-cdm.ttl` contains the subset of the supplied HDS CDM map used by this pipeline. It uses a provisional HDS namespace until the official Turtle is available.
- `ontology/safeline-extension.ttl` defines local roles and fields under `urn:safeline:extension:`, including victim details, violence categories and reporting dates. Set `SAFELINE_EXTENSION` to select a different local file.
- `ontology/safeline-shapes.ttl` defines SafeLine's release rules. `HDS_SHARED_SHAPES` optionally selects an additional reviewed SHACL file from the shared model owners.

`HDS_MODEL_SOURCE` selects the shared CDM from a local Turtle file or a raw HTTPS Git URL. SafeLine combines it with the local extension in one RDF graph for compatibility checks, JSON Schema generation and direct CSV conversion. For HTTPS sources, the per-URL cache contains only the last compatible shared CDM. The current extension and shapes are checked again on every load. If Git is unavailable, SafeLine uses that cache or the local `HDS_MODEL_FALLBACK` on a cold start. A retrieved but incompatible model without a compatible cache blocks publication.

The profile selected by `SAFELINE_DIRECT_MAPPING` binds the CSV roles. Its `namespace` setting applies to HDS-owned terms. For an official revision with different IRIs, update the profile and matching references in the extension and shared shapes. Pin the shared revision and retain the extension, shapes and profile used for each release.

**Updating an existing installation.** If your `.env` explicitly names `ontology/hds-provisional.ttl`, change those paths to `ontology/hds-cdm.ttl`. Keep any configured Git URL directed at the shared CDM. The form columns and record identifiers are stable. Detail predicates and several entity types now have new IRIs. To update existing RDF, regenerate from the approved CSV into a separate named graph, compare counts and detail queries, then switch consumers. Existing graphs change only when republished.

## Generate the input schema

Run `python input_schema.py --output safeline-input.schema.json` to export JSON Schema (Draft 2020-12). Omit --output to print it. The application derives the schema from the configured Turtle and SHACL when handling a submission or release. The existing HTML and its CSV header order remain static. The schema describes a normalized record, with absent optional cells omitted; the reporting form also supplies defaults and requires an incident date.

SafeLine selects the incident and four linked entity classes. Its 23 historical value columns have local names. SafeLine selects additional fields explicitly in the local profile. For example, setting `"additionalProperties": {"urn:example:score": "Incident"}` admits that exact datatype property on Incident after the ontology declares it. The default empty object admits no extra properties. Its full IRI is the JSON key and release CSV header. The static HTML cannot collect these extra values. A reporter can still save a static record when a shared shape requires an approved extra field. The upstream release file must supply that value before publication. Class links, the incident identifier and the conditional domain assignment are SafeLine conventions.

Turtle ranges and SHACL datatypes must agree. Supported scalar types are string, integer, float, boolean, date and timezone-qualified date-time. The generator combines applicable property shapes with direct paths, class targets (including attached property shapes) and targets on subjects that already have the property. It derives required fields for class-targeted minimum counts, enum intersections, inclusive bounds and length limits. One flat cell holds one value. More than one required value, an incompatible datatype or a complex path on a selected class blocks generation. RDF-only constraints, including node-level relations, are evaluated by pySHACL before publication. A JSON Schema pass alone does not authorize release.

The local profile contains the shared HDS namespace, optional IRI overrides, the domain category rule and additional property approvals. The ontology and SHACL carry field semantics. To try a change, edit a local model or shared-shape snapshot and rerun the generator. Avoid editing exported schemas by hand.

A release CSV may omit optional columns or reorder them. Every supplied header must be unique and present in the active input schema. Each nonblank record must have exactly as many cells as its header, including empty trailing cells. A structural error anywhere rejects the whole release before export or upload. A reserved approval whose property disappears, changes entity or is deprecated makes that model incompatible. HTTPS updates can still use a previously cached compatible model; its approved values are preserved. Local incompatible models fail directly. The static form appends only under its exact header order and writes booleans as true or false.

The current application serves `templates/form.html` directly. The exported JSON file is the integration point for a future form: use `properties` and `required` for the selected inputs, and each property's type, format, enum and bounds for validation. RDF-bound fields include `x-rdf-class` and `x-rdf-property`. Layout and widgets belong to that consumer. The current submission endpoint accepts one value per static CSV field.

## Verification

```sh
python -m unittest discover -s tests -v
python tests/run_local_allegrograph.py
```

The first command uses synthetic data. The second starts a disposable loopback-only AllegroGraph server with independent credentials, exercises the reviewer workflow, restarts the container, checks the corrected release and a separate graph, and removes its temporary storage. It leaves the persistent development repository alone.

For local acceptance, submit a synthetic incident in the browser and check its ID and victim count as a reviewer. Publish twice and query the named graph. Verify the same counts after restarting the development container. The provisional model is sufficient for these checks. Before publishing real records, obtain the reviewed HDS ontology and matching shapes, confirm the provisional field meanings with their owners, and agree the approved de-identified release input.

See [LICENSE](LICENSE) for reuse terms.
