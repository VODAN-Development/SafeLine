"""Load the official vocabulary and rules together. The form has its own local configuration."""
from dataclasses import dataclass
from http.client import IncompleteRead
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
import time
from urllib.request import urlopen
from zipfile import is_zipfile, ZipFile

from rdflib import Graph, OWL, RDF, RDFS

from hds_mapping import HDS, ROOT, project_settings, property_iri

REPOSITORY = "VODAN-Development/HDS-Centralized-Common-Data-Model"
OFFICIAL_SOURCE = f"https://codeload.github.com/{REPOSITORY}/zip/refs/heads/main"
DEFAULT_MODEL = ROOT / "ontology/hds-cdm.ttl"


class ModelError(ValueError):
    """A model problem that can be explained without including report data."""


@dataclass
class ActiveModel:
    """Four Turtle sources for inspection, plus the two combined graphs used at publication."""
    sources: dict
    graph: Graph
    shapes: Graph
    source: str
    revision: str
    last_success: float
    last_check: float
    use_until: float


def read_sources(force):
    """Read the four Turtle sources. Only an unavailable network permits using older files."""
    now = time.time()
    settings = project_settings()
    if settings.get("HDS_SHARED_SHAPES"):
        raise ModelError("Clear HDS_SHARED_SHAPES. Place hds-cdm-shapes.ttl beside the CDM.")
    interval = int(settings.get("HDS_MODEL_REFRESH_SECONDS") or 3600)
    if interval < 0:
        raise ModelError("Set a nonnegative model refresh interval.")
    path = settings.get("HDS_MODEL_SOURCE") or OFFICIAL_SOURCE
    revision = ""
    downloaded = checked = 0
    expires = now + interval
    if path == OFFICIAL_SOURCE:
        cache = ROOT / (settings.get("HDS_MODEL_CACHE_DIR") or "instance/hds-models") / "official.zip"
        # Only an intact ZIP can be an offline source. Missing RDF terms are checked separately.
        cached = cache.is_file() and is_zipfile(cache)
        downloaded = cache.stat().st_mtime if cached else 0
        source = "Disk cache"
        if force or not downloaded or now >= downloaded + interval:
            checked = now
            try:
                # One branch archive keeps the vocabulary and rules on the same Git commit.
                with urlopen(OFFICIAL_SOURCE, timeout=10) as response:
                    data = response.read()
            except (OSError, IncompleteRead):
                if cached:
                    source = "Disk cache (GitHub unavailable)"
                else:
                    path = settings.get("HDS_MODEL_FALLBACK") or DEFAULT_MODEL
                    source = "Local fallback"
            else:
                # Store the revision we actually received, even when a field later needs a manual fix.
                # Atomic replacement prevents another worker from reading a half-written archive.
                cache.parent.mkdir(parents=True, exist_ok=True)
                with NamedTemporaryFile(dir=cache.parent, delete=False) as handle:
                    temporary = Path(handle.name)
                try:
                    temporary.write_bytes(data)
                    temporary.replace(cache)
                finally:
                    temporary.unlink(missing_ok=True)
                downloaded = cache.stat().st_mtime
                source = "Official GitHub download"
        else:
            expires = downloaded + interval
    else:
        source = "Local file"

    if path == OFFICIAL_SOURCE:
        try:
            # Read only the official pair. The archive comment carries the Git revision.
            with ZipFile(cache) as archive:
                directory = "HDS-Centralized-Common-Data-Model-main/"
                revision = archive.comment.decode("ascii")
                base = f"https://raw.githubusercontent.com/{REPOSITORY}/{revision or 'main'}/"
                cdm = Graph().parse(data=archive.read(directory + "hds-cdm.ttl"),
                                    format="turtle", publicID=base + "hds-cdm.ttl")
                shared = Graph().parse(data=archive.read(directory + "hds-cdm-shapes.ttl"),
                                       format="turtle", publicID=base + "hds-cdm-shapes.ttl")
        except Exception as exc:
            raise ModelError("Cannot read the official model and shapes in official.zip. Refresh the model.") from exc
    else:
        if "://" in str(path):
            raise ModelError("Select the official GitHub archive or a local Turtle file.")
        path = ROOT / path
        # A local CDM always travels with the shapes from its own directory.
        cdm = Graph().parse(path, format="turtle")
        shared = Graph().parse(path.with_name("hds-cdm-shapes.ttl"), format="turtle")
        source = f"{source}: {path}"
    extension = Graph().parse(ROOT / (settings.get("SAFELINE_EXTENSION") or "ontology/safeline-extension.ttl"))
    local = Graph().parse(ROOT / "ontology/safeline-shapes.ttl")
    sources = {"Shared HDS CDM": cdm, "SafeLine extension": extension,
               "Shared HDS SHACL": shared, "SafeLine SHACL": local}
    # RDFLib's + combines statements. The browser retains the four originals to show their provenance.
    return ActiveModel(sources, cdm + extension, shared + local, source, revision, downloaded, checked, expires)


_active = None
_model_lock = Lock()


def load_active_model(profile, *, force=False):
    """Return a vocabulary containing the configured identifiers, or raise a named model error."""
    global _active
    # Flask can run a reviewer and administrator in different threads. Let one refresh finish first.
    with _model_lock:
        if force or _active is None or time.time() >= _active.use_until:
            _active = None
            _active = read_sources(force)
        model = _active

    # Check names only. SHACL, including any new upstream constraints, runs on the actual release.
    graph = model.graph
    properties = {HDS.incidentDomain}
    for entity in profile["entities"].values():
        term = property_iri(entity["class"])
        if (term, RDF.type, OWL.Class) not in graph and (term, RDF.type, RDFS.Class) not in graph:
            raise ModelError(f"Missing RDF class {term}. Check direct-hds.json and the loaded vocabulary.")
        if "link" in entity:
            properties.add(property_iri(entity["link"]))
    for name, field in profile["fields"].items():
        if name != "incident_id":
            properties.add(property_iri(field["term"]))
    for term in properties:
        # Some external properties (e.g. dcterms:description) occur as predicates without a local declaration.
        kinds = set(graph.objects(term, RDF.type))
        if not kinds.intersection({RDF.Property, OWL.DatatypeProperty, OWL.ObjectProperty, OWL.AnnotationProperty}):
            if (None, term, None) not in graph:
                raise ModelError(f"Missing RDF property {term}. Check direct-hds.json and the loaded vocabulary.")
    return model
