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


def field_schema(model, shapes, predicate, owner):
    """Read constraints that apply to this property on this record's entity."""
    datatypes = set(model.objects(predicate, RDFS.range))
    field = {"x-rdf-property": str(predicate), "x-rdf-class": str(owner)}
    labels = sorted(str(label) for label in model.objects(predicate, RDFS.label))
    if labels:
        field["title"] = labels[0]
    required = False
    choices = None
    for shape in shapes.subjects(SH.path, predicate):
        targets = set(shapes.objects(shape, SH.targetClass))
        for parent in shapes.subjects(SH.property, shape):
            if (parent, SH.deactivated, Literal(True)) not in shapes:
                targets.update(shapes.objects(parent, SH.targetClass))
        targets_present_values = (shape, SH.targetSubjectsOf, predicate) in shapes
        if owner not in targets and not targets_present_values:
            continue
        if (shape, SH.deactivated, Literal(True)) in shapes:
            continue
        for constraint in shapes.predicates(shape):
            if constraint not in ANNOTATIONS | CONSTRAINTS and str(constraint).startswith(str(SH)):
                raise ValueError(f"Unsupported input shape constraint {constraint} on {predicate}")
        datatypes.update(shapes.objects(shape, SH.datatype))
        for count in shapes.objects(shape, SH.minCount):
            if int(count) > 1:
                raise ValueError(f"The static field {predicate} cannot represent multiple values")
            if owner in targets and int(count) == 1:
                required = True
        if (shape, SH.maxCount, Literal(0)) in shapes:
            raise ValueError(f"The selected field {predicate} is prohibited")
        for constraint, key, combine in [
            (SH.minInclusive, "minimum", max), (SH.maxInclusive, "maximum", min),
            (SH.minLength, "minLength", max), (SH.maxLength, "maxLength", min),
        ]:
            for bound in shapes.objects(shape, constraint):
                value = json_value(bound)
                field[key] = combine(field.get(key, value), value)
        for head in shapes.objects(shape, SH["in"]):
            allowed = []
            for item in shapes.items(head):
                allowed.append(json_value(item))
            if choices is None:
                choices = allowed
            else:
                choices = [value for value in choices if value in allowed]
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


def generate_schema(model, shapes, terms):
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
    properties = {"incident_id": {"type": "string", "minLength": 1}}
    required = ["incident_id"]
    for column, (entity, role) in CSV_FIELDS.items():
        field, mandatory = field_schema(model, shapes, terms[role], terms[entity])
        properties[column] = field
        if mandatory:
            required.append(column)
    # An additional scalar property has no historical CSV name. Its full IRI
    # is a stable key for JSON and imported CSVs, even across namespaces.
    mapped = set(terms.values())
    for entity in ["Incident", *ENTITY_LINKS]:
        owner = terms[entity]
        for predicate in sorted(model.subjects(RDFS.domain, owner), key=str):
            if predicate in mapped or (predicate, RDF.type, OWL.DatatypeProperty) not in model:
                continue
            if (predicate, OWL.deprecated, Literal(True)) in model:
                continue
            if set(model.objects(predicate, RDFS.domain)) != {owner}:
                raise ValueError(f"Ambiguous input field domain for {predicate}")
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
    model = load_hds_model(terms=profile.terms, shapes=shapes)
    return generate_schema(model, shapes, profile.terms)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    output = json.dumps(current_input_schema(), indent=2, ensure_ascii=False) + "\n"
    if args.output:
        args.output.write_text(output, encoding="utf-8")
    else:
        print(output, end="")
