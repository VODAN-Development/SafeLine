"""Load the SafeLine release profile and use its RDF terms for validation and reporting."""
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re

from schema import SCHEMA as FORM_FIELDS
from dotenv import dotenv_values
from rdflib import Graph, Namespace, URIRef

ROOT = Path(__file__).resolve().parent
HDS = Namespace("urn:safeline:provisional:hds:")
SCHEMA = Namespace("http://schema.org/")
GEO = Namespace("http://www.w3.org/2003/01/geo/wgs84_pos#")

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


@dataclass
class ReleaseProfile:
    terms: dict[str, URIRef]
    sexual_violence_categories: list[str]


def load_profile():
    path = configured_path("SAFELINE_DIRECT_MAPPING", "config/direct-hds.json")
    with path.open(encoding="utf-8") as source:
        settings = json.load(source)

    if not isinstance(settings, dict) or not isinstance(settings.get("fieldTerms"), dict):
        raise ValueError("Expected fieldTerms in the release profile")
    terms = {}
    for role, value in settings["fieldTerms"].items():
        terms[role] = absolute_iri(value, role)
    if len(set(terms.values())) != len(terms):
        raise ValueError("Each field role must have a distinct IRI")

    categories = settings.get("sexualViolenceCategories")
    if not isinstance(categories, list):
        raise ValueError("Expected a list of sexual violence categories")
    for category in categories:
        if category not in FORM_FIELDS["violence_type"]["choices"]:
            raise ValueError(f"Unknown violence category: {category}")
    return ReleaseProfile(terms, categories)


def load_local_shapes(terms):
    """Translate the objects of local shape statements to the selected field terms."""
    path = ROOT / "ontology/safeline-shapes-v1.ttl"
    template = Graph().parse(path, format="turtle")
    replacements = {}
    for role, target in terms.items():
        default_term = REUSED_PROPERTIES.get(role, HDS[role])
        replacements[default_term] = target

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
