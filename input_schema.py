"""Generate the JSON Schema for one normalized, flat SafeLine input record."""
import argparse
import json
import math
from datetime import date
from decimal import Decimal
from pathlib import Path

from rdflib import Graph, Literal, OWL, RDF, RDFS, SH, URIRef, XSD
from hds_mapping import CSV_FIELDS, ENTITY_LINKS, configured_path, load_local_shapes, load_profile

JSON_TYPES = {XSD.string: "string", XSD.integer: "integer", XSD.float: "number", XSD.date: "string",
              XSD.dateTime: "string", XSD.boolean: "boolean"}
ANNOTATIONS = {SH.name, SH.description, SH.order, SH.message, RDF.type, RDFS.label, RDFS.comment}
CONSTRAINTS = {SH.deactivated, SH.path, SH.targetClass, SH.targetSubjectsOf, SH.datatype, SH.minCount,
               SH.maxCount, SH.minInclusive, SH.maxInclusive, SH.minLength, SH.maxLength, SH["in"]}


def json_value(literal):
    """JSON has no native RDF date or decimal type."""
    if not isinstance(literal, Literal):
        raise ValueError("Expected a literal in a scalar input constraint")
    value = literal.toPython()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        value = float(value)
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("Expected a finite JSON number")
    if type(value) not in (str, int, float, bool):
        raise ValueError(f"Unsupported input constraint value: {literal}")
    return value


def applicable_property_shapes(shapes, predicate, owner):
    """Yield active rules for this property and whether they also target missing cells."""
    for shape in shapes.subjects(SH.path, predicate):
        # A property shape can target a class directly or belong to a node shape
        # that selects that class. A subjects-of target only sees existing values.
        targets = set(shapes.objects(shape, SH.targetClass))
        for parent in shapes.subjects(SH.property, shape):
            if (parent, SH.deactivated, Literal(True)) not in shapes:
                targets.update(shapes.objects(parent, SH.targetClass))
        applies_to_existing_values = (shape, SH.targetSubjectsOf, predicate) in shapes
        if owner not in targets and not applies_to_existing_values:
            continue
        if (shape, SH.deactivated, Literal(True)) in shapes:
            continue
        yield shape, owner in targets


def field_schema(model, shapes, predicate, owner):
    """Read constraints that apply to this property on this record's entity."""
    datatypes = set(model.objects(predicate, RDFS.range))
    field = {"x-rdf-property": str(predicate), "x-rdf-class": str(owner)}
    labels = []
    for label in model.objects(predicate, RDFS.label):
        labels.append(str(label))
    labels.sort()
    if labels:
        field["title"] = labels[0]
    required = False
    choices = None
    for shape, class_target in applicable_property_shapes(shapes, predicate, owner):
        for constraint in shapes.predicates(shape):
            if constraint not in ANNOTATIONS | CONSTRAINTS and str(constraint).startswith(str(SH)):
                raise ValueError(f"Unsupported input shape constraint {constraint} on {predicate}")
        datatypes.update(shapes.objects(shape, SH.datatype))
        for count in shapes.objects(shape, SH.minCount):
            if int(count) > 1:
                raise ValueError(f"The static field {predicate} cannot represent multiple values")
            if class_target and int(count) == 1:
                required = True
        if (shape, SH.maxCount, Literal(0)) in shapes:
            raise ValueError(f"The selected field {predicate} is prohibited")
        # All applicable shapes must pass. Keep the highest lower bound
        # and the lowest upper bound, regardless of RDF statement order.
        for constraint, key in [(SH.minInclusive, "minimum"), (SH.minLength, "minLength")]:
            for bound in shapes.objects(shape, constraint):
                value = json_value(bound)
                if key not in field or value > field[key]:
                    field[key] = value
        for constraint, key in [(SH.maxInclusive, "maximum"), (SH.maxLength, "maxLength")]:
            for bound in shapes.objects(shape, constraint):
                value = json_value(bound)
                if key not in field or value < field[key]:
                    field[key] = value
        for head in shapes.objects(shape, SH["in"]):
            allowed = []
            for item in shapes.items(head):
                allowed.append(json_value(item))
            if choices is None:
                choices = allowed
            else:
                common = []
                for value in choices:
                    if value in allowed:
                        common.append(value)
                choices = common
    if len(datatypes) != 1:
        raise ValueError(f"Incompatible direct HDS datatype or missing range for {predicate}")
    datatype = datatypes.pop()
    if datatype not in JSON_TYPES:
        raise ValueError(f"Unsupported datatype {datatype} for {predicate}")
    field["type"] = JSON_TYPES[datatype]
    if datatype == XSD.date:
        field["format"] = "date"
    if datatype == XSD.dateTime:
        field["format"] = "date-time"
    if choices is not None:
        if not choices:
            raise ValueError(f"Conflicting enumerations for {predicate}")
        field["enum"] = sorted(set(choices), key=json.dumps)
    for low, high in [("minimum", "maximum"), ("minLength", "maxLength")]:
        if low in field and high in field and field[low] > field[high]:
            raise ValueError(f"Conflicting bounds for {predicate}")
    return field, required


def check_shape_paths(shapes, terms):
    """A flat CSV cell can name one property, not a sequence of RDF links."""
    for entity in ["Incident", *ENTITY_LINKS]:
        for node in shapes.subjects(SH.targetClass, terms[entity]):
            if (node, SH.deactivated, Literal(True)) in shapes:
                continue
            for shape in [node, *shapes.objects(node, SH.property)]:
                if (shape, SH.deactivated, Literal(True)) in shapes:
                    continue
                for path in shapes.objects(shape, SH.path):
                    if not isinstance(path, URIRef):
                        raise ValueError("Complex SHACL paths require an explicit input mapping")


def generate_schema(model, shapes, profile):
    terms = profile.terms
    check_shape_paths(shapes, terms)
    properties = {"incident_id": {"type": "string", "minLength": 1}}
    required = ["incident_id"]
    for column, (entity, role) in CSV_FIELDS.items():
        field, mandatory = field_schema(model, shapes, terms[role], terms[entity])
        properties[column] = field
        if mandatory:
            required.append(column)
    # Start from local approval. A new declaration in the shared ontology
    # cannot, by itself, add a field to a SafeLine release.
    for predicate, entity in sorted(profile.additional_properties.items()):
        owner = terms[entity]
        kinds = set(model.objects(predicate, RDF.type))
        if OWL.DatatypeProperty not in kinds or OWL.ObjectProperty in kinds or OWL.Class in kinds:
            raise ValueError(f"Missing or incompatible approved data property: {predicate}")
        if (predicate, OWL.deprecated, Literal(True)) in model:
            raise ValueError(f"Deprecated approved property: {predicate}")
        if set(model.objects(predicate, RDFS.domain)) != {owner}:
            raise ValueError(f"Approved property has a different domain: {predicate}")
        column = str(predicate)
        field, mandatory = field_schema(model, shapes, predicate, owner)
        properties[column] = field
        if mandatory:
            required.append(column)
    return {"$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object", "properties": properties, "required": required,
            "additionalProperties": False}


def load_shapes(terms):
    local = load_local_shapes(terms)
    shared = Graph()
    path = configured_path("HDS_SHARED_SHAPES")
    if path:
        shared.parse(path, format="turtle")
    return local, shared


def current_input_schema():
    from hds_model import load_hds_model

    profile = load_profile()
    local, shared = load_shapes(profile.terms)
    shapes = local + shared
    model = load_hds_model(profile=profile, shapes=shapes)
    return generate_schema(model, shapes, profile)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    output = json.dumps(current_input_schema(), indent=2, ensure_ascii=False) + "\n"
    if args.output:
        args.output.write_text(output, encoding="utf-8")
    else:
        print(output, end="")
