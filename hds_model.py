"""Load one matched HDS vocabulary and SHACL pair for the form, browser and release."""
from dataclasses import dataclass
from io import BytesIO
import json
import logging
from pathlib import Path
from tempfile import NamedTemporaryFile
import time
from urllib.request import urlopen
from zipfile import ZipFile

from pyshacl import validate
from rdflib import Graph, OWL, RDF, RDFS, SH, SKOS

from hds_mapping import ENTITY_LINKS, HDS, REPORT_CLASSES, ROOT, SCHEMA, project_settings
from input_schema import generate_schema, property_shape_targets

REPOSITORY = "VODAN-Development/HDS-Centralized-Common-Data-Model"
OFFICIAL_SOURCE = f"https://codeload.github.com/{REPOSITORY}/zip/refs/heads/main"
DEFAULT_MODEL = ROOT / "ontology/hds-cdm.ttl"
DEFAULT_EXTENSION = ROOT / "ontology/safeline-extension.ttl"


@dataclass
class ActiveModel:
    """The vocabulary, validation rules and approved fields used together for one release."""
    # Keep the originals for the browser to identify the author of a term or rule.
    cdm: Graph
    extension: Graph
    shared_shapes: Graph
    local_shapes: Graph
    # The converter and form need the combined view of both authors' contributions.
    graph: Graph
    shapes: Graph
    profile: dict
    schema: dict
    source: str
    revision: str = ""
    last_success: float = 0
    last_check: float = 0
    refresh_failed: bool = False
    use_until: float = 0


def build_model(cdm, shared, settings, source):
    """Combine cdm and shared shapes with the files in settings. Return a checked snapshot labelled with source."""
    # parse reads a Turtle file into a graph of (subject, property, value) statements.
    extension = Graph().parse(ROOT / (settings.get("SAFELINE_EXTENSION") or DEFAULT_EXTENSION))
    local = Graph().parse(ROOT / "ontology/safeline-shapes.ttl")
    # RDFLib's + combines triples without modifying either source graph.
    graph = cdm + extension
    shapes = shared + local
    path = ROOT / (settings.get("SAFELINE_DIRECT_MAPPING") or "config/direct-hds.json")
    # The JSON object is the field allowlist. It remains in the same form that the maintainer edits.
    profile = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(profile.get("sexualViolenceCategories"), list):
        raise ValueError("Configure sexualViolenceCategories as a list of reported categories")
    # Check the only shared class and classification that conversion assigns directly.
    if (HDS.Incident, RDF.type, OWL.Class) not in cdm or (HDS.sexualViolence, RDF.type, SKOS.Concept) not in cdm:
        raise ValueError("Missing HDS Incident class or sexualViolence concept")
    if (HDS.incidentDomain, RDF.type, OWL.ObjectProperty) not in cdm:
        raise ValueError("Missing HDS incidentDomain relationship")
    # These are the two upstream links that SafeLine actually writes. SHACL
    # supplies their destination classes; local links are declared in the extension.
    for link, target in [(SCHEMA.location, REPORT_CLASSES["Location"]), (HDS.incidentDomain, SKOS.Concept)]:
        targets = set()
        # Find the shapes whose property path is this link. Other classes may use the same property differently.
        for rule, owners in property_shape_targets(shared, link):
            if HDS.Incident in owners:
                # sh:class specifies the class of the linked resource, for example dcterms:Location.
                targets.update(shared.objects(rule, SH["class"]))
        if targets != {target}:
            raise ValueError(f"Missing or incompatible incident link: {link}")
    for entity, link in ENTITY_LINKS.items():
        if link != SCHEMA.location and (link, RDFS.range, REPORT_CLASSES[entity]) not in extension:
            raise ValueError(f"Missing local relationship for {entity}")
    # Schema generation checks each approved binding. pySHACL checks the vocabulary
    # itself, including membership of the concepts in the official incident scheme.
    schema = generate_schema(graph, shapes, shared, profile)
    conforms, _, _ = validate(graph, shacl_graph=shared)
    if not conforms:
        raise ValueError("The vocabulary fails its shared SHACL rules")
    # Keep the combined graph for validation and each original graph for source labels in the browser.
    return ActiveModel(cdm, extension, shared, local, graph, shapes, profile, schema, source)


def model_from_zip(data, settings, source):
    """Parse archive bytes using local settings and label the resulting snapshot with its source and Git revision."""
    # Do not extract the zip to the filesystem. Only the two official filenames are needed.
    with ZipFile(BytesIO(data)) as archive:
        directory = "HDS-Centralized-Common-Data-Model-main/"
        # GitHub puts the commit hash in the ZIP comment; a local Turtle file has no such metadata.
        revision = archive.comment.decode("ascii")
        base = f"https://raw.githubusercontent.com/{REPOSITORY}/{revision or 'main'}/"
        # publicID tells RDFLib how to resolve identifiers relative to each Turtle document.
        cdm = Graph().parse(data=archive.read(directory + "hds-cdm.ttl"), format="turtle", publicID=base + "hds-cdm.ttl")
        shared = Graph().parse(data=archive.read(directory + "hds-cdm-shapes.ttl"), format="turtle", publicID=base + "hds-cdm-shapes.ttl")
    model = build_model(cdm, shared, settings, source)
    model.revision = revision
    return model


def read_cached(cache, settings):
    """Return a checked disk model, or None if the archive cannot be used."""
    try:
        # Keep the actual archive; the file date records the last successful replacement.
        model = model_from_zip(cache.read_bytes(), settings, "Disk cache")
        model.last_success = cache.stat().st_mtime
        return model
    except FileNotFoundError:
        return None
    except Exception as error:
        logging.warning("Ignoring unusable HDS cache: %s", error)
        return None


# Each application process keeps just its active model and the time it should check again.
_active = None


def load_active_model(*, force=False):
    """Return a usable model. The administrator can set force to check upstream immediately."""
    global _active
    now = time.time()
    # A fresh snapshot already contains the parsed graphs and generated schema. This path does no file or network I/O.
    if _active is not None and not force and now < _active.use_until:
        return _active

    settings = project_settings()
    interval = int(settings.get("HDS_MODEL_REFRESH_SECONDS") or 3600)
    if interval < 0:
        raise ValueError("The model refresh interval must be nonnegative")
    source = settings.get("HDS_MODEL_SOURCE") or OFFICIAL_SOURCE
    if settings.get("HDS_SHARED_SHAPES"):
        raise ValueError("Place hds-cdm-shapes.ttl beside the local CDM and clear HDS_SHARED_SHAPES")
    checked_upstream = False
    update_failed = False
    expires = now + interval
    model = None
    if source == OFFICIAL_SOURCE:
        directory = ROOT / (settings.get("HDS_MODEL_CACHE_DIR") or "instance/hds-models")
        cache = directory / "official.zip"
        # Expired archives are only parsed when the download fails. A cache hit
        # expires at the file's original deadline, even after an application restart.
        if not force and cache.is_file():
            deadline = cache.stat().st_mtime + interval
            if now < deadline:
                model = read_cached(cache, settings)
                if model is not None:
                    expires = deadline
        if model is None:
            checked_upstream = True
            try:
                # Read one branch archive with a timeout. The model and shapes therefore come from one commit.
                with urlopen(OFFICIAL_SOURCE, timeout=10) as response:
                    data = response.read()
                model = model_from_zip(data, settings, "Official GitHub download")
            except Exception as error:
                logging.warning("HDS update failed: %s", error)
                model = read_cached(cache, settings)
                update_failed = True
            else:
                model.last_success = now
                # A complete, validated archive replaces the previous one in a single rename.
                # Unique temporary files also let two local workers refresh independently.
                temporary = None
                try:
                    directory.mkdir(parents=True, exist_ok=True)
                    # Close the temporary file before renaming it; this also works on Windows.
                    with NamedTemporaryFile(dir=directory, delete=False) as temp:
                        temporary = Path(temp.name)
                        temp.write(data)
                    temporary.replace(cache)
                except OSError as error:
                    logging.warning("Using downloaded model without updating disk cache: %s", error)
                    if temporary is not None:
                        temporary.unlink(missing_ok=True)
        if model is None:
            source = settings.get("HDS_MODEL_FALLBACK") or DEFAULT_MODEL
    if model is None:
        # Offline installations and fallback both read a pair from one local directory.
        if "://" in str(source):
            raise ValueError("Use the official GitHub archive or a local Turtle file")
        path = ROOT / source
        cdm = Graph().parse(path, format="turtle")
        shared = Graph().parse(path.with_name("hds-cdm-shapes.ttl"), format="turtle")
        model = build_model(cdm, shared, settings, f"Local file: {path}")
        if update_failed:
            model.source = f"Local fallback: {path}"
    # The browser distinguishes an actual network check from reopening a previously downloaded file.
    if checked_upstream:
        model.last_check = now
        model.refresh_failed = update_failed
    # Install only a complete snapshot. Failed attempts are remembered only in memory.
    model.use_until = expires
    _active = model
    return model
