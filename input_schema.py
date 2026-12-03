"""Generate the JSON Schema for one normalized, flat SafeLine input record."""
import argparse
import json
from pathlib import Path

from jsonschema import Draft202012Validator
from rdflib import Literal, OWL, RDF, RDFS, SH, XSD
from hds_mapping import HDS, SAFELINE, REPORT_CLASSES, property_iri

# JSON has fewer types than RDF: dates travel as strings with an additional format constraint.
JSON_TYPES = {XSD.string: "string", XSD.integer: "integer", XSD.float: "number", XSD.date: "string",
              XSD.dateTime: "string", XSD.boolean: "boolean"}
# SHACL annotations describe rules to people. The constraints below are the ones a scalar control can express.
ANNOTATIONS = {SH.name, SH.description, SH.order, SH.message, RDF.type, RDFS.label, RDFS.comment}
CONSTRAINTS = {SH.node, SH["or"], SH.deactivated, SH.path, SH.targetClass, SH.targetSubjectsOf, SH.datatype, SH.minCount,
               SH.maxCount, SH.minInclusive, SH.maxInclusive, SH.minLength, SH.maxLength, SH["in"]}


def property_shape_targets(shapes, predicate):
    """Yield each active direct property shape and the classes it targets."""
    # subjects finds the rules whose sh:path equals this field, regardless of whether a rule has a name.
    for shape in shapes.subjects(SH.path, predicate):
        # A property shape can target a class directly or belong to a node shape
        # that selects that class. A subjects-of target only sees existing values.
        if (shape, SH.deactivated, Literal(True)) in shapes:
            continue
        targets = set(shapes.objects(shape, SH.targetClass))
        # In the official CDM, IncidentShape includes named groups such as
        # CasualtyIncidentShape with sh:node. These groups describe the same incident.
        for parent in shapes.subjects(SH.property, shape):
            if (parent, SH.deactivated, Literal(True)) in shapes:
                continue
            targets.update(shapes.objects(parent, SH.targetClass))
            for outer in shapes.subjects(SH.node, parent):
                # A property path starts a rule about a different value, not this subject.
                if (outer, SH.path, None) not in shapes and (outer, SH.deactivated, Literal(True)) not in shapes:
                    targets.update(shapes.objects(outer, SH.targetClass))
        yield shape, targets


def applicable_property_shapes(shapes, predicate, owner):
    """Yield (shape, targets_class) for rules that apply to this property on the given owner."""
    for shape, targets in property_shape_targets(shapes, predicate):
        if owner in targets or (shape, SH.targetSubjectsOf, predicate) in shapes:
            # transitive_objects includes the starting shape and follows sh:node to named value shapes.
            for rule in shapes.transitive_objects(shape, SH.node):
                if (rule, SH.deactivated, Literal(True)) not in shapes:
                    yield rule, rule == shape and owner in targets


def check_field_declaration(graph, predicate, owner, shared_shapes, shapes):
    """Check that a property can hold a single literal on this class. Raise ValueError for unsupported bindings."""
    # rdf:type distinguishes a literal-valued property from a link to another resource.
    kinds = set(graph.objects(predicate, RDF.type))
    if kinds.intersection({OWL.ObjectProperty, OWL.AnnotationProperty, OWL.Class, RDFS.Class}):
        raise ValueError(f"{predicate} is not a scalar property")
    if (predicate, OWL.deprecated, Literal(True)) in graph:
        raise ValueError(f"Deprecated property: {predicate}")
    # Terms owned by HDS and SafeLine need a real datatype property declaration.
    # Imported terms can instead be described by a shared shape on their owner.
    domains = set(graph.objects(predicate, RDFS.domain))
    if domains and domains != {owner}:
        raise ValueError(f"Incompatible direct HDS domain for {predicate}")
    if OWL.DatatypeProperty in kinds and domains == {owner}:
        return
    # Owned terms without a declared domain (e.g. hds:victimCount) still need
    # a shared class-specific property shape and an actual vocabulary declaration.
    owned = str(predicate).startswith((str(HDS), str(SAFELINE)))
    if owned and OWL.DatatypeProperty not in kinds:
        raise ValueError(f"Missing required declaration for {predicate}")
    # Reused standard terms may instead carry their class and type in SHACL.
    source = shapes if RDF.Property in kinds else shared_shapes
    for _, targets in property_shape_targets(source, predicate):
        if owner in targets:
            return
    raise ValueError(f"Missing required declaration for {predicate} on {owner}")


def field_schema(model, shapes, shared_shapes, predicate, owner):
    """Check a scalar binding and project its constraints onto one input field."""
    check_field_declaration(model, predicate, owner, shared_shapes, shapes)
    datatypes = set(model.objects(predicate, RDFS.range))
    field = {"x-rdf-property": str(predicate), "x-rdf-class": str(owner)}
    # RDF statements have no ordering; choose a stable label for the HTML control.
    labels = sorted(map(str, model.objects(predicate, RDFS.label)))
    if labels:
        field["title"] = labels[0]
    required = False
    choices = None
    for shape, class_target in applicable_property_shapes(shapes, predicate, owner):
        # The official text shape allows both plain and language-tagged strings.
        # A CSV cell represents plain text. Other alternatives need a different input model.
        for head in shapes.objects(shape, SH["or"]):
            alternatives = []
            # items reads the RDF list of alternatives. Each branch must describe one permitted literal datatype.
            for branch in shapes.items(head):
                rules = list(shapes.predicate_objects(branch))
                if len(rules) != 1 or rules[0][0] != SH.datatype:
                    raise ValueError(f"Unsupported field alternatives on {predicate}")
                alternatives.append(rules[0][1])
            if set(alternatives) != {XSD.string, RDF.langString}:
                raise ValueError(f"Unsupported field alternatives on {predicate}")
            datatypes.add(XSD.string)
        # A form can project simple value constraints. pySHACL applies the full
        # shared and local shapes again to the RDF dataset before publication.
        for key in shapes.predicates(shape):
            if str(key).startswith(str(SH)) and key not in ANNOTATIONS | CONSTRAINTS:
                raise ValueError(f"Unsupported input shape constraint {key} on {predicate}")
        datatypes.update(shapes.objects(shape, SH.datatype))
        # Only a class target can require a missing value. A subjects-of rule already assumes one is present.
        for count in shapes.objects(shape, SH.minCount):
            if int(count) > 1:
                raise ValueError(f"The static field {predicate} cannot represent multiple values")
            if class_target and int(count) == 1:
                required = True
        if (shape, SH.maxCount, Literal(0)) in shapes:
            raise ValueError(f"The selected field {predicate} is prohibited")
        # All applicable shapes must pass. Keep the highest lower bound
        # and the lowest upper bound, regardless of RDF statement order.
        bounds = [(SH.minInclusive, "minimum", max), (SH.minLength, "minLength", max),
                  (SH.maxInclusive, "maximum", min), (SH.maxLength, "maxLength", min)]
        for constraint, key, stricter in bounds:
            for bound in shapes.objects(shape, constraint):
                # Integer and float bounds become ordinary JSON numbers.
                value = bound.toPython()
                if not isinstance(value, (int, float)):
                    raise ValueError(f"Unsupported bound for {predicate}")
                field[key] = stricter(field.get(key, value), value)
        # sh:in refers to an RDF list. All applicable lists must allow the submitted value.
        for head in shapes.objects(shape, SH["in"]):
            allowed = set()
            for item in shapes.items(head):
                if not isinstance(item, Literal):
                    raise ValueError(f"A field choice must be a literal on {predicate}")
                value = item.toPython()
                if not isinstance(value, (str, bool, int, float)):
                    raise ValueError(f"Unsupported choice for {predicate}")
                allowed.add(value)
            if choices is None:
                choices = allowed
            else:
                choices.intersection_update(allowed)
    # Combine ontology ranges and SHACL types. Conflicting types would make the CSV conversion ambiguous.
    if len(datatypes) != 1:
        raise ValueError(f"Incompatible direct HDS datatype or missing range for {predicate}")
    datatype = datatypes.pop()
    if datatype not in JSON_TYPES:
        raise ValueError(f"Unsupported datatype {datatype} for {predicate}")
    field["type"] = JSON_TYPES[datatype]
    field["x-rdf-datatype"] = str(datatype)
    if datatype == XSD.date:
        field["format"] = "date"
    if datatype == XSD.dateTime:
        field["format"] = "date-time"
    if choices is not None:
        # An empty intersection means that no value could satisfy all shape rules.
        if not choices:
            raise ValueError(f"Conflicting enumerations for {predicate}")
        field["enum"] = sorted(choices, key=json.dumps)
    for low, high in [("minimum", "maximum"), ("minLength", "maxLength")]:
        if low in field and high in field and field[low] > field[high]:
            raise ValueError(f"Conflicting bounds for {predicate}")
    return field, required


def generate_schema(model, shapes, shared_shapes, profile):
    """Return a JSON Schema for the approved CSV columns using vocabulary types, shape constraints and local capture settings."""
    properties = {"incident_id": {"type": "string", "minLength": 1, "title": "Incident ID",
                                  "x-section": "Report", "x-generate": "incident-id"}}
    # Keys starting with x- are hints for SafeLine. Standard JSON Schema keys
    # (type, minimum, enum, etc.) are enforced by the validation library.
    required = ["incident_id"]
    used = set()
    for column, binding in profile["fields"].items():
        if not column or column == "incident_id":
            raise ValueError("A field must have a unique CSV key distinct from incident_id")
        owner = binding["entity"]
        predicate = property_iri(binding["term"])
        if (owner, predicate) in used:
            raise ValueError(f"Duplicate property binding for {column}")
        used.add((owner, predicate))
        # The field carries its subject class and predicate so capture and conversion share this one binding.
        field, mandatory = field_schema(model, shapes, shared_shapes, predicate, REPORT_CLASSES[owner])
        if owner == "Incident" and predicate == HDS.victimCount and field["x-rdf-datatype"] != str(XSD.integer):
            raise ValueError("The aggregate requires an integer victimCount")
        field.setdefault("title", binding.get("title", column.replace("_", " ").capitalize()))
        field["x-section"] = binding.get("section", owner)
        # Presentation settings belong to SafeLine; the upstream vocabulary is also used by other applications.
        visible = binding.get("visible", True)
        if not isinstance(visible, bool):
            raise ValueError(f"Expected a boolean visibility setting for {column}")
        if not visible:
            field["readOnly"] = True
        if binding.get("multiline") and field["type"] == "string":
            field["x-multiline"] = True
        if binding.get("generate") == "today" and field.get("format") == "date":
            field["x-generate"] = "today"
        if "default" in binding and Draft202012Validator(field).is_valid(binding["default"]):
            field["default"] = binding["default"]
        if not visible and binding.get("generate") and "x-generate" not in field:
            raise ValueError(f"Cannot generate a value for hidden field {column}")
        # Preserve older numeric CSVs that used the text None to mean an absent value.
        if "legacyMissing" in binding and field["type"] in ("integer", "number"):
            field["x-csv-missing"] = binding["legacyMissing"]
        if "omitFromRdf" in binding:
            field["x-omit-from-rdf"] = binding["omitFromRdf"]
        if mandatory or binding.get("captureRequired"):
            required.append(column)
        properties[column] = field
    if ("Incident", HDS.victimCount) not in used:
        raise ValueError("The aggregate report requires an incident victim count")
    return {"$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object", "properties": properties, "required": required,
            "additionalProperties": False, "x-sections": profile.get("sections", {})}


if __name__ == "__main__":
    # The loader calls generate_schema after selecting a model. Import it only in the CLI.
    from hds_model import load_active_model

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    output = json.dumps(load_active_model().schema, indent=2, ensure_ascii=False) + "\n"
    if args.output:
        args.output.write_text(output, encoding="utf-8")
    else:
        print(output, end="")
