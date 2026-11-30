import csv
import math
from datetime import date
from decimal import Decimal, InvalidOperation
from urllib.parse import quote

from pyshacl import validate
from schema import SCHEMA as FORM_FIELDS
from hds_mapping import GEO, SCHEMA, configured_path, load_profile, load_local_shapes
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


def csv_to_hds_graph(csv_file, profile):
    """Write each CSV row as statements about its incident and related entities."""
    seen = set()
    graph = Graph()
    terms = profile.terms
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
                graph.add((incident_uri, terms["victimCount"], count))
            graph.add((incident_uri, RDF.type, terms["Incident"]))

            if row.get("org_id"):
                graph.add((incident_uri, terms["organisationId"], Literal(row["org_id"])))
            if row.get("input_by"):
                graph.add((incident_uri, terms["inputBy"], Literal(row["input_by"])))
            add_date(graph, incident_uri, terms["dateReportReceived"], row, "date_received")
            add_date(graph, incident_uri, terms["dateReportRecorded"], row, "date_recorded")
            
            add_date(graph, incident_uri, terms["incidentDate"], row, "incident_date")
            
            # Map the configured time-of-day category
            time_range = optional_choice(row, "incident_time_range")
            if time_range and time_range != "Unknown":
                graph.add((incident_uri, terms["temporal"], Literal(time_range)))
                
            if category in profile.sexual_violence_categories:
                graph.add((incident_uri, terms["incidentDomain"], terms["sexualViolence"]))
            if category:
                graph.add((incident_uri, terms["violenceType"], Literal(category)))
            if row.get("short_desc"):
                graph.add((incident_uri, terms["description"], Literal(row["short_desc"])))

            # -------------------------
            # LOCATION
            # -------------------------
            graph.add((incident_uri, terms["hasLocation"], location_uri))
            graph.add((location_uri, RDF.type, terms["Location"]))

            if row.get("country"):
                graph.add((location_uri, terms["country"], Literal(row["country"])))
            if row.get("state"):
                graph.add((location_uri, terms["state"], Literal(row["state"])))
            if row.get("town"):
                graph.add((location_uri, terms["town"], Literal(row["town"])))
            if row.get("village"):
                graph.add((location_uri, terms["village"], Literal(row["village"])))
            if row.get("camp"):
                graph.add((location_uri, terms["camp"], Literal(row["camp"])))
                
            # Standards-Aligned GEO Mapping
            for field, predicate in (("latitude", terms["lat"]), ("longitude", terms["long"])):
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
            graph.add((incident_uri, terms["hasVictim"], victim_uri))
            graph.add((victim_uri, RDF.type, terms["Victim"]))

            if row.get("victim_age") and row["victim_age"] != "None":
                graph.add((victim_uri, terms["age"], optional_integer(row["victim_age"])))
            gender = optional_choice(row, "victim_gender")
            if gender:
                graph.add((victim_uri, terms["gender"], Literal(gender)))

            # -------------------------
            # PERPETRATOR
            # -------------------------
            graph.add((incident_uri, terms["hasPerpetrator"], perpetrator_uri))
            graph.add((perpetrator_uri, RDF.type, terms["Perpetrator"]))

            if row.get("num_perpetrators") and row["num_perpetrators"] != "None":
                graph.add((perpetrator_uri, terms["numberOfPerpetrators"], optional_integer(row["num_perpetrators"])))
            if row.get("perp_affiliation"):
                graph.add((perpetrator_uri, terms["affiliation"], Literal(row["perp_affiliation"])))

            # -------------------------
            # PUBLICATION
            # -------------------------
            graph.add((incident_uri, terms["hasSource"], publication_uri))
            graph.add((publication_uri, RDF.type, terms["Publication"]))

            if row.get("pub_type"):
                graph.add((publication_uri, terms["publicationType"], Literal(row["pub_type"])))
            add_date(graph, publication_uri, terms["datePublished"], row, "pub_date")
            if row.get("pub_link"):
                graph.add((publication_uri, terms["url"], Literal(row["pub_link"])))

    return graph


# Maximum xsd:integer reported by the deployment's AllegroGraph 9.0.3 parser.
ALLEGROGRAPH_INTEGER_MAX = 154742504910672534362390527


class ReleaseValidationError(ValueError):
    """A release rejection with a message safe to return to the reviewer."""


def validated_graph(csv_file, model_source=None, *, for_allegrograph=False):
    """Check the vocabulary, convert the CSV, then validate before any caller writes."""
    profile = load_profile()
    model = load_hds_model(model_source, terms=profile.terms)
    graph = csv_to_hds_graph(csv_file, profile)
    # Prefixes make exported Turtle readable without copying the ontology into the release.
    for prefix, namespace in model.namespaces():
        graph.bind(prefix, namespace)
    if not graph:
        raise ValueError("Empty release")
    shapes = load_local_shapes(profile.terms)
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
