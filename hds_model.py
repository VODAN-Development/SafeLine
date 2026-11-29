"""Load an HDS vocabulary and retain the last compatible Git version."""

import hashlib
from http.client import HTTPException
import logging
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit
from urllib.request import urlopen

#OWL: Web Ontology Language. Used to define and instantiate Web ontologies. It provides a rich set of constructs for describing classes, properties, and relationships between entities in a knowledge domain.
#RDF: Resource Description Framework. A standard model for data interchange on the web. It represents information as triples (subject, predicate, object) and is used to describe relationships between resources.
#RDFS: RDF Schema. A semantic extension of RDF that provides mechanisms for describing groups of related resources and the relationships between them. It allows for the definition of classes, properties, and hierarchies.
#SKOS: Simple Knowledge Organization System. A W3C standard for representing knowledge organization systems such as thesauri, classification schemes, and taxonomies. It provides a way to represent concepts, labels, and relationships between concepts in a structured manner.
#XSD: XML Schema Definition. A language used to define the structure and data types of XML documents. It provides a way to specify the expected format and constraints for XML elements and attributes. 
from rdflib import Graph, Namespace, OWL, RDF, RDFS, SKOS, XSD

DEFAULT_MODEL = Path(__file__).resolve().parent / "ontology" / "hds-provisional.ttl"
HDS = Namespace("urn:safeline:provisional:hds:")
LOGGER = logging.getLogger(__name__)


def check_profile(graph):
    """Check the vocabulary declarations used by the converter and local shapes."""
    for term, kind in ((HDS.Incident, OWL.Class), (HDS.sexualViolence, SKOS.Concept),
                       (HDS.incidentDomain, OWL.ObjectProperty), (HDS.victimCount, OWL.DatatypeProperty)):
        if (term, RDF.type, kind) not in graph:
            raise ValueError(f"HDS model lacks the required declaration for {term}")
        if any(value.toPython() is True for value in graph.objects(term, OWL.deprecated)):
            raise ValueError(f"HDS term is deprecated: {term}")
    for term, expected_range in ((HDS.incidentDomain, SKOS.Concept), (HDS.victimCount, XSD.integer)):
        for predicate, expected in ((RDFS.domain, HDS.Incident), (RDFS.range, expected_range)):
            if set(graph.objects(term, predicate)) != {expected}:
                raise ValueError(f"Incompatible {predicate} for {term}")
    return graph


def load_hds_model(source=DEFAULT_MODEL):
    """Check a local file or try the remote revision before using its cached model."""
    location = str(source)
    if not location.lower().startswith("https://"):
        if "://" in location:
            raise ValueError(f"Unsupported model URL scheme: {urlsplit(location).scheme}")
        return check_profile(Graph().parse(location=Path(source).resolve().as_uri(), format="turtle"))

    directory = Path(os.getenv("HDS_MODEL_CACHE_DIR") or DEFAULT_MODEL.parents[1] / "instance" / "hds-models")
    cache = directory / (hashlib.sha256(location.encode()).hexdigest() + ".nt")
    try:
        with urlopen(location, timeout=10) as response:
            payload = response.read()
            try:
                graph = Graph().parse(data=payload, publicID=response.geturl(), format="turtle")
            except Exception as exc:
                # RDFLib can raise different parser exceptions for malformed Turtle.
                raise ValueError("Invalid HDS Turtle document") from exc
        check_profile(graph)
    except (OSError, HTTPException, ValueError) as exc:
        if not cache.is_file():
            raise
        LOGGER.warning("HDS update rejected (%s); using the last compatible model.", type(exc).__name__)
        return check_profile(Graph().parse(cache, format="nt"))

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
