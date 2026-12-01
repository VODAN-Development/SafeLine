"""Load an HDS vocabulary and retain the last compatible Git version."""

import hashlib
from http.client import HTTPException
import logging
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit
from urllib.request import urlopen

from hds_mapping import ENTITY_LINKS, REUSED_PROPERTIES, SCHEMA, configured_path, load_profile
from input_schema import generate_schema, load_shapes
from dotenv import dotenv_values
from rdflib import Graph, OWL, RDF, RDFS, SKOS, XSD

PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_MODEL = PROJECT_ROOT / "ontology" / "hds-cdm.ttl"
DEFAULT_EXTENSION = PROJECT_ROOT / "ontology" / "safeline-extension.ttl"
LOGGER = logging.getLogger(__name__)


# Scalar datatypes come from Turtle. Fixed links and field placement are part of
# the CSV layout. Counts must stay integers for the published aggregate.


def check_profile(cdm, extension, profile, shapes):
    # Validate exactly the model used for schema generation and conversion.
    graph = cdm + extension
    terms = profile.terms
    for role, target in terms.items():
        for flag in graph.objects(target, OWL.deprecated):
            if flag.toPython() is True:
                raise ValueError(f"Deprecated HDS term for {role}: {target}")

    for role in ["Incident", *ENTITY_LINKS]:
        kinds = set(graph.objects(terms[role], RDF.type))
        if not kinds.intersection({OWL.Class, RDFS.Class}):
            raise ValueError(f"HDS model lacks the required declaration for {role}")
    if (terms["sexualViolence"], RDF.type, SKOS.Concept) not in graph:
        raise ValueError("HDS model lacks the required declaration for sexualViolence")

    link_ranges = {"incidentDomain": SKOS.Concept}
    for entity, link in ENTITY_LINKS.items():
        link_ranges[link] = terms[entity]
    for role, target_class in link_ranges.items():
        predicate = terms[role]
        kinds = set(graph.objects(predicate, RDF.type))
        standard_location = predicate == SCHEMA.location
        declared_link = OWL.ObjectProperty in kinds
        if standard_location and RDF.Property in kinds:
            declared_link = True
        if not declared_link or OWL.DatatypeProperty in kinds:
            raise ValueError(f"HDS model lacks the required declaration for {role}")
        # The map reuses schema:location across several classes. Its standard
        # declaration need not specify a global domain or range.
        domains = set(graph.objects(predicate, RDFS.domain))
        ranges = set(graph.objects(predicate, RDFS.range))
        if (domains or not standard_location) and domains != {terms["Incident"]}:
            raise ValueError(f"Incompatible direct HDS domain for {role}")
        if (ranges or not standard_location) and ranges != {target_class}:
            raise ValueError(f"Incompatible direct HDS range for {role}")

    for binding in profile.fields.values():
        owner = binding["entity"]
        role = binding["term"]
        predicate = terms[role]
        kinds = set(graph.objects(predicate, RDF.type))
        external = predicate == REUSED_PROPERTIES.get(role)
        if OWL.ObjectProperty in kinds or OWL.Class in kinds:
            raise ValueError(f"Incompatible direct HDS property for {role}")
        if OWL.DatatypeProperty not in kinds and not (external and RDF.Property in kinds):
            raise ValueError(f"HDS model lacks the required declaration for {role}")
        domains = set(graph.objects(predicate, RDFS.domain))
        if domains or not external:
            if domains != {terms[owner]}:
                raise ValueError(f"Incompatible direct HDS domain for {role}")
        ranges = set(graph.objects(predicate, RDFS.range))
        if role == "victimCount" and ranges != {XSD.integer}:
            raise ValueError("The reporting query requires an integer victim count")
    # Check the scalar fields against SHACL before caching a candidate model.
    return graph, generate_schema(graph, shapes, profile)


def model_setting(name):
    value = os.getenv(name)
    if value is None:
        value = dotenv_values(PROJECT_ROOT / ".env").get(name)
    return value or str(DEFAULT_MODEL)


def local_model(path, extension, profile, shapes):
    graph = Graph().parse(Path(path).resolve().as_uri(), format="turtle")
    return check_profile(graph, extension, profile, shapes)


def load_hds_model(source=None):
    """Return the checked RDF vocabulary for inspection."""
    profile = load_profile()
    local, shared = load_shapes(profile.terms)
    model, _ = load_model_and_schema(source, profile, local + shared)
    return model


def load_model_and_schema(source, profile, shapes):
    """Select a compatible model and retain the schema used to check it."""
    extension_path = configured_path("SAFELINE_EXTENSION", DEFAULT_EXTENSION)
    extension = Graph().parse(extension_path, format="turtle")
    if source is None:
        configured = model_setting("HDS_MODEL_SOURCE")
        source = configured if "://" in configured else PROJECT_ROOT / configured
    location = str(source)
    if not location.lower().startswith("https://"):
        if "://" in location:
            raise ValueError(f"Unsupported model URL scheme: {urlsplit(location).scheme}")
        return local_model(source, extension, profile, shapes)

    directory = configured_path("HDS_MODEL_CACHE_DIR", "instance/hds-models")
    cache = directory / ("cdm-" + hashlib.sha256(location.encode()).hexdigest() + ".nt")
    try:
        with urlopen(location, timeout=10) as response:
            payload = response.read()
            try:
                graph = Graph().parse(data=payload, publicID=response.geturl(), format="turtle")
            except Exception as exc:
                # RDFLib can raise different parser exceptions for malformed Turtle.
                raise ValueError("Invalid HDS Turtle document") from exc
        combined = check_profile(graph, extension, profile, shapes)
    except (OSError, HTTPException, ValueError) as exc:
        if cache.is_file():
            LOGGER.warning("HDS update rejected (%s); using the last compatible model.", type(exc).__name__)
            return check_profile(Graph().parse(cache, format="nt"), extension, profile, shapes)
        if isinstance(exc, ValueError):
            raise
        fallback = model_setting("HDS_MODEL_FALLBACK")
        if "://" in fallback:
            raise ValueError("HDS_MODEL_FALLBACK must be a local Turtle file") from exc
        LOGGER.warning("HDS source unavailable and cache empty; checking the local fallback.")
        return local_model(PROJECT_ROOT / fallback, extension, profile, shapes)

    # Cache only the downloaded CDM. N-Triples preserves resolved relative IRIs.
    directory.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=directory, delete=False) as handle:
        temporary = Path(handle.name)
    try:
        graph.serialize(destination=temporary, format="nt")
        os.replace(temporary, cache)
    finally:
        temporary.unlink(missing_ok=True)
    return combined
