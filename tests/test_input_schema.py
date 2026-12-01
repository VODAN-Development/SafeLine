import csv
from io import BytesIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.response import addinfourl

from jsonschema import Draft202012Validator
from rdflib import Graph, Literal, OWL, RDF, RDFS, URIRef, XSD
import app as web
from csv_reports_to_rdf import validated_graph
from hds_mapping import SAFELINE, HDS, ROOT
from input_schema import current_input_schema
from html.parser import HTMLParser
from werkzeug.datastructures import MultiDict
from schema import validate_and_transform


class RenderedForm(HTMLParser):
    def __init__(self, response):
        super().__init__()
        self.fields = {}
        self.feed(response.get_data(as_text=True))

    def handle_starttag(self, tag, attributes):
        attributes = dict(attributes)
        if tag == "form":
            self.action = attributes["action"]
        if tag in ("input", "select", "textarea"):
            self.fields[attributes["name"]] = (tag, attributes)


class InputSchemaTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.model = root / "model.ttl"
        self.model.write_bytes((ROOT / "ontology/hds-cdm.ttl").read_bytes())
        self.extension = root / "extension.ttl"
        self.extension.write_bytes((ROOT / "ontology/safeline-extension.ttl").read_bytes())
        self.shapes = root / "shared.ttl"
        self.shapes.write_text("")
        self.csv = root / "input.csv"
        self.mapping = root / "mapping.json"
        self.mapping.write_bytes((ROOT / "config/direct-hds.json").read_bytes())
        self.enterContext(patch.dict(os.environ, HDS_MODEL_SOURCE=str(self.model), SAFELINE_EXTENSION=str(self.extension),
                                     HDS_SHARED_SHAPES=str(self.shapes), SAFELINE_DIRECT_MAPPING=str(self.mapping)))

    def approve_property(self, predicate, owner):
        settings = json.loads(self.mapping.read_text(encoding="utf-8"))
        settings["fields"][str(predicate)] = {"term": str(predicate), "entity": owner}
        self.mapping.write_text(json.dumps(settings))

    def test_rendered_controls_match_the_generated_schema(self):
        schema = current_input_schema()
        Draft202012Validator.check_schema(schema)
        with patch.dict(web.app.config, SECRET_KEY="test"):
            client = web.app.test_client()
            with client.session_transaction() as session:
                session["role"] = "reporter"
            form = RenderedForm(client.get("/form"))
        self.assertEqual(set(form.fields), set(schema["properties"]))
        self.assertEqual(form.fields["short_desc"][0], "textarea")
        self.assertEqual(form.fields["violence_type"][0], "select")
        self.assertEqual(form.fields["victim_age"][1]["max"], "130")
        self.assertEqual(form.fields["num_victims"][1]["value"], "1")
        self.assertEqual(form.fields["incident_date"][1]["type"], "date")
        self.assertIn("required", form.fields["incident_date"][1])
        self.assertEqual(json.dumps(schema), json.dumps(current_input_schema()))
        self.assertEqual(schema["properties"]["incident_date"]["format"], "date")
        self.assertEqual(schema["properties"]["victim_age"]["maximum"], 130)

    def test_added_property_and_updated_datatype_reach_schema_and_rdf(self):
        model = Graph().parse(self.model)
        extension = Graph().parse(self.extension)
        extension.set((SAFELINE.town, RDFS.range, XSD.integer))
        extension.serialize(self.extension, format="turtle")
        model.add((HDS.weight, RDF.type, OWL.DatatypeProperty))
        model.add((HDS.weight, RDFS.domain, HDS.Incident))
        model.add((HDS.weight, RDFS.range, XSD.float))
        model.add((HDS.weight, RDFS.label, Literal("Weight")))
        model.serialize(self.model, format="turtle")
        self.approve_property(HDS.weight, "Incident")
        schema = current_input_schema()
        self.assertEqual(schema["properties"]["town"]["type"], "integer")
        key = str(HDS.weight)
        self.assertEqual(schema["properties"][key]["title"], "Weight")
        self.csv.write_text(f"incident_id,town,{key}\nTEST,42,1.5\n")
        graph = validated_graph(self.csv)
        self.assertIn((None, SAFELINE.town, Literal(42)), graph)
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
        with self.assertRaisesRegex(ValueError, "required declaration"):
            validated_graph(self.csv)
        self.model.write_text(original + extension.replace("domain hds:Incident", "domain hds:Other"))
        with self.assertRaisesRegex(ValueError, "Incompatible direct HDS domain"):
            validated_graph(self.csv)

    def test_remote_removal_preserves_the_last_approved_property(self):
        url = "https://example.invalid/model.ttl"
        previous = self.model.read_bytes()
        declaration = b"\nhds:rating a owl:DatatypeProperty ; rdfs:domain hds:Incident ; rdfs:range xsd:integer ."
        self.approve_property(HDS.rating, "Incident")
        self.csv.write_text(f"incident_id,{HDS.rating}\nTEST,7\n")
        with patch.dict(os.environ, HDS_MODEL_CACHE_DIR=str(self.model.parent / "cache")):
            for model in (previous + declaration, previous):
                response = addinfourl(BytesIO(model), {}, url)
                with patch("hds_model.urlopen", return_value=response):
                    release = validated_graph(self.csv, url)
                    self.assertIn((None, HDS.rating, Literal(7)), release)

    def test_boolean_form_csv_and_rdf_round_trip(self):
        model = Graph().parse(self.extension)
        model.set((SAFELINE.camp, RDFS.range, XSD.boolean))
        model.serialize(self.extension, format="turtle")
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
            self.assertIn((location, SAFELINE.camp, Literal(spelling, datatype=XSD.boolean)), release)
        for spelling, expected in [("True", True), ("False", False), ("1", True), ("0", False)]:
            with self.subTest(spelling=spelling):
                self.csv.write_text(f"incident_id,camp\nTEST,{spelling}\n")
                self.assertIn((None, SAFELINE.camp, Literal(expected)), validated_graph(self.csv))
        self.csv.write_text("incident_id,camp\nTEST,invalid\n")
        with self.assertRaisesRegex(ValueError, "boolean"):
            validated_graph(self.csv)

    def test_shared_constraints_change_form_and_release(self):
        self.shapes.write_text("""
            @prefix sh: <http://www.w3.org/ns/shacl#> .
            @prefix hds: <urn:safeline:provisional:hds:> .
            @prefix safeline: <urn:safeline:extension:> .
            <urn:rule> sh:targetClass safeline:Victim ;
                sh:property [ sh:path safeline:age ; sh:minCount 1 ; sh:maxInclusive 90 ] ;
                sh:property [ sh:path safeline:gender ; sh:in ("Unknown" "Female") ] .
        """)
        schema = current_input_schema()
        self.assertIn("victim_age", schema["required"])
        self.assertEqual(schema["properties"]["victim_age"]["maximum"], 90)
        self.assertEqual(schema["properties"]["victim_gender"]["enum"], ["Female", "Unknown"])
        data = MultiDict({"incident_date": "2026-01-01", "victim_age": "91"})
        _, errors = validate_and_transform(data, schema)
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
        for text in ("2026-11-26T10:30Z", "20261126T10:30:00Z"):
            with self.subTest(timestamp=text):
                self.csv.write_text(f"incident_id,{key}\nTEST,{text}\n")
                with self.assertRaisesRegex(ValueError, "RFC 3339"):
                    validated_graph(self.csv)
        self.csv.write_text(f"incident_id,{key}\nTEST,2026-11-26t10:30:00.123456789z\n")
        value, = validated_graph(self.csv).objects(None, HDS.logged)
        self.assertEqual(str(value), "2026-11-26T10:30:00.123456789Z")

    def test_new_required_field_reaches_html_csv_and_rdf(self):
        key = str(HDS.score)
        with self.model.open("a", encoding="utf-8") as model:
            model.write("\nhds:score a owl:DatatypeProperty ; rdfs:domain hds:Incident ; rdfs:range xsd:integer .")
        with patch.object(web, "CSV_FILE", str(self.csv)), patch.dict(web.app.config, SECRET_KEY="test"):
            client = web.app.test_client()
            with client.session_transaction() as session:
                session["role"] = "reporter"
            old = RenderedForm(client.get("/form"))
            self.assertNotIn(key, old.fields)
            self.approve_property(HDS.score, "Incident")
            self.shapes.write_text("""
                @prefix sh: <http://www.w3.org/ns/shacl#> .
                @prefix hds: <urn:safeline:provisional:hds:> .
                <urn:rule> sh:targetClass hds:Incident ; sh:path hds:score ;
                    sh:minCount 1 ; sh:minInclusive 0 ; sh:maxInclusive 10 .
            """)
            form = RenderedForm(client.get("/form"))
            control = form.fields[key][1]
            self.assertIn("required", control)
            self.assertEqual((control["type"], control["min"], control["max"]), ("number", "0", "10"))
            data = {"incident_id": "TEST", "incident_date": "2026-01-01"}
            self.assertEqual(client.post(old.action, data=data).status_code, 409)
            self.assertEqual(client.post(form.action, data=data).status_code, 400)
            data[key] = "11"
            self.assertEqual(client.post(form.action, data=data).status_code, 400)
            self.assertFalse(self.csv.exists())
            data[key] = "0"
            self.assertEqual(client.post(form.action, data=data).status_code, 200)
        with self.csv.open(newline="", encoding="utf-8") as source:
            self.assertEqual(next(csv.DictReader(source))[key], "0")
        self.assertIn((None, HDS.score, Literal(0)), validated_graph(self.csv))

    def test_unsupported_cardinality_blocks_generation(self):
        self.shapes.write_text("""
            @prefix sh: <http://www.w3.org/ns/shacl#> .
            @prefix hds: <urn:safeline:provisional:hds:> .
            @prefix safeline: <urn:safeline:extension:> .
            <urn:rule> sh:targetClass safeline:Victim ; sh:path safeline:age ; sh:minCount 2 .
        """)
        with self.assertRaisesRegex(ValueError, "multiple values"):
            current_input_schema()
