"""Identifiers for the report structure and the prefixes used in the field profile."""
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

# One report has one incident and four linked resources. The names on the left
# are form groups; the values on the right are the actual classes and predicates.
REPORT_CLASSES = {"Incident": HDS.Incident, "Location": DCTERMS.Location,
                  "Victim": SAFELINE.Victim, "Perpetrator": SAFELINE.Perpetrator,
                  "Publication": SAFELINE.Publication}
ENTITY_LINKS = {"Location": SCHEMA.location, "Victim": SAFELINE.hasVictim,
                "Perpetrator": SAFELINE.hasPerpetrator, "Publication": SAFELINE.hasSource}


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
    # Browser suggestions use full identifiers. RDFLib stores these as URIRef objects.
    if not name.startswith(("https://", "http://", "urn:")):
        raise ValueError(f"Unknown property identifier: {name}")
    return URIRef(name)
