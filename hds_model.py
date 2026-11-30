"""Load an HDS vocabulary and retain the last compatible Git version."""

import hashlib
from http.client import HTTPException
import logging
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit
from urllib.request import urlopen

from hds_mapping import REUSED_PROPERTIES, configured_path, load_profile
from dotenv import dotenv_values
from rdflib import Graph, OWL, RDF, RDFS, SKOS, XSD

PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_MODEL = PROJECT_ROOT / "ontology" / "hds-provisional.ttl"
LOGGER = logging.getLogger(__name__)


# These are the entities and values written by the static CSV converter.
# A property links two entities or carries a literal value such as a date.
ENTITY_CLASSES = ('Incident', 'Location', 'Victim', 'Perpetrator', 'Publication')
LINK_PROPERTIES = {
    "hasLocation": ("Incident", "Location"),
    "hasVictim": ("Incident", "Victim"),
    "hasPerpetrator": ("Incident", "Perpetrator"),
    "hasSource": ("Incident", "Publication"),
}

VALUE_PROPERTIES = {
    "victimCount": ("Incident", XSD.integer),
    "organisationId": ("Incident", XSD.string),
    "inputBy": ("Incident", XSD.string),
    "dateReportReceived": ("Incident", XSD.date),
    "dateReportRecorded": ("Incident", XSD.date),
    "incidentDate": ("Incident", XSD.date),
    "violenceType": ("Incident", XSD.string),
    "temporal": ("Incident", XSD.string),
    "description": ("Incident", XSD.string),
    "country": ("Location", XSD.string),
    "state": ("Location", XSD.string),
    "town": ("Location", XSD.string),
    "village": ("Location", XSD.string),
    "camp": ("Location", XSD.string),
    "lat": ("Location", XSD.float),
    "long": ("Location", XSD.float),
    "age": ("Victim", XSD.integer),
    "gender": ("Victim", XSD.string),
    "numberOfPerpetrators": ("Perpetrator", XSD.integer),
    "affiliation": ("Perpetrator", XSD.string),
    "publicationType": ("Publication", XSD.string),
    "datePublished": ("Publication", XSD.date),
    "url": ("Publication", XSD.string),
}


def check_profile(graph, terms):
    """Check only the declarations required to publish the static CSV fields."""
    required = set(ENTITY_CLASSES) | set(LINK_PROPERTIES) | set(VALUE_PROPERTIES)
    required.update(["incidentDomain", "sexualViolence"])
    if set(terms) != required:
        missing = sorted(required - set(terms))
        unexpected = sorted(set(terms) - required)
        raise ValueError(f"Invalid profile roles. Missing: {missing}. Unexpected: {unexpected}.")

    # A domain describes the subject of a property. A range describes its value.
    for role, term in terms.items():
        for flag in graph.objects(term, OWL.deprecated):
            if flag.toPython() is True:
                raise ValueError(f"Deprecated HDS term for {role}: {term}")

        if role in ENTITY_CLASSES:
            expected_kind = OWL.Class
        elif role == "sexualViolence":
            expected_kind = SKOS.Concept
        elif role in VALUE_PROPERTIES:
            expected_kind = OWL.DatatypeProperty
        else:
            expected_kind = OWL.ObjectProperty

        declared_kinds = set(graph.objects(term, RDF.type))
        reused = REUSED_PROPERTIES.get(role) == term
        if reused:
            # The external vocabulary may declare a generic RDF property.
            if OWL.ObjectProperty in declared_kinds or OWL.Class in declared_kinds:
                raise ValueError(f"Incompatible direct HDS property for {role}")
            if RDF.Property in declared_kinds:
                expected_kind = RDF.Property
        if expected_kind not in declared_kinds:
            raise ValueError(f"HDS model lacks the required declaration for {role}: {term}")

        if role in ENTITY_CLASSES or role == "sexualViolence":
            continue
        if role == "incidentDomain":
            domain_role = "Incident"
            value_type = SKOS.Concept
        elif role in LINK_PROPERTIES:
            domain_role, range_role = LINK_PROPERTIES[role]
            value_type = terms[range_role]
        else:
            domain_role, value_type = VALUE_PROPERTIES[role]

        for predicate, expected in [(RDFS.domain, terms[domain_role]), (RDFS.range, value_type)]:
            declared = set(graph.objects(term, predicate))
            if reused and not declared:
                continue
            if declared != {expected}:
                raise ValueError(f"Incompatible direct HDS {predicate} for {role}")
    return graph


def model_setting(name):
    value = os.getenv(name)
    if value is None:
        value = dotenv_values(PROJECT_ROOT / ".env").get(name)
    return value or str(DEFAULT_MODEL)


def local_model(path, terms):
    graph = Graph().parse(Path(path).resolve().as_uri(), format="turtle")
    return check_profile(graph, terms)


def load_hds_model(source=None, *, terms=None):
    """Prefer the configured source, then its cache; allow an offline cold start."""
    if terms is None:
        terms = load_profile().terms
    if source is None:
        configured = model_setting("HDS_MODEL_SOURCE")
        source = configured if "://" in configured else PROJECT_ROOT / configured
    location = str(source)
    if not location.lower().startswith("https://"):
        if "://" in location:
            raise ValueError(f"Unsupported model URL scheme: {urlsplit(location).scheme}")
        return local_model(source, terms)

    directory = configured_path("HDS_MODEL_CACHE_DIR", "instance/hds-models")
    cache = directory / (hashlib.sha256(location.encode()).hexdigest() + ".nt")
    try:
        with urlopen(location, timeout=10) as response:
            payload = response.read()
            try:
                graph = Graph().parse(data=payload, publicID=response.geturl(), format="turtle")
            except Exception as exc:
                # RDFLib can raise different parser exceptions for malformed Turtle.
                raise ValueError("Invalid HDS Turtle document") from exc
        check_profile(graph, terms)
    except (OSError, HTTPException, ValueError) as exc:
        if cache.is_file():
            LOGGER.warning("HDS update rejected (%s); using the last compatible model.", type(exc).__name__)
            return check_profile(Graph().parse(cache, format="nt"), terms)
        if isinstance(exc, ValueError):
            raise
        fallback = model_setting("HDS_MODEL_FALLBACK")
        if "://" in fallback:
            raise ValueError("HDS_MODEL_FALLBACK must be a local Turtle file") from exc
        LOGGER.warning("HDS source unavailable and cache empty; checking the local fallback.")
        return local_model(PROJECT_ROOT / fallback, terms)

    # N-Triples preserves resolved IRIs when the remote document uses relative terms.
    directory.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=directory, delete=False) as handle:
        temporary = Path(handle.name)
    try:
        graph.serialize(destination=temporary, format="nt")
        os.replace(temporary, cache)
    finally:
        temporary.unlink(missing_ok=True)
    return graph
