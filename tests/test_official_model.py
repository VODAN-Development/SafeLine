"""Official vocabulary, class-specific bindings and browser navigation."""
import json
import os
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.response import addinfourl
from zipfile import ZipFile

from pyshacl import validate
from rdflib import Dataset, DCTERMS, Graph, Literal, RDF, RDFS, SKOS, URIRef, XSD
from rdflib.compare import isomorphic

from csv_reports_to_rdf import ReleaseValidationError, validated_graph
from hds_mapping import HDS, ROOT, SCHEMA
from hds_model import DEFAULT_MODEL, OFFICIAL_SOURCE, load_active_model
from ontology_browser import browse_results, browser_rows


class OfficialCdmTest(unittest.TestCase):
    def setUp(self):
        """Select the bundled official pair and isolate files created by the test."""
        self.enterContext(patch("hds_model._active", None))
        self.temp = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, HDS_MODEL_SOURCE=str(DEFAULT_MODEL), SAFELINE_EXTENSION="",
                                     HDS_SHARED_SHAPES="", HDS_MODEL_REFRESH_SECONDS="0", SAFELINE_DIRECT_MAPPING=""))

    def test_class_level_location_links_and_instance_validation(self):
        """Check the official distinction between class annotations and location links on actual instances."""
        model = Graph().parse(DEFAULT_MODEL)
        shapes = Graph().parse(DEFAULT_MODEL.with_name("hds-cdm-shapes.ttl"))
        self.assertIn((HDS.Camp, SCHEMA.location, HDS.humanitarian), model)
        camp, place = URIRef("urn:test:camp"), URIRef("urn:test:place")
        model.add((camp, RDF.type, HDS.Camp))
        model.add((place, RDF.type, DCTERMS.Location))
        model.add((camp, SCHEMA.location, place))
        # The first pySHACL return value is the conforms flag; the rest describes any violations.
        self.assertTrue(validate(model, shacl_graph=shapes)[0])
        model.add((camp, SCHEMA.location, HDS.humanitarian))
        self.assertFalse(validate(model, shacl_graph=shapes)[0])

    def test_bundled_candidate_round_trip_and_separate_model_selection(self):
        """Copy a candidate field from the browser, convert it, then check pairing of a custom CDM and shapes."""
        active = load_active_model()
        self.assertEqual(len(active.schema["properties"]), 24)
        result = browse_results(browser_rows(active, "classes"), "casualties", "Shared HDS CDM", "Available to add")
        self.assertEqual([row["iri"] for row in result], [str(HDS.Incident)])
        field, = result[0]["members"]
        entry = json.loads(field["fragment"])
        profile = json.loads((ROOT / "config/direct-hds.json").read_text(encoding="utf-8"))
        self.assertNotIn(str(HDS.casualties), profile["fields"])
        column, = entry
        profile["fields"].update(entry)
        mapping = self.temp / "profile.json"
        mapping.write_text(json.dumps(profile), encoding="utf-8")
        os.environ["SAFELINE_DIRECT_MAPPING"] = str(mapping)
        report = self.temp / "release.csv"
        report.write_text(f"incident_id,{column},violence_type\nTEST,2,Rape\n", encoding="utf-8")
        graph = validated_graph(report)
        self.assertIn((None, HDS.casualties, Literal(2, datatype=XSD.integer)), graph)
        self.assertNotIn((HDS.sexualViolence, RDF.type, SKOS.Concept), graph)

        # A different CDM never silently acquires this map's shapes.
        other = self.temp / "other.ttl"
        other.write_bytes(DEFAULT_MODEL.read_bytes())
        os.environ["SAFELINE_DIRECT_MAPPING"] = ""
        os.environ["HDS_MODEL_SOURCE"] = str(other)
        with self.assertRaises(FileNotFoundError):
            load_active_model()
        other.with_name("hds-cdm-shapes.ttl").write_bytes(DEFAULT_MODEL.with_name("hds-cdm-shapes.ttl").read_bytes())
        self.assertTrue(load_active_model().shared_shapes)

    def test_new_skos_membership_relationships_and_shape_source_filters(self):
        """Add a concept and inspect membership, directed links and source-filtered constraints."""
        model = Graph().parse(DEFAULT_MODEL)
        scheme, child = URIRef("urn:custom:scheme"), URIRef("urn:custom:child")
        model.add((scheme, SKOS.hasTopConcept, child))
        model.add((child, SKOS.broader, HDS.migration))
        model.add((child, RDF.type, SKOS.Concept))
        model.add((child, SKOS.inScheme, HDS.incidentDomainScheme))
        model.add((child, SKOS.prefLabel, Literal("Example child", lang="en")))
        other = self.temp / "custom.ttl"
        model.serialize(other, format="turtle")
        os.environ["HDS_MODEL_SOURCE"] = str(other)
        other.with_name("hds-cdm-shapes.ttl").write_bytes(DEFAULT_MODEL.with_name("hds-cdm-shapes.ttl").read_bytes())
        active = load_active_model()
        matches = browse_results(browser_rows(active, "concepts"), "Example child", "Shared HDS CDM", "Vocabulary only")
        group = next(row for row in matches if row["iri"] == str(scheme))
        self.assertEqual(group["iri"], str(scheme))
        member, = group["members"]
        self.assertTrue(member["top"])
        self.assertTrue(any(r[1] == "skos:broader" and r[3] == str(HDS.migration) for r in member["relations"]))
        groups = browse_results(browser_rows(active, "shapes"), "minCount", "Shared HDS SHACL", "Validation")
        self.assertEqual([g["label"] for g in groups], ["Shared HDS SHACL"])
        self.assertTrue(groups[0]["members"])

    def test_usage_and_fragments_belong_to_each_class_property_pair(self):
        """Approve the same property on two classes independently and reject duplicate bindings on one class."""
        def label_rows():
            """Index the browser entries for rdfs:label by owning class to check independent usage."""
            return {row["owner_iri"]: row for row in browser_rows(load_active_model(), "properties")
                    if row["iri"] == str(RDFS.label)}

        rows = label_rows()
        incident = rows[str(HDS.Incident)]
        location = rows[str(DCTERMS.Location)]
        self.assertEqual(incident["status"], "Available to add")
        self.assertEqual(location["status"], "Available to add")
        self.assertIsNone(rows[str(HDS.Report)]["fragment"])
        self.assertEqual(set(incident["datatypes"]), {str(XSD.string), str(RDF.langString)})
        config = json.loads((ROOT / "config/direct-hds.json").read_text(encoding="utf-8"))
        path = self.temp / "profile.json"
        incident_entry = json.loads(incident["fragment"])
        location_entry = json.loads(location["fragment"])
        config["fields"].update(incident_entry)
        path.write_text(json.dumps(config), encoding="utf-8")
        os.environ["SAFELINE_DIRECT_MAPPING"] = str(path)
        rows = label_rows()
        self.assertEqual(rows[str(HDS.Incident)]["status"], "Form field: incident_label")
        self.assertEqual(rows[str(DCTERMS.Location)]["status"], "Available to add")
        self.assertEqual(rows[str(HDS.Report)]["status"], "Unsupported")
        config["fields"].update(location_entry)
        path.write_text(json.dumps(config), encoding="utf-8")
        csv = self.temp / "report.csv"
        csv.write_text("incident_id,incident_label,location_label\nX,Incident X,Town X\n", encoding="utf-8")
        graph = validated_graph(csv)
        self.assertIn((graph.value(predicate=RDF.type, object=HDS.Incident), RDFS.label, Literal("Incident X")), graph)
        self.assertIn((graph.value(predicate=RDF.type, object=DCTERMS.Location), RDFS.label, Literal("Town X")), graph)
        config["fields"]["second_location_label"] = location_entry["location_label"]
        path.write_text(json.dumps(config), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            load_active_model()

    def test_shared_validation_and_release_are_identical_for_all_source_modes(self):
        """Compare releases and SHACL rejection across local, downloaded, cached and fallback model pairs."""
        # Keep the new constraint in SHACL alone. This also detects a cache that kept only the CDM.
        shapes = DEFAULT_MODEL.with_name("hds-cdm-shapes.ttl").read_bytes() + b"""
            shapes:Limit sh:targetClass hds:Incident ;
                sh:property [ sh:path hds:victimCount ; sh:maxInclusive 2 ] .
        """
        model = self.temp / "hds-cdm.ttl"
        model.write_bytes(DEFAULT_MODEL.read_bytes())
        model.with_name("hds-cdm-shapes.ttl").write_bytes(shapes)
        os.environ["HDS_MODEL_FALLBACK"] = str(model)
        os.environ["HDS_MODEL_CACHE_DIR"] = str(self.temp / "cache")
        os.environ["HDS_MODEL_REFRESH_SECONDS"] = "0"

        def archive(shape_bytes):
            """Package the fixture CDM and supplied shapes as a GitHub-style ZIP with a known commit ID."""
            buffer = BytesIO()
            prefix = "HDS-Centralized-Common-Data-Model-main/"
            with ZipFile(buffer, "w") as bundle:
                bundle.writestr(prefix + model.name, model.read_bytes())
                bundle.writestr(prefix + "hds-cdm-shapes.ttl", shape_bytes)
                bundle.comment = b"1234567890abcdef1234567890abcdef12345678"
            return buffer.getvalue()

        csv = self.temp / "release.csv"
        reference = Graph().parse(ROOT / "tests/fixtures/expected-release.ttl")
        fixture = (ROOT / "tests/fixtures/direct-release.csv").read_bytes()
        for mode in ("local", "cold fallback", "online", "incompatible update", "cached"):
            with self.subTest(mode=mode):
                source = model if mode == "local" else OFFICIAL_SOURCE
                os.environ["HDS_MODEL_SOURCE"] = str(source)
                responses = TimeoutError
                if mode in ("online", "incompatible update"):
                    payload = archive(shapes if mode == "online" else b"invalid SHACL Turtle")
                    responses = [addinfourl(BytesIO(payload), {}, OFFICIAL_SOURCE) for _ in range(2)]
                with patch("hds_model.urlopen", side_effect=responses) as fetch:
                    csv.write_bytes(fixture)
                    # Graph comparison ignores statement order and generated blank-node labels.
                    graph = validated_graph(csv)
                    self.assertTrue(isomorphic(graph, reference))
                    csv.write_text("incident_id,num_victims,violence_type\nX,3,Rape\n", encoding="utf-8")
                    with self.assertRaisesRegex(ReleaseValidationError, "shared HDS SHACL"):
                        validated_graph(csv)
                    self.assertEqual(fetch.call_count, 0 if mode == "local" else 2)

    def test_shipped_sparql_reports_query_the_official_release(self):
        """Execute the aggregate and detail queries against an isolated RDF dataset."""
        release = URIRef("urn:test:reporting")
        store = Dataset()
        target = store.graph(release)
        target += validated_graph(ROOT / "tests/fixtures/direct-release.csv")
        aggregate = (ROOT / "queries/hds-incident-counts.rq").read_text(encoding="utf-8")
        self.assertEqual(list(store.query(aggregate)), [(release, Literal(1), Literal(2))])
        examples = (ROOT / "sample_queries.sparql").read_text(encoding="utf-8").split("\n\n")
        queries = [block for block in examples if "PREFIX " in block]
        self.assertEqual(len(queries), 6)
        for query in queries:
            rows = list(store.query(query))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].release, release)
            self.assertNotIn(None, rows[0])
