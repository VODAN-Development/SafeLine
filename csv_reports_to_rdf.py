"""Translate one approved CSV release directly to the shared and SafeLine RDF vocabulary."""
import csv
from urllib.parse import quote

from pyshacl import validate
from schema import parse_value
from report_csv import ReportCsvError, read_header, read_records
from hds_mapping import HDS, SAFELINE, GEO, SCHEMA, load_profile, property_iri
from hds_model import load_active_model
from rdflib import Graph, Literal, RDF, SH, XSD, URIRef

# Each supported input type has one spelling in RDF (e.g. a coordinate is an xsd:float).
RDF_TYPES = {"string": XSD.string, "integer": XSD.integer, "number": XSD.float,
             "boolean": XSD.boolean, "date": XSD.date, "date-time": XSD.dateTime}
BASE = "http://fieldlab2.org/data/"


def csv_to_hds_graph(csv_file, profile):
    """Return an RDF graph for csv_file using configured column names, entities and RDF properties."""
    graph = Graph()
    seen = set()
    # Resolve each RDF property once. RDFLib needs a URIRef for a predicate, not its short text name.
    bindings = {}
    entities = profile["entities"]
    for column, field in profile["fields"].items():
        if column != "incident_id":
            bindings[column] = property_iri(field["term"])
    prefixes = []
    for entity in entities.values():
        if "idPrefix" in entity:
            prefixes.append(entity["idPrefix"])
    with open(csv_file, newline="", encoding="utf-8-sig") as source:
        reader = csv.reader(source, strict=True)
        # Stop on an unapproved or duplicate CSV key before it can silently drop or publish a value.
        headers = read_header(reader, profile["fields"])
        for row in read_records(reader, headers):
            identifier = row.get("incident_id")
            if not identifier or not identifier.strip() or identifier in seen:
                raise ValueError(f"Missing or duplicate incident ID on CSV line {reader.line_num}")
            seen.add(identifier)
            # Encode spaces, slashes and other special characters as part of one identifier.
            identifier = quote(identifier, safe="")
            if identifier.startswith(tuple(prefixes)):
                raise ValueError("Incident ID conflicts with the related entity namespace")
            incident = URIRef(BASE + identifier)
            subjects = {}
            # Each related resource gets a stable ID and a link from the incident. The JSON names its class.
            for name, entity in entities.items():
                subject = incident
                if "link" in entity:
                    subject = URIRef(BASE + entity["idPrefix"] + identifier)
                    graph.add((incident, property_iri(entity["link"]), subject))
                subjects[name] = subject
                graph.add((subject, RDF.type, property_iri(entity["class"])))

            for column, predicate in bindings.items():
                definition = profile["fields"][column]
                value = row.get(column)
                if value is None or value == "":
                    continue
                if value == definition.get("legacyMissing"):
                    continue
                try:
                    # Use the same decimal, boolean and calendar-date parsing rules as report capture.
                    parsed = parse_value(column, value, definition)
                except ValueError as exc:
                    raise ReleaseValidationError(str(exc)) from exc
                if parsed == "":
                    continue
                if parsed == definition.get("omitFromRdf"):
                    continue
                datatype = RDF_TYPES[definition["type"]]
                # Plain text has no explicit datatype. Keep timestamp precision when serializing typed literals.
                if datatype == XSD.string:
                    literal = Literal(parsed)
                else:
                    literal = Literal(parsed, datatype=datatype, normalize=datatype != XSD.dateTime)
                subject = subjects[definition["entity"]]
                graph.add((subject, predicate, literal))
                if (subject == incident and predicate == SAFELINE.violenceType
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
    profile = load_profile()
    active = load_active_model(profile)
    try:
        graph = csv_to_hds_graph(csv_file, profile)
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
            message = active.sources["SafeLine SHACL"].value(rule, SH.message)
            if message is not None:
                raise ReleaseValidationError(str(message))
            if (rule, None, None) in active.sources["Shared HDS SHACL"]:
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
