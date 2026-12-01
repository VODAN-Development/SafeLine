import csv
import math
from datetime import date
from decimal import Decimal, InvalidOperation
from urllib.parse import quote

from rfc3339_validator import validate_rfc3339
from pyshacl import validate
from input_schema import generate_schema, load_shapes
from hds_mapping import ENTITY_LINKS, GEO, SCHEMA, load_profile
from hds_model import load_hds_model
from rdflib import Graph, Literal, RDF, XSD, URIRef

BASE = "http://fieldlab2.org/data/"


def field_literal(column, value, definition):
    """Convert a CSV cell to the datatype selected by the model."""
    if definition.get("enum") is not None:
        if definition["type"] == "string":
            value = value.strip()
            if not value:
                return None
            if value not in definition["enum"]:
                raise ReleaseValidationError(f"{column} must be one of the configured choices.")
    if column == "incident_time_range" and value == "Unknown":
        return None
    if definition["type"] == "boolean":
        if value.lower() in ("true", "1"):
            return Literal(True)
        if value.lower() in ("false", "0"):
            return Literal(False)
        raise ReleaseValidationError(f"{column} must be a boolean.")
    if definition.get("format") == "date-time":
        # Match JSON Schema's date-time check and keep the source's fractional seconds.
        timestamp = value.upper()
        if not validate_rfc3339(timestamp):
            raise ReleaseValidationError(f"{column} must be an RFC 3339 timestamp with a timezone.")
        return Literal(timestamp, datatype=XSD.dateTime, normalize=False)
    if definition.get("format") == "date":
        try:
            day = date.fromisoformat(value)
            if day.isoformat() != value:
                raise ValueError
        except ValueError:
            raise ReleaseValidationError(f"{column} must be a valid calendar date in YYYY-MM-DD format.") from None
        return Literal(day)
    if definition["type"] == "integer":
        try:
            number = Decimal(value)
            if not number.is_finite() or number != number.to_integral_value():
                raise ValueError
        except (ValueError, InvalidOperation):
            raise ReleaseValidationError(f"{column} must be a whole number.") from None
        return Literal(int(number), datatype=XSD.integer)
    if definition["type"] == "number":
        try:
            if not math.isfinite(float(value)):
                raise ValueError
        except ValueError:
            raise ReleaseValidationError(f"{column.capitalize()} must be a finite number.") from None
        return Literal(value, datatype=XSD.float)
    return Literal(value)


def csv_to_hds_graph(csv_file, profile, schema):
    graph = Graph()
    seen = set()
    prefixes = {"Location": "location_", "Victim": "victim_", "Perpetrator": "perp_", "Publication": "publication_"}
    with open(csv_file, newline="", encoding="utf-8-sig") as source:
        reader = csv.reader(source, strict=True)
        headers = next(reader, [])
        if "incident_id" not in headers:
            raise ValueError("Missing incident_id column")
        seen_headers = set()
        for position, header in enumerate(headers, start=1):
            if header in seen_headers:
                raise ReleaseValidationError(f"Duplicate CSV column at position {position}.")
            if header not in schema["properties"]:
                raise ReleaseValidationError(f"Unrecognized or unapproved CSV column at position {position}.")
            seen_headers.add(header)

        for cells in reader:
            if not cells:
                continue
            if len(cells) != len(headers):
                raise ReleaseValidationError(
                    f"CSV line {reader.line_num} has {len(cells)} values for {len(headers)} columns."
                )
            row = dict(zip(headers, cells))
            identifier = row.get("incident_id")
            if not identifier or not identifier.strip() or identifier in seen:
                raise ValueError(f"Missing or duplicate incident ID on CSV line {reader.line_num}")
            seen.add(identifier)
            identifier = quote(identifier, safe="")
            if identifier.startswith(tuple(prefixes.values())):
                raise ValueError("Incident ID conflicts with the related entity namespace")
            incident = URIRef(BASE + identifier)
            subjects = {profile.terms["Incident"]: incident}
            graph.add((incident, RDF.type, profile.terms["Incident"]))
            for entity, link in ENTITY_LINKS.items():
                subject = URIRef(BASE + prefixes[entity] + identifier)
                subjects[profile.terms[entity]] = subject
                graph.add((incident, profile.terms[link], subject))
                graph.add((subject, RDF.type, profile.terms[entity]))

            for column, definition in schema["properties"].items():
                if column == "incident_id":
                    continue
                value = row.get(column)
                if value is None or value == "":
                    continue
                if value == "None" and definition["type"] in ("integer", "number"):
                    continue
                literal = field_literal(column, value, definition)
                if literal is None:
                    continue
                entity = URIRef(definition["x-rdf-class"])
                predicate = URIRef(definition["x-rdf-property"])
                graph.add((subjects[entity], predicate, literal))
                if column == "violence_type" and str(literal) in profile.sexual_violence_categories:
                    graph.add((incident, profile.terms["incidentDomain"], profile.terms["sexualViolence"]))
    return graph


# Maximum xsd:integer reported by the deployment's AllegroGraph 9.0.3 parser.
ALLEGROGRAPH_INTEGER_MAX = 154742504910672534362390527


class ReleaseValidationError(ValueError):
    """A release rejection with a message safe to return to the reviewer."""


def validated_graph(csv_file, model_source=None, *, for_allegrograph=False):
    """Check the vocabulary, convert the CSV, then validate before any caller writes."""
    profile = load_profile()
    shapes, shared_shapes = load_shapes(profile.terms)
    combined = shapes + shared_shapes
    model = load_hds_model(model_source, profile=profile, shapes=combined)
    schema = generate_schema(model, combined, profile)
    try:
        graph = csv_to_hds_graph(csv_file, profile, schema)
    except csv.Error as exc:
        raise ReleaseValidationError("Malformed CSV quoting or field size.") from exc
    # Prefixes make exported Turtle readable without copying the ontology into the release.
    for prefix, namespace in model.namespaces():
        graph.bind(prefix, namespace)
    graph.bind("data", BASE, replace=True)
    graph.bind("geo", GEO, replace=True)
    graph.bind("schema", SCHEMA, replace=True)
    if not graph:
        raise ValueError("Empty release")
    if shared_shapes:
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
