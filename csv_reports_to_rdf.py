import csv
from datetime import date
from decimal import Decimal, InvalidOperation
from urllib.parse import quote
from pathlib import Path

from owlrl import DeductiveClosure, OWLRL_Semantics
from schema import SCHEMA as FORM_FIELDS
from hds_mapping import HDS, configured_path, load_terms, mapped_graph
from hds_model import load_hds_model
from rdflib import Graph, Namespace, Literal, OWL, RDF, RDFS, XSD, URIRef

BASE = "http://fieldlab2.org/data/"
SORD = Namespace("http://fieldlab2.org/ontology/sord#")
SCHEMA = Namespace("http://schema.org/")
GEO = Namespace("http://www.w3.org/2003/01/geo/wgs84_pos#")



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


def build_source_graph(csv_file):
    """Read the SafeLine source representation before applying CDM alignments."""
    seen = set()
    g = Graph()
    g.bind("sord", SORD)
    g.bind("schema", SCHEMA)
    g.bind("geo", GEO)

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
            loc_uri      = URIRef(BASE + "location_"   + incident_id)
            victim_uri   = URIRef(BASE + "victim_"     + incident_id)
            perp_uri     = URIRef(BASE + "perp_"       + incident_id)
            pub_uri      = URIRef(BASE + "publication_" + incident_id)

            # -------------------------
            # INCIDENT
            # -------------------------
            category = optional_choice(row, "violence_type")
            count = optional_integer(row.get("num_victims"))
            if count is not None:
                g.add((incident_uri, SORD.numberOfVictims, count))
            g.add((incident_uri, RDF.type, SORD.SexualViolenceIncident))

            if row.get("org_id"):
                g.add((incident_uri, SORD.organisationId, Literal(row["org_id"])))
            if row.get("input_by"):
                g.add((incident_uri, SORD.inputBy, Literal(row["input_by"])))
            add_date(g, incident_uri, SORD.dateReportReceived, row, "date_received")
            add_date(g, incident_uri, SORD.dateReportRecorded, row, "date_recorded")
            
            add_date(g, incident_uri, SORD.incidentDate, row, "incident_date")
            
            # Map time range to schema.org temporal tracking
            time_range = optional_choice(row, "incident_time_range")
            if time_range and time_range != "Unknown":
                g.add((incident_uri, SCHEMA.temporal, Literal(time_range)))
                
            if category:
                g.add((incident_uri, SORD.violenceType, Literal(category)))
            if row.get("short_desc"):
                g.add((incident_uri, SCHEMA.description, Literal(row["short_desc"])))

            # -------------------------
            # LOCATION
            # -------------------------
            g.add((incident_uri, SORD.hasLocation, loc_uri))
            g.add((loc_uri, RDF.type, SORD.Location))

            if row.get("country"):
                g.add((loc_uri, SORD.country, Literal(row["country"])))
            if row.get("state"):
                g.add((loc_uri, SORD.state, Literal(row["state"])))
            if row.get("town"):
                g.add((loc_uri, SORD.town, Literal(row["town"])))
            if row.get("village"):
                g.add((loc_uri, SORD.village, Literal(row["village"])))
            if row.get("camp"):
                g.add((loc_uri, SORD.camp, Literal(row["camp"])))
                
            # Standards-Aligned GEO Mapping
            if row.get("latitude") and row["latitude"] != "None":
                g.add((loc_uri, GEO.lat, Literal(row["latitude"], datatype=XSD.float)))
            if row.get("longitude") and row["longitude"] != "None":
                g.add((loc_uri, GEO.long, Literal(row["longitude"], datatype=XSD.float)))

            # -------------------------
            # VICTIM
            # -------------------------
            g.add((incident_uri, SORD.hasVictim, victim_uri))
            g.add((victim_uri, RDF.type, SORD.Victim))

            if row.get("victim_age") and row["victim_age"] != "None":
                g.add((victim_uri, SORD.age, optional_integer(row["victim_age"])))
            gender = optional_choice(row, "victim_gender")
            if gender:
                g.add((victim_uri, SORD.gender, Literal(gender)))

            # -------------------------
            # PERPETRATOR
            # -------------------------
            g.add((incident_uri, SORD.hasPerpetrator, perp_uri))
            g.add((perp_uri, RDF.type, SORD.Perpetrator))

            if row.get("num_perpetrators") and row["num_perpetrators"] != "None":
                g.add((perp_uri, SORD.numberOfPerpetrators, optional_integer(row["num_perpetrators"])))
            if row.get("perp_affiliation"):
                g.add((perp_uri, SORD.affiliation, Literal(row["perp_affiliation"])))

            # -------------------------
            # PUBLICATION
            # -------------------------
            g.add((incident_uri, SORD.hasSource, pub_uri))
            g.add((pub_uri, RDF.type, SORD.Publication))

            if row.get("pub_type"):
                g.add((pub_uri, SORD.publicationType, Literal(row["pub_type"])))
            add_date(g, pub_uri, SCHEMA.datePublished, row, "pub_date")
            if row.get("pub_link"):
                g.add((pub_uri, SCHEMA.url, Literal(row["pub_link"])))

    return g


ALIGNMENT_FILE = Path(__file__).with_name("sord_to_cdm_mapper.ttl")


def materialize_cdm(source, alignment, terms, model):
    """Reason on a working graph and select CDM instance triples for release."""
    sord_model = Graph().parse(Path(__file__).with_name("sord_ontology.ttl"), format="turtle")
    closure = source + sord_model + model + alignment
    DeductiveClosure(OWLRL_Semantics).expand(closure)

    # These two entailments are required by the SafeLine aggregate contract.
    if ((SORD.SexualViolenceIncident, RDFS.subClassOf, terms["Incident"]) not in closure
            or (SORD.numberOfVictims, RDFS.subPropertyOf, terms["victimCount"]) not in closure):
        raise ReleaseValidationError("The SORD alignment does not entail the required CDM mappings.")

    classes = set(model.subjects(RDF.type, OWL.Class)) | set(model.subjects(RDF.type, RDFS.Class))
    properties = set()
    for kind in (OWL.DatatypeProperty, OWL.ObjectProperty, RDF.Property):
        properties.update(model.subjects(RDF.type, kind))
    cdm = Graph()
    for subject in set(source.subjects()):
        for predicate, value in closure.predicate_objects(subject):
            if predicate in properties or (predicate == RDF.type and isinstance(value, URIRef) and value in classes):
                cdm.add((subject, predicate, value))
    return cdm


def build_graph(csv_file, model_source=None, *, terms=None):
    if terms is None:
        terms = load_terms()
    model = load_hds_model(model_source, terms=terms)
    source = build_source_graph(csv_file)
    alignment = mapped_graph(ALIGNMENT_FILE, terms)
    source += materialize_cdm(source, alignment, terms, model)
    for prefix, namespace in model.namespaces():
        source.bind(prefix, namespace)
    return source


# Maximum xsd:integer reported by the deployment's AllegroGraph 9.0.3 parser.
ALLEGROGRAPH_INTEGER_MAX = 154742504910672534362390527


class ReleaseValidationError(ValueError):
    """A release rejection with a message safe to return to the reviewer."""


def validated_graph(csv_file, model_source=None, *, for_allegrograph=False):
    from pyshacl import validate

    terms = load_terms()
    graph = build_graph(csv_file, model_source, terms=terms)
    if not graph:
        raise ValueError("Empty release")
    directory = Path(__file__).with_name("ontology")
    shapes = mapped_graph(directory / "safeline-shapes-v1.ttl", terms)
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
