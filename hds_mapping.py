"""Resolve SafeLine's four HDS roles to IRIs in the selected vocabulary."""
import json
import os
from pathlib import Path
import re

from dotenv import dotenv_values
from rdflib import Graph, Namespace, URIRef

ROOT = Path(__file__).resolve().parent
HDS = Namespace("urn:safeline:provisional:hds:")
ROLES = ("Incident", "victimCount", "incidentDomain", "sexualViolence")


SORD = Namespace("http://fieldlab2.org/ontology/sord#")
SCHEMA = Namespace("http://schema.org/")
GEO = Namespace("http://www.w3.org/2003/01/geo/wgs84_pos#")

# The SORD route and legacy direct mapping files use these source vocabulary terms.
SORD_FIELDS = {
    role: SORD[role] for role in (
        "Location", "Victim", "Perpetrator", "Publication",
        "hasLocation", "hasVictim", "hasPerpetrator", "hasSource",
        "organisationId", "inputBy", "dateReportReceived", "dateReportRecorded",
        "incidentDate", "violenceType", "country", "state", "town", "village",
        "camp", "age", "gender", "numberOfPerpetrators", "affiliation", "publicationType",
    )
}
SORD_FIELDS.update({
    "Incident": SORD.SexualViolenceIncident, "victimCount": SORD.numberOfVictims,
    "temporal": SCHEMA.temporal, "description": SCHEMA.description,
    "url": SCHEMA.url, "datePublished": SCHEMA.datePublished,
    "lat": GEO.lat, "long": GEO.long,
})
REUSED_PROPERTIES = {"description": SCHEMA.description, "lat": GEO.lat, "long": GEO.long}


def configured_value(name, default=None):
    value = os.getenv(name)
    if value is None:
        value = dotenv_values(ROOT / ".env").get(name)
    return value or default


def configured_path(name, default=None):
    path = configured_value(name, default)
    return ROOT / path if path else None


def absolute_iri(iri, role):
    if not isinstance(iri, str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9+.-]*:[^\s<>"{}|^\x60\\\x00-\x1f]+', iri):
        raise ValueError(f"Expected an absolute RDF IRI for {role}")
    return URIRef(iri)


def load_terms():
    path = configured_path("HDS_TERM_MAPPING", "config/hds-terms.json")
    with path.open(encoding="utf-8") as source:
        values = json.load(source)
    if not isinstance(values, dict) or set(values) != set(ROLES):
        raise ValueError("HDS mapping must define exactly: " + ", ".join(ROLES))
    terms = {}
    for role, iri in values.items():
        terms[role] = absolute_iri(iri, role)
    if len(set(terms.values())) != len(terms):
        raise ValueError("HDS roles must have distinct IRIs")
    return terms


def mapped_graph(path, terms, extra=None):
    """Resolve role IRIs in an application-owned RDF profile or alignment."""
    graph = Graph().parse(path, format="turtle")
    substitutions = {HDS[role]: target for role, target in terms.items() if HDS[role] != target}
    if extra:
        substitutions.update(extra)
    if not substitutions:
        return graph
    result = Graph()
    for triple in graph:
        result.add(tuple(substitutions.get(term, term) for term in triple))
    return result


def incident_counts_query(terms=None):
    """Render the shipped aggregate with the active role bindings."""
    if terms is None:
        terms = load_terms()
    query = (ROOT / "queries/hds-incident-counts.rq").read_text(encoding="utf-8")
    # The shipped PREFIX lines also make the default query usable in a SPARQL console.
    lines = []
    for line in query.splitlines():
        if line.startswith("PREFIX "):
            _, prefix, _ = line.split()
            if prefix[:-1] in terms:
                line = f"PREFIX {prefix} {terms[prefix[:-1]].n3()}"
        lines.append(line)
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    print(incident_counts_query(), end="")
