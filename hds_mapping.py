"""Identifiers for the report structure and the prefixes used in the field profile."""
import json
import os
from pathlib import Path

from dotenv import dotenv_values
from rdflib import DCTERMS, Namespace, URIRef

# Anchor project-relative paths to this file so commands also work from another working directory.
ROOT = Path(__file__).resolve().parent
# A Namespace builds identifiers: HDS.Incident is the namespace URL followed by Incident.
HDS = Namespace("https://vodan-development.github.io/HDS-Centralized-Common-Data-Model/hds-cdm.ttl#")
SAFELINE = Namespace("urn:safeline:extension:")
SCHEMA = Namespace("http://schema.org/")
GEO = Namespace("http://www.w3.org/2003/01/geo/wgs84_pos#")

# Prefixes abbreviate long RDF identifiers in the JSON file, just as in Turtle.
PREFIXES = {"hds": HDS, "safeline": SAFELINE, "schema": SCHEMA, "geo": GEO, "dcterms": DCTERMS}

def project_settings():
    """Read the project .env file, then apply process environment values. Return the resulting settings."""
    # dotenv_values reads key/value pairs without putting secrets into the process environment.
    settings = dotenv_values(ROOT / ".env")
    settings.update(os.environ)
    return settings


def property_iri(name):
    """Resolve a profile term such as hds:victimCount to the identifier RDFLib uses."""
    prefix, _, local = name.partition(":")
    if prefix in PREFIXES and local:
        # RDFLib joins the namespace and local name, returning the same URIRef as parsing that Turtle term.
        return PREFIXES[prefix][local]
    # A maintainer can also paste a full identifier. RDFLib stores these as URIRef objects.
    if not name.startswith(("https://", "http://", "urn:")):
        raise ValueError(f"Unknown property identifier: {name}")
    return URIRef(name)


def load_profile():
    """Read the field configuration. JSON field order is also the CSV column order."""
    path = project_settings().get("SAFELINE_DIRECT_MAPPING") or "config/direct-hds.json"
    # Resolve relative paths from the project directory, even when Flask starts elsewhere.
    profile = json.loads((ROOT / path).read_text(encoding="utf-8"))
    bindings = set()
    for name, field in profile["fields"].items():
        if name == "incident_id":
            continue  # This column forms the identifier of the incident itself.
        entity = field["entity"]
        if entity not in profile["entities"]:
            raise ValueError(f"Unknown entity for {name}: {entity}")
        binding = (entity, property_iri(field["term"]))
        # Two columns writing the same property on one subject would lose their separate meaning in RDF.
        if binding in bindings:
            raise ValueError(f"Duplicate RDF binding for {name}")
        bindings.add(binding)
    return profile
