"""Translate one approved CSV release directly to the shared and SafeLine RDF vocabulary."""
import csv
from urllib.parse import quote

from pyshacl import validate
from schema import parse_value
from report_csv import ReportCsvError, read_header, read_records
from hds_mapping import ENTITY_LINKS, REPORT_CLASSES, HDS, SAFELINE, GEO, SCHEMA
from hds_model import load_active_model
from rdflib import Graph, Literal, RDF, SH, XSD, URIRef

BASE = "http://fieldlab2.org/data/"


def csv_to_hds_graph(csv_file, profile, schema):
    """Return an RDF graph for csv_file using schema bindings. The profile supplies the incident classification categories."""
    graph = Graph()
    seen = set()
    # Related resource identifiers must stay stable across releases, including historical perpetrator IDs.
    prefixes = {"Location": "location_", "Victim": "victim_", "Perpetrator": "perp_", "Publication": "publication_"}
    with open(csv_file, newline="", encoding="utf-8-sig") as source:
        reader = csv.reader(source, strict=True)
        # Stop on an unapproved or duplicate CSV key before it can silently drop or publish a value.
        headers = read_header(reader, schema["properties"])
        for row in read_records(reader, headers):
            identifier = row.get("incident_id")
            if not identifier or not identifier.strip() or identifier in seen:
                raise ValueError(f"Missing or duplicate incident ID on CSV line {reader.line_num}")
            seen.add(identifier)
            # Encode spaces, slashes and other special characters as part of one identifier.
            identifier = quote(identifier, safe="")
            if identifier.startswith(tuple(prefixes.values())):
                raise ValueError("Incident ID conflicts with the related entity namespace")
            incident = URIRef(BASE + identifier)
            subjects = {HDS.Incident: incident}
            # rdf:type names the class of a resource. Each related node gets its own
            # identifier and is linked to the incident so fields have an unambiguous owner.
            graph.add((incident, RDF.type, HDS.Incident))
            for entity, link in ENTITY_LINKS.items():
                subject = URIRef(BASE + prefixes[entity] + identifier)
                subjects[REPORT_CLASSES[entity]] = subject
                graph.add((incident, link, subject))
                graph.add((subject, RDF.type, REPORT_CLASSES[entity]))

            for column, definition in schema["properties"].items():
                if column == "incident_id":
                    continue
                value = row.get(column)
                if value is None or value == "":
                    continue
                if value == definition.get("x-csv-missing"):
                    continue
                try:
                    # Use the same decimal, boolean and calendar-date parsing rules as report capture.
                    parsed = parse_value(column, value, definition)
                except ValueError as exc:
                    raise ReleaseValidationError(str(exc)) from exc
                if parsed == "":
                    continue
                if "enum" in definition and parsed not in definition["enum"]:
                    raise ReleaseValidationError(f"{column} must be one of the configured choices.")
                if parsed == definition.get("x-omit-from-rdf"):
                    continue
                datatype = URIRef(definition["x-rdf-datatype"])
                # Keep string literals plain and retain sub-microsecond timestamp precision.
                if datatype == XSD.string:
                    literal = Literal(parsed)
                else:
                    literal = Literal(parsed, datatype=datatype, normalize=datatype != XSD.dateTime)
                # Convert schema identifier strings back to RDF resources so the correct linked node owns this literal.
                entity = URIRef(definition["x-rdf-class"])
                predicate = URIRef(definition["x-rdf-property"])
                graph.add((subjects[entity], predicate, literal))
                if (entity == HDS.Incident and predicate == SAFELINE.violenceType
                        and str(literal) in profile["sexualViolenceCategories"]):
                    # This approved local violence category also has an official, broader HDS classification.
                    graph.add((incident, HDS.incidentDomain, HDS.sexualViolence))
    return graph


# Maximum xsd:integer reported by the deployment's AllegroGraph 9.0.3 parser.
ALLEGROGRAPH_INTEGER_MAX = 154742504910672534362390527


class ReleaseValidationError(ValueError):
    """A release rejection with a message safe to return to the reviewer."""


def validated_graph(csv_file, *, for_allegrograph=False):
    """Check the vocabulary, convert the CSV, then validate before any caller writes."""
    active = load_active_model()
    try:
        graph = csv_to_hds_graph(csv_file, active.profile, active.schema)
    except ReportCsvError as exc:
        raise ReleaseValidationError(str(exc)) from exc
    except csv.Error as exc:
        raise ReleaseValidationError("Malformed CSV quoting or field size.") from exc
    # Prefixes make exported Turtle readable without copying the ontology into the release.
    for prefix, namespace in active.graph.namespaces():
        graph.bind(prefix, namespace)
    graph.bind("data", BASE, replace=True)
    graph.bind("geo", GEO, replace=True)
    graph.bind("schema", SCHEMA, replace=True)
    if not graph:
        raise ValueError("Empty release")
    # Shared rules can refer to concepts defined only in the vocabulary. Validate
    # their union, then return the original release graph for upload. No inference is needed.
    validation_data = graph + active.graph
    conforms, report, _ = validate(validation_data, shacl_graph=active.shapes)
    if not conforms:
        # A result identifies its source rule. Return a configured local message
        # or a generic failure; the raw report can contain sensitive CSV values.
        for rule in report.objects(None, SH.sourceShape):
            message = active.local_shapes.value(rule, SH.message)
            if message is not None:
                raise ReleaseValidationError(str(message))
            if (rule, None, None) in active.shared_shapes:
                raise ReleaseValidationError("Release failed shared HDS SHACL validation.")
        raise ReleaseValidationError("Release failed SafeLine SHACL validation.")
    # A legal RDF integer can still exceed this database version’s storage ceiling. Check before sending any update.
    if for_allegrograph:
        for value in graph.objects():
            if isinstance(value, Literal) and value.datatype == XSD.integer and int(value) > ALLEGROGRAPH_INTEGER_MAX:
                raise ReleaseValidationError("An integer exceeds the AllegroGraph storage limit.")
    return graph


def convert(csv_file, output_file):
    """Write a validated CSV release to output_file as Turtle. Validation errors leave the existing export intact."""
    validated_graph(csv_file).serialize(destination=output_file, format="turtle")
