"""Translate an approved CSV release directly to the shared HDS vocabulary.

Every row is de-identified (deidentify.py, R3.4) before it is mapped to RDF, so
the graph that is validated and uploaded never contains the captured values of
dropped or generalised fields. The CSV is read as text, so the encrypted store
can be decrypted in memory without a plaintext copy on disk (R3.3).
"""
import csv
import io
from urllib.parse import quote

from pyshacl import validate
from deidentify import deidentify_row, load_key, release_profile
from schema import parse_value
from report_csv import ReportCsvError, read_header, read_records
from hds_mapping import HDS, GEO, SCHEMA, load_profile, property_iri
from hds_model import load_active_model
from rdflib import Graph, Literal, RDF, SH, XSD, URIRef

# Each supported input type has one spelling in RDF (e.g. a coordinate is an xsd:float).
RDF_TYPES = {"string": XSD.string, "integer": XSD.integer, "number": XSD.float,
             "boolean": XSD.boolean, "date": XSD.date, "date-time": XSD.dateTime,
             "year-month": XSD.gYearMonth}
BASE = "http://fieldlab2.org/data/"


def csv_to_hds_graph(csv_text, profile, key):
    """Return an RDF graph for the de-identified rows of csv_text.

    profile is the captured field configuration: it decides which CSV columns are
    approved. The RDF mapping uses release_profile(profile), which describes the
    de-identified values. key pseudonymises the incident IDs.
    """
    graph = Graph()
    seen = set()
    release = release_profile(profile)
    # Resolve each RDF property once. RDFLib needs a URIRef for a predicate, not its short text name.
    bindings = {}
    entities = release["entities"]
    for column, field in release["fields"].items():
        if column != "incident_id":
            bindings[column] = property_iri(field["term"])
    prefixes = []
    for entity in entities.values():
        if "idPrefix" in entity:
            prefixes.append(entity["idPrefix"])
    reader = csv.reader(io.StringIO(csv_text, newline=""), strict=True)
    # Stop on an unapproved or duplicate CSV key before it can silently drop or publish a value.
    headers = read_header(reader, profile["fields"])
    for raw in read_records(reader, headers):
        # Check the real ID; its pseudonym is deterministic, so duplicates stay duplicates.
        raw_identifier = raw.get("incident_id")
        if not raw_identifier or not raw_identifier.strip() or raw_identifier in seen:
            raise ValueError(f"Missing or duplicate incident ID on CSV line {reader.line_num}")
        seen.add(raw_identifier)

        # First check the original values with the same rules as the form,
        # so wrong data (like an age of 9999999) stops the release.
        for column, value in raw.items():
            field = profile["fields"][column]
            if value == "" or value == field.get("legacyMissing"):
                continue
            try:
                parse_value(column, value, field)
            except ValueError as exc:
                raise ReleaseValidationError(str(exc)) from exc

        # Below this point only the de-identified row is read.
        row = deidentify_row(raw, key)
        identifier = row["incident_id"]
        # Encode spaces, slashes and other special characters as part of one identifier.
        identifier = quote(identifier, safe="")
        if identifier.startswith(tuple(prefixes)):
            raise ValueError("Incident ID conflicts with the related entity namespace")
        incident = URIRef(BASE + identifier)
        subjects = {}
        # Prepare stable identifiers. An identifier alone adds nothing to the graph.
        for name, entity in entities.items():
            subject = incident
            if "link" in entity:
                subject = URIRef(BASE + entity["idPrefix"] + identifier)
            subjects[name] = subject

        for column, predicate in bindings.items():
            definition = release["fields"][column]
            value = row.get(column)
            if value is None or value == "":
                continue
            if definition["entity"] == "Publication" and not value.strip():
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
            if (subject == incident and predicate == HDS.violenceType
                    and str(literal) in release["sexualViolenceCategories"]):
                # This approved local violence category also has an official, broader HDS classification.
                graph.add((incident, HDS.incidentDomain, HDS.sexualViolence))

        # Add the class and link after writing the fields. In RDFLib, None
        # matches any property or value. A document with no fields is omitted.
        for name, entity in entities.items():
            subject = subjects[name]
            if name == "Publication" and (subject, None, None) not in graph:
                continue
            graph.add((subject, RDF.type, property_iri(entity["class"])))
            if "link" in entity:
                graph.add((incident, property_iri(entity["link"]), subject))
    return graph


# Maximum xsd:integer reported by the deployment's AllegroGraph 9.0.3 parser.
ALLEGROGRAPH_INTEGER_MAX = 154742504910672534362390527


class ReleaseValidationError(ValueError):
    """A release rejection with a message safe to return to the reviewer."""


def validated_graph(csv_text, *, for_allegrograph=False):
    """De-identify and convert the CSV text, check the vocabulary, then validate before any caller writes.

    Raises DeidentificationError without a valid DEID_KEY, so nothing identifiable is published.
    """
    key = load_key()
    profile = load_profile()
    # Check the terms that are actually published, including the de-identified ones.
    active = load_active_model(release_profile(profile))
    try:
        graph = csv_to_hds_graph(csv_text, profile, key)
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


def convert_text(csv_text):
    """Return the validated, de-identified release for csv_text as Turtle (nothing is written to disk)."""
    return validated_graph(csv_text).serialize(format="turtle")


def convert(csv_file, output_file):
    """Write a validated, de-identified release of a plaintext CSV file to output_file as Turtle."""
    with open(csv_file, newline="", encoding="utf-8-sig") as source:
        graph = validated_graph(source.read())
    # Validation errors leave the existing export intact.
    graph.serialize(destination=output_file, format="turtle")
