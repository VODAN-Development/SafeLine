import csv
import json
import math
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from urllib.parse import quote
from pathlib import Path

from pyshacl import validate
from schema import SCHEMA as FORM_FIELDS
from hds_mapping import GEO, SCHEMA, SORD_FIELDS, absolute_iri, configured_path, load_terms, mapped_graph
from hds_model import load_hds_model
from rdflib import Graph, Literal, RDF, XSD, URIRef

BASE = "http://fieldlab2.org/data/"


def optional_integer(value):
    if value in (None, "", "None"):
        return None
    try:
        number = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError("Invalid integer field") from exc
    if not number.is_finite() or number != number.to_integral_value() or number < 0:
        raise ValueError("Expected a nonnegative whole number")
    return Literal(int(number), datatype=XSD.integer)


def optional_choice(row, field):
    value = (row.get(field) or "").strip()
    if value and value not in FORM_FIELDS[field]["choices"]:
        raise ReleaseValidationError(f"{field} must be one of the configured SafeLine choices.")
    return value


def add_date(graph, subject, predicate, row, field):
    value = row.get(field)
    if not value:
        return
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        parsed = None
    if parsed is None or parsed.isoformat() != value:
        raise ReleaseValidationError(f"{field} must be a valid calendar date in YYYY-MM-DD format.")
    graph.add((subject, predicate, Literal(parsed)))


def csv_to_hds_graph(csv_file, profile, terms):
    """Write each CSV row as statements about its incident and related entities."""
    seen = set()
    graph = Graph()
    bindings = profile.bindings
    graph.bind("schema", SCHEMA)
    graph.bind("geo", GEO)

    with open(csv_file, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)

        if not reader.fieldnames or "incident_id" not in reader.fieldnames:
            raise ValueError("Missing incident_id column")
        for row in reader:
            incident_id = row.get("incident_id")
            if not incident_id or not incident_id.strip() or incident_id in seen:
                raise ValueError(f"Missing or duplicate incident ID on CSV line {reader.line_num}")
            seen.add(incident_id)
            incident_id = quote(incident_id, safe="")
            if incident_id.startswith(("location_", "victim_", "perp_", "publication_")):
                raise ValueError("Incident ID conflicts with the related entity namespace")

            # -------------------------
            # URIs for this incident
            # -------------------------
            incident_uri = URIRef(BASE + incident_id)
            location_uri = URIRef(BASE + "location_"   + incident_id)
            victim_uri = URIRef(BASE + "victim_"     + incident_id)
            perpetrator_uri = URIRef(BASE + "perp_"       + incident_id)
            publication_uri = URIRef(BASE + "publication_" + incident_id)

            # -------------------------
            # INCIDENT
            # -------------------------
            # RDF.type records what an entity is. Other properties link it to values or related entities.
            category = optional_choice(row, "violence_type")
            count = optional_integer(row.get("num_victims"))
            if count is not None:
                graph.add((incident_uri, bindings["victimCount"], count))
            graph.add((incident_uri, RDF.type, bindings["Incident"]))

            if row.get("org_id"):
                graph.add((incident_uri, bindings["organisationId"], Literal(row["org_id"])))
            if row.get("input_by"):
                graph.add((incident_uri, bindings["inputBy"], Literal(row["input_by"])))
            add_date(graph, incident_uri, bindings["dateReportReceived"], row, "date_received")
            add_date(graph, incident_uri, bindings["dateReportRecorded"], row, "date_recorded")
            
            add_date(graph, incident_uri, bindings["incidentDate"], row, "incident_date")
            
            # Map the configured time-of-day category
            time_range = optional_choice(row, "incident_time_range")
            if time_range and time_range != "Unknown":
                graph.add((incident_uri, bindings["temporal"], Literal(time_range)))
                
            if category in profile.sexual_violence_categories:
                graph.add((incident_uri, terms["incidentDomain"], terms["sexualViolence"]))
            if category:
                graph.add((incident_uri, bindings["violenceType"], Literal(category)))
            if row.get("short_desc"):
                graph.add((incident_uri, bindings["description"], Literal(row["short_desc"])))

            # -------------------------
            # LOCATION
            # -------------------------
            graph.add((incident_uri, bindings["hasLocation"], location_uri))
            graph.add((location_uri, RDF.type, bindings["Location"]))

            if row.get("country"):
                graph.add((location_uri, bindings["country"], Literal(row["country"])))
            if row.get("state"):
                graph.add((location_uri, bindings["state"], Literal(row["state"])))
            if row.get("town"):
                graph.add((location_uri, bindings["town"], Literal(row["town"])))
            if row.get("village"):
                graph.add((location_uri, bindings["village"], Literal(row["village"])))
            if row.get("camp"):
                graph.add((location_uri, bindings["camp"], Literal(row["camp"])))
                
            # Standards-Aligned GEO Mapping
            for field, predicate in (("latitude", bindings["lat"]), ("longitude", bindings["long"])):
                value = row.get(field)
                if value in (None, "", "None"):
                    continue
                try:
                    number = float(value)
                    if not math.isfinite(number):
                        raise ValueError
                except ValueError:
                    raise ReleaseValidationError(f"{field.capitalize()} must be a finite number.") from None
                graph.add((location_uri, predicate, Literal(value, datatype=XSD.float)))

            # -------------------------
            # VICTIM
            # -------------------------
            graph.add((incident_uri, bindings["hasVictim"], victim_uri))
            graph.add((victim_uri, RDF.type, bindings["Victim"]))

            if row.get("victim_age") and row["victim_age"] != "None":
                graph.add((victim_uri, bindings["age"], optional_integer(row["victim_age"])))
            gender = optional_choice(row, "victim_gender")
            if gender:
                graph.add((victim_uri, bindings["gender"], Literal(gender)))

            # -------------------------
            # PERPETRATOR
            # -------------------------
            graph.add((incident_uri, bindings["hasPerpetrator"], perpetrator_uri))
            graph.add((perpetrator_uri, RDF.type, bindings["Perpetrator"]))

            if row.get("num_perpetrators") and row["num_perpetrators"] != "None":
                graph.add((perpetrator_uri, bindings["numberOfPerpetrators"], optional_integer(row["num_perpetrators"])))
            if row.get("perp_affiliation"):
                graph.add((perpetrator_uri, bindings["affiliation"], Literal(row["perp_affiliation"])))

            # -------------------------
            # PUBLICATION
            # -------------------------
            graph.add((incident_uri, bindings["hasSource"], publication_uri))
            graph.add((publication_uri, RDF.type, bindings["Publication"]))

            if row.get("pub_type"):
                graph.add((publication_uri, bindings["publicationType"], Literal(row["pub_type"])))
            add_date(graph, publication_uri, bindings["datePublished"], row, "pub_date")
            if row.get("pub_link"):
                graph.add((publication_uri, bindings["url"], Literal(row["pub_link"])))

    return graph


@dataclass(frozen=True)
class DirectProfile:
    bindings: dict
    sexual_violence_categories: frozenset


def load_direct_profile(terms):
    path = configured_path("SAFELINE_DIRECT_MAPPING", "config/direct-hds.json")
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not isinstance(raw.get("fieldTerms"), dict):
        raise ValueError("Expected a direct HDS fieldTerms mapping")
    categories = raw.get("sexualViolenceCategories")
    if not isinstance(categories, list) or any(value not in FORM_FIELDS["violence_type"]["choices"] for value in categories):
        raise ValueError("Unknown violence category in the direct HDS profile")
    bindings = {}
    for role, iri in raw["fieldTerms"].items():
        bindings[role] = absolute_iri(iri, role)
    if bindings.keys() != SORD_FIELDS.keys() - {"Incident", "victimCount"}:
        raise ValueError("Direct mapping must cover the static field roles exactly")
    bindings.update(Incident=terms["Incident"], victimCount=terms["victimCount"])
    if len(set(bindings.values()) | {terms["incidentDomain"], terms["sexualViolence"]}) != len(bindings) + 2:
        raise ValueError("Direct HDS terms must be distinct")
    return DirectProfile(bindings, frozenset(categories))


# Maximum xsd:integer reported by the deployment's AllegroGraph 9.0.3 parser.
ALLEGROGRAPH_INTEGER_MAX = 154742504910672534362390527


class ReleaseValidationError(ValueError):
    """A release rejection with a message safe to return to the reviewer."""


def validated_graph(csv_file, model_source=None, *, for_allegrograph=False):
    """Check the vocabulary, convert the CSV, then validate before any caller writes."""
    terms = load_terms()
    profile = load_direct_profile(terms)
    model = load_hds_model(model_source, terms=terms, direct=profile.bindings)
    graph = csv_to_hds_graph(csv_file, profile, terms)
    # Prefixes make exported Turtle readable without copying the ontology into the release.
    for prefix, namespace in model.namespaces():
        graph.bind(prefix, namespace)
    if not graph:
        raise ValueError("Empty release")
    directory = Path(__file__).with_name("ontology")
    # Resolve the existing local shape paths to the properties emitted above.
    shape_terms = {iri: profile.bindings[role] for role, iri in SORD_FIELDS.items()}
    shapes = mapped_graph(directory / "safeline-shapes-v1.ttl", terms, shape_terms)
    shared_path = configured_path("HDS_SHARED_SHAPES")
    if shared_path:
        shared_shapes = Graph().parse(shared_path, format="turtle")
        conforms, _, _ = validate(graph, shacl_graph=shared_shapes, inference="none")
        if not conforms:
            raise ReleaseValidationError("Release failed shared HDS SHACL validation.")
    conforms, report, _ = validate(graph, shacl_graph=shapes, inference="none")
    if not conforms:
        from rdflib.namespace import SH

        for shape in report.objects(None, SH.sourceShape):
            message = shapes.value(shape, SH.message)
            if message is not None:
                raise ReleaseValidationError(str(message))
        raise ReleaseValidationError("Release failed SafeLine SHACL validation.")
    if for_allegrograph:
        for value in graph.objects():
            if isinstance(value, Literal) and value.datatype == XSD.integer and int(value) > ALLEGROGRAPH_INTEGER_MAX:
                raise ReleaseValidationError("An integer exceeds the AllegroGraph storage limit.")
    return graph


def convert(csv_file, output_file, model_source=None):
    validated_graph(csv_file, model_source).serialize(destination=output_file, format="turtle")
