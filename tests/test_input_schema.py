import csv
from io import BytesIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from jsonschema import Draft202012Validator
from rdflib import Literal, URIRef, XSD
import app as web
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

    def approve_property(self, predicate, owner):
        path = self.csv.with_suffix(".json")
        settings = json.loads((ROOT / "config/direct-hds.json").read_text())
        settings["additionalProperties"] = {str(predicate): owner}
        path.write_text(json.dumps(settings))
        selection = patch.dict(os.environ, SAFELINE_DIRECT_MAPPING=str(path))
        selection.start()
        self.addCleanup(selection.stop)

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
        self.assertNotIn(str(HDS.weight), current_input_schema()["properties"])
        self.approve_property(HDS.weight, "Incident")
        schema = current_input_schema()
        self.assertEqual(schema["properties"]["town"]["type"], "integer")
        key = str(HDS.weight)
        self.assertEqual(schema["properties"][key]["title"], "Weight")
        self.csv.write_text(f"incident_id,town,{key}\nTEST,42,1.5\n")
        graph = validated_graph(self.csv)
        self.assertIn((None, HDS.town, Literal(42)), graph)
        self.assertIn((None, HDS.weight, Literal("1.5", datatype=XSD.float)), graph)

    def test_extra_property_requires_approval_and_a_current_declaration(self):
        original = self.model.read_text()
        extension = "\nhds:privateScore a owl:DatatypeProperty ; rdfs:domain hds:Incident ; rdfs:range xsd:integer ."
        self.model.write_text(original + extension)
        key = str(HDS.privateScore)
        self.csv.write_text(f"incident_id,{key}\nTEST,7\n")
        self.assertNotIn(key, current_input_schema()["properties"])
        with self.assertRaisesRegex(ValueError, "unapproved CSV column"):
            validated_graph(self.csv)

        self.approve_property(HDS.privateScore, "Incident")
        self.assertIn((None, HDS.privateScore, Literal(7)), validated_graph(self.csv))
        self.model.write_text(original)
        with self.assertRaisesRegex(ValueError, "approved data property"):
            validated_graph(self.csv)
        self.model.write_text(original + extension.replace("domain hds:Incident", "domain hds:Victim"))
        with self.assertRaisesRegex(ValueError, "different domain"):
            validated_graph(self.csv)

    def test_remote_removal_preserves_the_last_approved_property(self):
        url = "https://example.invalid/model.ttl"
        previous = self.model.read_bytes()
        declaration = b"\nhds:rating a owl:DatatypeProperty ; rdfs:domain hds:Incident ; rdfs:range xsd:integer ."
        self.approve_property(HDS.rating, "Incident")
        self.csv.write_text(f"incident_id,{HDS.rating}\nTEST,7\n")
        with patch.dict(os.environ, HDS_MODEL_CACHE_DIR=str(self.model.parent / "cache")):
            for model in (previous + declaration, previous):
                response = BytesIO(model)
                response.geturl = lambda: url
                with patch("hds_model.urlopen", return_value=response):
                    release = validated_graph(self.csv, url)
                    self.assertIn((None, HDS.rating, Literal(7)), release)

    def test_boolean_form_csv_and_rdf_round_trip(self):
        original = self.model.read_text()
        self.model.write_text(original.replace(
            "hds:camp a owl:DatatypeProperty ; rdfs:domain hds:Location ; rdfs:range xsd:string",
            "hds:camp a owl:DatatypeProperty ; rdfs:domain hds:Location ; rdfs:range xsd:boolean"))
        with patch.object(web, "CSV_FILE", str(self.csv)), patch.dict(web.app.config, SECRET_KEY="test"):
            client = web.app.test_client()
            with client.session_transaction() as session:
                session["role"] = "reporter"
            for spelling in ("true", "false"):
                response = client.post("/submit", data={"incident_id": spelling, "incident_date": "2026-01-01",
                                                        "camp": spelling})
                self.assertEqual(response.status_code, 200)
            with self.csv.open(newline="", encoding="utf-8") as source:
                self.assertEqual([row["camp"] for row in csv.DictReader(source)], ["true", "false"])
        release = validated_graph(self.csv)
        for spelling in ("true", "false"):
            location = URIRef("http://fieldlab2.org/data/location_" + spelling)
            self.assertIn((location, HDS.camp, Literal(spelling, datatype=XSD.boolean)), release)
        for spelling in ("True", "False", "1", "0", "invalid"):
            self.csv.write_text(f"incident_id,camp\nTEST,{spelling}\n")
            if spelling == "invalid":
                with self.assertRaisesRegex(ValueError, "boolean"):
                    validated_graph(self.csv)
            else:
                expected = spelling in ("True", "1")
                self.assertIn((None, HDS.camp, Literal(expected)), validated_graph(self.csv))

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
        self.approve_property(HDS.logged, "Incident")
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
