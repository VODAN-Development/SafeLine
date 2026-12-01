import csv
from urllib.parse import quote

from pyshacl import validate
from input_schema import load_shapes
from schema import parse_value
from report_csv import ReportCsvError, read_header, read_records
from hds_mapping import ENTITY_LINKS, GEO, SCHEMA, load_profile
from hds_model import load_model_and_schema
from rdflib import Graph, Literal, RDF, XSD, URIRef

BASE = "http://fieldlab2.org/data/"


def csv_to_hds_graph(csv_file, profile, schema):
    graph = Graph()
    seen = set()
    prefixes = {"Location": "location_", "Victim": "victim_", "Perpetrator": "perp_", "Publication": "publication_"}
    with open(csv_file, newline="", encoding="utf-8-sig") as source:
        reader = csv.reader(source, strict=True)
        headers = read_header(reader, schema["properties"])
        for row in read_records(reader, headers):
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
                if value == definition.get("x-csv-missing"):
                    continue
                try:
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
                entity = URIRef(definition["x-rdf-class"])
                predicate = URIRef(definition["x-rdf-property"])
                graph.add((subjects[entity], predicate, literal))
                if predicate == profile.terms.get("violenceType") and str(literal) in profile.sexual_violence_categories:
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
    model, schema = load_model_and_schema(model_source, profile, combined)
    try:
        graph = csv_to_hds_graph(csv_file, profile, schema)
    except ReportCsvError as exc:
        raise ReleaseValidationError(str(exc)) from exc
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
