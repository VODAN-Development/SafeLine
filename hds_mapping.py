"""Load the SafeLine release profile and use its RDF terms for validation and reporting."""
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re

from dotenv import dotenv_values
from rdflib import DCTERMS, Graph, Namespace, URIRef

ROOT = Path(__file__).resolve().parent
HDS = Namespace("urn:safeline:provisional:hds:")
SAFELINE = Namespace("urn:safeline:extension:")
SCHEMA = Namespace("http://schema.org/")
GEO = Namespace("http://www.w3.org/2003/01/geo/wgs84_pos#")

REUSED_PROPERTIES = {"description": DCTERMS.description, "lat": GEO.lat, "long": GEO.long,
                     "datePublished": SCHEMA.datePublished}


def default_term(role, hds_namespace):
    """Resolve the vocabulary owner before applying any explicit profile override."""
    if role in ("Incident", "incidentDomain", "sexualViolence", "victimCount"):
        return URIRef(str(hds_namespace) + role)
    if role == "Location":
        return DCTERMS.Location
    if role == "hasLocation":
        return SCHEMA.location
    if role in REUSED_PROPERTIES:
        return REUSED_PROPERTIES[role]
    return SAFELINE[role]


# SafeLine owns the flat CSV column names and the entities that receive their values.
CSV_FIELDS = {
    "org_id": ("Incident", "organisationId"),
    "input_by": ("Incident", "inputBy"),
    "date_received": ("Incident", "dateReportReceived"),
    "date_recorded": ("Incident", "dateReportRecorded"),
    "country": ("Location", "country"),
    "state": ("Location", "state"),
    "town": ("Location", "town"),
    "village": ("Location", "village"),
    "camp": ("Location", "camp"),
    "latitude": ("Location", "lat"),
    "longitude": ("Location", "long"),
    "incident_date": ("Incident", "incidentDate"),
    "incident_time_range": ("Incident", "temporal"),
    "violence_type": ("Incident", "violenceType"),
    "short_desc": ("Incident", "description"),
    "num_victims": ("Incident", "victimCount"),
    "victim_age": ("Victim", "age"),
    "victim_gender": ("Victim", "gender"),
    "num_perpetrators": ("Perpetrator", "numberOfPerpetrators"),
    "perp_affiliation": ("Perpetrator", "affiliation"),
    "pub_type": ("Publication", "publicationType"),
    "pub_date": ("Publication", "datePublished"),
    "pub_link": ("Publication", "url"),
}

ENTITY_LINKS = {
    "Location": "hasLocation",
    "Victim": "hasVictim",
    "Perpetrator": "hasPerpetrator",
    "Publication": "hasSource",
}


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


@dataclass
class ReleaseProfile:
    terms: dict[str, URIRef]
    sexual_violence_categories: list[str]
    additional_properties: dict[URIRef, str]


def load_profile():
    path = configured_path("SAFELINE_DIRECT_MAPPING", "config/direct-hds.json")
    with path.open(encoding="utf-8") as source:
        settings = json.load(source)

    if not isinstance(settings, dict):
        raise ValueError("Expected a release profile object")
    namespace = absolute_iri(settings.get("namespace"), "namespace")
    roles = {"Incident", "incidentDomain", "sexualViolence"}
    roles.update(ENTITY_LINKS)
    roles.update(ENTITY_LINKS.values())
    for owner, role in CSV_FIELDS.values():
        roles.add(role)
    overrides = settings.get("termOverrides", {})
    if not isinstance(overrides, dict) or set(overrides) - roles:
        raise ValueError("Unknown or invalid term override")
    terms = {}
    for role in sorted(roles):
        iri = default_term(role, namespace)
        if role in overrides:
            iri = overrides[role]
        terms[role] = absolute_iri(iri, role)
    if len(set(terms.values())) != len(terms):
        raise ValueError("Each field role must have a distinct IRI")

    categories = settings.get("sexualViolenceCategories")
    if not isinstance(categories, list):
        raise ValueError("Expected a list of sexual violence categories")
    # Approval names both the exact property and the entity allowed to publish it.
    additional = settings.get("additionalProperties", {})
    if not isinstance(additional, dict):
        raise ValueError("additionalProperties must map property IRIs to entity roles")
    approved = {}
    for name, owner in additional.items():
        predicate = absolute_iri(name, "additional property")
        if owner not in ["Incident", *ENTITY_LINKS]:
            raise ValueError(f"Unknown entity role for {name}")
        if predicate in terms.values():
            raise ValueError(f"Property already has a SafeLine binding: {name}")
        approved[predicate] = owner
    return ReleaseProfile(terms, categories, approved)


def load_local_shapes(terms):
    """Translate the objects of local shape statements to the selected field terms."""
    path = Path(__file__).with_name("ontology") / "safeline-shapes.ttl"
    template = Graph().parse(path, format="turtle")
    replacements = {}
    for role, target in terms.items():
        replacements[default_term(role, HDS)] = target

    shapes = Graph()
    for subject, predicate, value in template:
        shapes.add((subject, predicate, replacements.get(value, value)))
    return shapes


def incident_counts_query(terms=None):
    """Render the shipped aggregate with the active role bindings."""
    if terms is None:
        terms = load_profile().terms
    query = (ROOT / "queries/hds-incident-counts.rq").read_text(encoding="utf-8")
    # The shipped PREFIX lines also make the default query usable in a SPARQL console.
    lines = []
    for line in query.splitlines():
        if line.startswith("PREFIX "):
            _, prefix, _ = line.split()
            role = prefix.removesuffix(":")
            if role not in terms:
                raise ValueError(f"Missing release profile term for query: {role}")
            term = terms[role]
            line = f"PREFIX {prefix} {term.n3()}"
        lines.append(line)
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    print(incident_counts_query(), end="")
