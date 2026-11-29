"""Load an HDS vocabulary and retain the last compatible Git version."""

import hashlib
from http.client import HTTPException
import logging
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit
from urllib.request import urlopen

from hds_mapping import HDS, REUSED_PROPERTIES, configured_path, load_terms
from dotenv import dotenv_values
#OWL: Web Ontology Language. Used to define and instantiate Web ontologies. It provides a rich set of constructs for describing classes, properties, and relationships between entities in a knowledge domain.
#RDF: Resource Description Framework. A standard model for data interchange on the web. It represents information as triples (subject, predicate, object) and is used to describe relationships between resources.
#RDFS: RDF Schema. A semantic extension of RDF that provides mechanisms for describing groups of related resources and the relationships between them. It allows for the definition of classes, properties, and hierarchies.
#SKOS: Simple Knowledge Organization System. A W3C standard for representing knowledge organization systems such as thesauri, classification schemes, and taxonomies. It provides a way to represent concepts, labels, and relationships between concepts in a structured manner.
#XSD: XML Schema Definition. A language used to define the structure and data types of XML documents. It provides a way to specify the expected format and constraints for XML elements and attributes. 
from rdflib import Graph, URIRef, OWL, RDF, RDFS, SKOS, XSD

PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_MODEL = PROJECT_ROOT / "ontology" / "hds-provisional.ttl"
LOGGER = logging.getLogger(__name__)


def check_direct_profile(graph, bindings):
    """Check every configured target against the bundled prototype's field contract."""
    expected_model = Graph().parse(DEFAULT_MODEL, format="turtle")
    targets = {HDS[role]: target for role, target in bindings.items()}
    expected_terms = set()
    for kind in (OWL.Class, OWL.DatatypeProperty, OWL.ObjectProperty):
        expected_terms.update(expected_model.subjects(RDF.type, kind))
    expected_terms.discard(HDS.incidentDomain)
    if set(targets) != expected_terms or len(targets) != len(bindings):
        raise ValueError("Direct HDS mapping must cover the complete static release profile")
    for role, target in bindings.items():
        prototype = HDS[role]
        if any(flag.toPython() is True for flag in graph.objects(target, OWL.deprecated)):
            raise ValueError(f"Deprecated direct HDS term: {target}")
        reused = REUSED_PROPERTIES.get(role) == target
        kinds = set(graph.objects(target, RDF.type))
        if reused:
            valid_kind = bool(kinds & {RDF.Property, OWL.DatatypeProperty})
            valid_kind &= kinds.isdisjoint({OWL.ObjectProperty, OWL.Class})
        else:
            valid_kind = set(expected_model.objects(prototype, RDF.type)) <= kinds
        if not valid_kind:
            raise ValueError(f"Incompatible direct HDS declaration for {target}")
        for predicate in (RDFS.domain, RDFS.range):
            actual = set(graph.objects(target, predicate))
            if reused and not actual:
                continue
            expected = {targets.get(obj, obj) for obj in expected_model.objects(prototype, predicate)}
            if expected != actual:
                raise ValueError(f"Incompatible direct HDS declaration for {target}")


def check_profile(graph, terms=None, direct=None):
    """Check the vocabulary declarations used by the converter and local shapes."""
    if terms is None:
        terms = load_terms()
    for term, kind in ((terms["Incident"], OWL.Class), (terms["sexualViolence"], SKOS.Concept),
                       (terms["incidentDomain"], OWL.ObjectProperty), (terms["victimCount"], OWL.DatatypeProperty)):
        if (term, RDF.type, kind) not in graph:
            raise ValueError(f"HDS model lacks the required declaration for {term}")
        if any(value.toPython() is True for value in graph.objects(term, OWL.deprecated)):
            raise ValueError(f"HDS term is deprecated: {term}")
    for term, expected_range in ((terms["incidentDomain"], SKOS.Concept), (terms["victimCount"], XSD.integer)):
        for predicate, expected in ((RDFS.domain, terms["Incident"]), (RDFS.range, expected_range)):
            if set(graph.objects(term, predicate)) != {expected}:
                raise ValueError(f"Incompatible {predicate} for {term}")
    if direct is not None:
        check_direct_profile(graph, direct)
    return graph


def model_setting(name):
    value = os.getenv(name)
    if value is None:
        value = dotenv_values(PROJECT_ROOT / ".env").get(name)
    return value or str(DEFAULT_MODEL)


def local_model(path, terms, direct=None):
    return check_profile(Graph().parse(location=Path(path).resolve().as_uri(), format="turtle"), terms, direct)


def load_hds_model(source=None, *, terms=None, direct=None):
    """Prefer the configured source, then its cache; allow an offline cold start."""
    if terms is None:
        terms = load_terms()
    if source is None:
        configured = model_setting("HDS_MODEL_SOURCE")
        source = configured if "://" in configured else PROJECT_ROOT / configured
    location = str(source)
    if not location.lower().startswith("https://"):
        if "://" in location:
            raise ValueError(f"Unsupported model URL scheme: {urlsplit(location).scheme}")
        return local_model(source, terms, direct)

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
        check_profile(graph, terms, direct)
    except (OSError, HTTPException, ValueError) as exc:
        if cache.is_file():
            LOGGER.warning("HDS update rejected (%s); using the last compatible model.", type(exc).__name__)
            return check_profile(Graph().parse(cache, format="nt"), terms, direct)
        if isinstance(exc, ValueError):
            raise
        fallback = model_setting("HDS_MODEL_FALLBACK")
        if "://" in fallback:
            raise ValueError("HDS_MODEL_FALLBACK must be a local Turtle file") from exc
        LOGGER.warning("HDS source unavailable and cache empty; checking the local fallback.")
        return local_model(PROJECT_ROOT / fallback, terms, direct)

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
