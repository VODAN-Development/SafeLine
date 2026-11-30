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

### Optional Fuseki backend

Set FUSEKI_ADMIN_USER and FUSEKI_ADMIN_PASSWORD for your server. The bundled Docker Compose service uses admin and the password from .env. Start it with `docker compose up -d fuseki`. Set FUSEKI_BASE to match the mapped local port. The app replaces the default graph in the existing /sord dataset. This is the Fuseki dataset address. The bundled Compose command uses an in-memory dataset for development.

## Static release workflow

1. Sign in as a reporter. Submitting the form appends one row to reports.csv in the working directory.
2. Sign in as a reviewer. Use the AllegroGraph upload button. The optional Fuseki endpoint accepts an authenticated reviewer POST to /convert_and_upload. For synthetic testing the input defaults to reports.csv. Set SAFELINE_RELEASE_CSV to select an approved release file. De-identification is an upstream responsibility.
3. The converter loads the configured HDS model and checks the classes, properties and value types used by SafeLine. It builds explicit RDF statements with stable identifiers and the terms in config/direct-hds.json.
4. The release must satisfy the configured shared shapes and the local SafeLine rules. Invalid data produces HTTP 422 before upload. A valid AllegroGraph publication replaces the configured named graph. The other named graphs remain available.
5. Run queries/hds-incident-counts.rq with inference disabled for the default mapping. For a custom mapping, `python hds_mapping.py` prints the corresponding aggregate. Run each SELECT in sample_queries.sparql separately for detail reports using the bundled vocabulary.

## Model configuration

HDS_MODEL_SOURCE selects a local Turtle file or raw HTTPS Git URL. A compatible remote revision is cached per URL. If the source is unreachable the converter checks the cache, then the local HDS_MODEL_FALLBACK on a cold start. An invalid remote model with no compatible cache blocks publication. Pin the Git revision to reproduce a release.

SAFELINE_DIRECT_MAPPING selects the application profile. HDS_SHARED_SHAPES optionally selects a reviewed, matching local Turtle file. The form and local quality rules are owned by SafeLine. SafeLine can generate an input schema using the provisional or official vocabulary. See .env.example for defaults.

## Generate the input schema

Run `python input_schema.py --output safeline-input.schema.json` to export JSON Schema (Draft 2020-12). Omit --output to print it. The application derives the schema from the configured Turtle and SHACL when handling a submission or release. The existing HTML and its CSV header order remain static. The schema describes a normalized record, with absent optional cells omitted; the reporting form also supplies defaults and requires an incident date.

SafeLine selects the incident and four linked entity classes. Its 23 historical value columns have local names. SafeLine selects additional fields explicitly in the local profile. For example, setting `"additionalProperties": {"urn:example:score": "Incident"}` admits that exact datatype property on Incident after the ontology declares it. The default empty object admits no extra properties. Its full IRI is the JSON key and release CSV header. The static HTML cannot collect these extra values. A required extra value must come from the release source or a future form update. Class links, the incident identifier and the conditional domain assignment are SafeLine conventions.

Turtle ranges and SHACL datatypes must agree. Supported scalar types are string, integer, float, boolean, date and timezone-qualified date-time. The generator combines applicable property shapes with direct paths, class targets (including attached property shapes) and targets on subjects that already have the property. It derives required fields for class-targeted minimum counts, enum intersections, inclusive bounds and length limits. One flat cell holds one value. More than one required value, an incompatible datatype or a complex path on a selected class blocks generation. RDF-only constraints, including node-level relations, are evaluated by pySHACL before publication. A JSON Schema pass alone does not authorize release.

The local profile contains a namespace, optional per-role IRI overrides the domain category rule and additional property approvals. The ontology and SHACL carry field semantics. To try a change, edit a local model or shared-shape snapshot and rerun the generator. Avoid editing exported schemas by hand.

A release CSV may omit optional columns or reorder them. Every supplied header must be unique and present in the active input schema. Each nonblank record must have exactly as many cells as its header, including empty trailing cells. A structural error anywhere rejects the whole release before export or upload. A reserved approval whose property disappears, changes entity or is deprecated makes that model incompatible. HTTPS updates can still use a previously cached compatible model; its approved values are preserved. Local incompatible models fail directly. The static form appends only under its exact header order and writes booleans as true or false.

## Verification

```sh
python -m unittest discover -s tests -v
python tests/run_local_allegrograph.py
```

The first command uses synthetic data. The second starts a disposable loopback-only AllegroGraph server with independent credentials, exercises the reviewer workflow, restarts the container, checks the corrected release and a separate graph, and removes its temporary storage. It leaves the persistent development repository alone.

See [LICENSE](LICENSE) for reuse terms.
