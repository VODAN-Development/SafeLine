import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from jsonschema import Draft202012Validator
from rdflib import Literal, URIRef, XSD
from csv_reports_to_rdf import validated_graph
from hds_mapping import HDS, ROOT
from input_schema import current_input_schema
from schema import CSV_HEADERS, validate_and_transform


class InputSchemaTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.model = root / "model.ttl"
        self.model.write_bytes((ROOT / "ontology/hds-provisional.ttl").read_bytes())
        self.shapes = root / "shared.ttl"
        self.shapes.write_text("")
        self.csv = root / "input.csv"
        env = patch.dict(os.environ, HDS_MODEL_SOURCE=str(self.model),
                         HDS_SHARED_SHAPES=str(self.shapes), SAFELINE_DIRECT_MAPPING="")
        env.start()
        self.addCleanup(env.stop)

    def test_schema_matches_static_form_and_is_deterministic(self):
        schema = current_input_schema()
        Draft202012Validator.check_schema(schema)
        self.assertEqual(list(schema["properties"]), CSV_HEADERS)
        self.assertEqual(json.dumps(schema), json.dumps(current_input_schema()))
        self.assertEqual(schema["properties"]["incident_date"]["format"], "date")
        self.assertEqual(schema["properties"]["victim_age"]["maximum"], 130)

    def test_added_property_and_updated_datatype_reach_schema_and_rdf(self):
        text = self.model.read_text()
        self.model.write_text(text.replace("hds:town a owl:DatatypeProperty ; rdfs:domain hds:Location ; rdfs:range xsd:string",
                                           "hds:town a owl:DatatypeProperty ; rdfs:domain hds:Location ; rdfs:range xsd:integer")
                              + '\nhds:weight a owl:DatatypeProperty ; rdfs:domain hds:Incident ; rdfs:range xsd:float ; rdfs:label "Weight" .')
        schema = current_input_schema()
        self.assertEqual(schema["properties"]["town"]["type"], "integer")
        key = str(HDS.weight)
        self.assertEqual(schema["properties"][key]["title"], "Weight")
        self.csv.write_text(f"incident_id,town,{key}\nTEST,42,1.5\n")
        graph = validated_graph(self.csv)
        self.assertIn((None, HDS.town, Literal(42)), graph)
        self.assertIn((None, HDS.weight, Literal("1.5", datatype=XSD.float)), graph)

    def test_shared_constraints_change_form_and_release(self):
        self.shapes.write_text("""
            @prefix sh: <http://www.w3.org/ns/shacl#> .
            @prefix hds: <urn:safeline:provisional:hds:> .
            <urn:rule> sh:targetClass hds:Victim ;
                sh:property [ sh:path hds:age ; sh:minCount 1 ; sh:maxInclusive 90 ] ;
                sh:property [ sh:path hds:gender ; sh:in ("Unknown" "Female") ] .
        """)
        schema = current_input_schema()
        self.assertIn("victim_age", schema["required"])
        self.assertEqual(schema["properties"]["victim_age"]["maximum"], 90)
        self.assertEqual(schema["properties"]["victim_gender"]["enum"], ["Female", "Unknown"])
        _, errors = validate_and_transform({"incident_date": "2026-01-01", "victim_age": "91"})
        self.assertTrue(errors)
        self.csv.write_text("incident_id,victim_age\nTEST,91\n")
        with self.assertRaisesRegex(ValueError, "shared HDS"):
            validated_graph(self.csv)
        self.csv.write_text("incident_id,victim_age\nTEST,90\n")
        validated_graph(self.csv)

    def test_new_datetime_property_reaches_rdf(self):
        with self.model.open("a") as output:
            output.write("\nhds:logged a owl:DatatypeProperty ; rdfs:domain hds:Incident ; rdfs:range xsd:dateTime .")
        key = str(HDS.logged)
        self.assertEqual(current_input_schema()["properties"][key]["format"], "date-time")
        self.csv.write_text(f"incident_id,{key}\nTEST,2026-11-26T10:30:00Z\n")
        value, = validated_graph(self.csv).objects(None, HDS.logged)
        self.assertEqual(value.datatype, XSD.dateTime)

    def test_unsupported_cardinality_blocks_generation(self):
        self.shapes.write_text("""
            @prefix sh: <http://www.w3.org/ns/shacl#> .
            @prefix hds: <urn:safeline:provisional:hds:> .
            <urn:rule> sh:targetClass hds:Victim ; sh:path hds:age ; sh:minCount 2 .
        """)
        with self.assertRaisesRegex(ValueError, "multiple values"):
            current_input_schema()
