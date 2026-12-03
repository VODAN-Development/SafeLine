"""Describe the terms in the same model snapshot used to build the reporting form."""
import json
import re

from rdflib import BNode, DCTERMS, Literal, OWL, RDF, RDFS, SH, SKOS, URIRef, XSD

from hds_mapping import ENTITY_LINKS, REPORT_CLASSES, HDS
from input_schema import ANNOTATIONS, applicable_property_shapes, field_schema, property_shape_targets


def describe_term(term, sources):
    """Return an identifier, display labels and sourced definitions for term across the named source graphs."""
    labels = set()
    short_name = str(term)
    definitions = []
    origins = []
    for source, graph in sources.items():
        # None is a wildcard in RDFLib. Look for an actual description of this subject in each source.
        if (term, None, None) not in graph:
            continue
        origins.append(source)
        # Use bound prefixes for readable labels while keeping the full IRI as the lookup key.
        name = graph.namespace_manager.normalizeUri(term)
        if not name.startswith("<"):
            short_name = name
        # Different vocabularies use different label predicates. Keep the available labels and their definitions.
        for predicate in (SKOS.prefLabel, RDFS.label, DCTERMS.title):
            labels.update(str(value) for value in graph.objects(term, predicate))
        for annotation in (SKOS.definition, RDFS.comment, DCTERMS.description):
            for value in graph.objects(term, annotation):
                definitions.append(f"{source}: {value}")
    return {"iri": str(term), "label": " / ".join(sorted(labels)) or short_name,
            "name": short_name, "origins": origins, "definitions": sorted(set(definitions))}


def display_rule_value(graph, value):
    """Show a rule value as text, using RDFLib to print nested SHACL expressions as Turtle."""
    if isinstance(value, BNode):
        # A blank node can be an anonymous rule or an RDF list. Its concise bounded
        # description includes its outgoing triples and any nested anonymous nodes.
        return graph.cbd(value).serialize(format="turtle").strip()
    if isinstance(value, URIRef):
        # n3 replaces a long identifier with a prefix when the graph knows one.
        return value.n3(graph.namespace_manager)
    return str(value)


def property_rules(predicate, owner, shapes, shape_sources):
    """Return rules, literal datatypes and sourced descriptions for predicate on owner in the supplied shape graphs."""
    rules = set()
    descriptions = set()
    datatypes = set()
    selected = set()
    for shape, _ in applicable_property_shapes(shapes, predicate, owner):
        selected.add(shape)
    # Some shapes select a specific scheme by identifier instead of targeting all members of a class.
    if owner is None:
        for shape in shapes.subjects(SH.path, predicate):
            if (shape, SH.deactivated, Literal(True)) in shapes:
                continue
            for parent in [shape, *shapes.subjects(SH.property, shape)]:
                if (parent, SH.targetNode, None) in shapes and (parent, SH.deactivated, Literal(True)) not in shapes:
                    selected.add(shape)
    # Read each original shape graph directly; its name labels every rule we find there.
    for source, graph in shape_sources.items():
        for shape in selected:
            for key, value in graph.predicate_objects(shape):
                if key == SH.description:
                    descriptions.add(f"{source}: {value}")
                if key == SH.datatype:
                    datatypes.add(str(value))
                elif key == SH["or"]:
                    for branch in shapes.items(value):
                        datatypes.update(str(item) for item in shapes.objects(branch, SH.datatype))
                # The shape tab shows targets. Here only show constraints on this field.
                name = key.n3(shapes.namespace_manager)
                if str(key).startswith(str(SH)) and key not in ANNOTATIONS and key not in (SH.path, SH.deactivated):
                    if not str(key).startswith(str(SH) + "target"):
                        rules.add((source, name, display_rule_value(shapes, value)))
    return sorted(rules), datatypes, sorted(descriptions)


def field_usage(term, owner, entity, active, links, columns):
    """Use approved columns and converter links to return a usage label, reason and optional JSON fragment for this binding."""
    fields = active.profile["fields"]
    column = columns.get((owner, term))
    if column:
        entry = {column: fields[column]}
        return f"Form field: {column}", "", json.dumps(entry, indent=2)
    if owner == HDS.Incident and term in links:
        return "Used in RDF", "Assigned during conversion.", None
    if not entity:
        return "Unsupported", "This class is outside the report structure.", None
    if term in links or (term, RDF.type, OWL.ObjectProperty) in active.graph:
        return "Unsupported", "This relation targets a resource.", None
    try:
        field_schema(active.graph, active.shapes, active.shared_shapes, term, owner)
    except (ValueError, TypeError, ArithmeticError) as exc:
        return "Unsupported", str(exc), None
    # Propose a new CSV key without approving it. Include the owner because classes can share properties.
    local_name = re.split(r"[/#:]", str(term))[-1]
    column = f"{entity.lower()}_{local_name}"
    while column in fields:
        column += "_field"
    entry = {column: {"entity": entity, "term": str(term)}}
    return "Available to add", "", json.dumps(entry, indent=2)


def browser_rows(active, view):
    """Return rows for the selected tab, using the same snapshot that drives report capture."""
    shapes = active.shapes
    model = active.graph
    # The same property can appear in both source files; keep both labels for the details panel.
    sources = {"Shared HDS CDM": active.cdm, "SafeLine extension": active.extension}
    shape_sources = {"Local SafeLine SHACL": active.local_shapes, "Shared HDS SHACL": active.shared_shapes}

    if view == "shapes":
        return shape_groups(shape_sources)

    # Some shared classes are imported: they occur as targets or domains even
    # when this vocabulary has no separate class declaration for them.
    classes = set(model.subjects(RDF.type, OWL.Class)) | set(model.subjects(RDF.type, RDFS.Class))
    classes.update(shapes.objects(None, SH.targetClass))
    classes.update(shapes.objects(None, SH["class"]))
    classes.update(model.objects(None, RDFS.subClassOf))
    classes.update(model.objects(None, RDFS.domain))
    # Object links and the incident classification are written by the converter.
    links = set(ENTITY_LINKS.values())
    links.add(HDS.incidentDomain)
    properties = set(model.subjects(RDFS.domain)) | set(model.subjects(RDFS.range))
    for kind in (RDF.Property, OWL.DatatypeProperty, OWL.ObjectProperty, OWL.AnnotationProperty):
        properties.update(model.subjects(RDF.type, kind))
    # Imported properties sometimes appear only in a SHACL path, without their own OWL declaration.
    properties.update(shapes.objects(None, SH.path))
    if view == "concepts":
        return concept_groups(model, sources, classes, properties)

    # The generated schema already records both RDF identifiers for each approved column.
    columns = {}
    for column, field in active.schema["properties"].items():
        if "x-rdf-property" in field:
            pair = (URIRef(field["x-rdf-class"]), URIRef(field["x-rdf-property"]))
            columns[pair] = column
    entity_names = {}
    for name, owner in REPORT_CLASSES.items():
        entity_names[owner] = name
    by_class = {}
    if view == "classes":
        for term in sorted(classes):
            if isinstance(term, URIRef):
                row = describe_term(term, sources)
                if not row["origins"]:
                    for name, graph in shape_sources.items():
                        if (None, None, term) in graph:
                            row["origins"].append(name)
                    row["label"] = model.namespace_manager.normalizeUri(term)
                row["entity"] = entity_names.get(term)
                row["usage"] = "Report entity" if row["entity"] else "Vocabulary only"
                row["members"] = []
                by_class[term] = row

    property_rows = []
    for term in sorted(properties):
        if not isinstance(term, URIRef):
            continue
        row = describe_term(term, sources)
        # Domain describes the owner of the property; range describes the datatype or linked class.
        domains = set(model.objects(term, RDFS.domain))
        ranges = set(model.objects(term, RDFS.range))
        owners = set(domains)
        for _, targets in property_shape_targets(shapes, term):
            owners.update(targets)
        for owner, predicate in columns:
            if predicate == term:
                owners.add(owner)
        if term in links:
            owners.add(HDS.Incident)
        # Use a separate card for each owner. A label approved on an incident can
        # still be available to add on a location. Keep unscoped properties visible too.
        for owner in sorted(owners) or [None]:
            entity = entity_names.get(owner)
            status, reason, fragment = field_usage(term, owner, entity, active, links, columns)
            rules, datatypes, descriptions = property_rules(term, owner, shapes, shape_sources)
            for value in ranges:
                if str(value).startswith(str(XSD)) or (value, RDF.type, RDFS.Datatype) in model:
                    datatypes.add(str(value))
            owner_name = model.namespace_manager.normalizeUri(owner) if owner else "No class target"
            scoped = dict(row, owner=owner_name, owner_iri=str(owner or ""), status=status, reason=reason,
                          fragment=fragment, entity=entity, rules=rules, domains=sorted(map(str, domains)),
                          ranges=sorted(map(str, ranges)), datatypes=sorted(datatypes),
                          definitions=row["definitions"] + descriptions)
            if not scoped["origins"]:
                scoped["origins"] = []
                for name, shape_graph in shape_sources.items():
                    if (None, SH.path, term) in shape_graph:
                        scoped["origins"].append(name)
                scoped["label"] = model.namespace_manager.normalizeUri(term)
            scoped["usage"] = "Form field" if (owner, term) in columns else status
            property_rows.append(scoped)
            if owner in by_class:
                by_class[owner]["members"].append(scoped)

    if view == "classes":
        return list(by_class.values())
    return property_rows


def concept_groups(model, sources, classes, properties):
    """Return concept schemes with member rows and links to the known classes, properties and other concepts."""
    schemes = set(model.subjects(RDF.type, SKOS.ConceptScheme))
    schemes.update(model.objects(None, SKOS.inScheme))
    schemes.update(model.objects(None, SKOS.topConceptOf))
    schemes.update(model.subjects(SKOS.hasTopConcept))
    groups = {}
    for scheme in sorted(schemes):
        row = describe_term(scheme, sources)
        row.update(usage="Concept scheme", members=[])
        groups[scheme] = row
    ungrouped = []
    concepts = set(model.subjects(RDF.type, SKOS.Concept))
    concepts.update(model.subjects(SKOS.inScheme))
    concepts.update(model.subjects(SKOS.topConceptOf))
    concepts.update(model.objects(None, SKOS.hasTopConcept))
    def relations(term):
        """Return labelled incoming and outgoing links for a concept or scheme, including the browser view for known targets."""
        # Direction matters, e.g. a class points to a concept via schema:location.
        statements = set()
        for predicate, value in model.predicate_objects(term):
            if predicate != RDF.type and isinstance(value, URIRef):
                statements.add(("Outgoing", predicate, value))
        for subject, predicate in model.subject_predicates(term):
            if isinstance(subject, URIRef):
                statements.add(("Incoming", predicate, subject))
        rows = []
        for direction, predicate, target in sorted(statements):
            destination = None
            if target in concepts or target in schemes:
                destination = "concepts"
            elif target in classes:
                destination = "classes"
            elif target in properties:
                destination = "properties"
            rows.append((direction, predicate.n3(model.namespace_manager), target.n3(model.namespace_manager),
                         str(target), destination))
        return rows

    for scheme, group in groups.items():
        group["relations"] = relations(scheme)
    for concept in sorted(concepts):
        row = describe_term(concept, sources)
        row["usage"] = "Used in RDF" if concept == HDS.sexualViolence else "Vocabulary only"
        row["relations"] = relations(concept)
        # SKOS can state top-concept membership in either direction. A concept may belong to more than one scheme.
        top = set(model.subjects(SKOS.hasTopConcept, concept)) | set(model.objects(concept, SKOS.topConceptOf))
        membership = top | set(model.objects(concept, SKOS.inScheme))
        for scheme in sorted(membership):
            groups[scheme]["members"].append(dict(row, top=scheme in top))
        if not membership:
            ungrouped.append(row)
    result = list(groups.values())
    if ungrouped:
        result.append(dict(label="Concepts without a scheme", iri="", origins=[], members=ungrouped, usage=""))
    return result


def shape_groups(sources):
    """Group SHACL rules by source and return expandable rows for each named or standalone shape."""
    groups = []
    for source, graph in sources.items():
        shapes = set(graph.subjects(RDF.type, SH.NodeShape)) | set(graph.subjects(RDF.type, SH.PropertyShape))
        # A shape can be identified by its target or path even without an explicit rdf:type declaration.
        for target in (SH.targetClass, SH.targetNode, SH.targetSubjectsOf, SH.targetObjectsOf, SH.target, SH.path):
            shapes.update(graph.subjects(target))
        rows = []
        for shape in sorted(shapes):
            # Inline property shapes are shown inside their parent node shape.
            if isinstance(shape, BNode) and (None, SH.property, shape) in graph:
                continue
            rules = []
            for key, value in graph.predicate_objects(shape):
                if key != RDF.type:
                    rules.append((key.n3(graph.namespace_manager), display_rule_value(graph, value)))
            label = graph.namespace_manager.normalizeUri(shape) if isinstance(shape, URIRef) else "Anonymous shape"
            rows.append(dict(label=label, iri=str(shape), origins=[source], usage="Validation", rules=sorted(rules)))
        if rows:
            groups.append(dict(label=source, iri="", origins=[source], usage="Validation", members=rows))
    return groups


def browse_results(rows, query, origin, usage):
    """Filter rows by search text, source and usage; return matching groups with their matching members."""
    def matches(row, search):
        """Return whether a text match also passes the selected source and usage filters."""
        if origin and origin not in row["origins"]:
            return False
        if usage and usage != row["usage"]:
            return False
        return search

    def contains(row):
        """Search the visible term details for the normalized query and return whether any field matches."""
        for key in ("label", "iri", "name", "definitions", "status", "relations", "rules", "entity", "owner", "owner_iri"):
            if query in str(row.get(key, "")).casefold():
                return True
        return False

    # casefold lets searches match labels regardless of letter case. Retain the parent of any matching child.
    query = query.strip().casefold()
    result = []
    for row in rows:
        found = contains(row)
        group_name_matches = query in (row["label"] + " " + row["iri"]).casefold()
        if "members" not in row:
            if matches(row, found):
                result.append(row)
            continue
        members = []
        for member in row["members"]:
            if matches(member, group_name_matches or contains(member)):
                members.append(member)
        if members or matches(row, found):
            result.append(dict(row, members=members))
    return result
