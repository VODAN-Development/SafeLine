import csv
from datetime import date
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from jsonschema import Draft202012Validator
from rdflib import Graph, Literal, OWL, RDF, RDFS, URIRef, XSD
import app as web
from csv_reports_to_rdf import validated_graph
from hds_mapping import SAFELINE, HDS, ROOT
from ontology_browser import browser_rows
from hds_model import load_active_model
from html.parser import HTMLParser
from werkzeug.datastructures import MultiDict
from schema import validate_and_transform


class RenderedForm(HTMLParser):
    def __init__(self, response):
        """Parse a Flask HTML response and collect its named form controls for assertions."""
        super().__init__()
        self.fields = {}
        self.details = []
        self.detail_fields = None
        # HTMLParser calls the two tag handlers below as it walks the HTML returned by Flask.
        self.feed(response.get_data(as_text=True))

    def handle_starttag(self, tag, attributes):
        """Record control names and HTML attributes, including which controls are inside a collapsible section."""
        attributes = dict(attributes)
        if tag == "details":
            self.detail_fields = []
            self.details.append((attributes, self.detail_fields))
        if tag == "form":
            self.action = attributes["action"]
        if tag in ("input", "select", "textarea"):
            self.fields[attributes["name"]] = (tag, attributes)
            if self.detail_fields is not None:
                self.detail_fields.append(attributes["name"])

    def handle_endtag(self, tag):
        """Stop collecting section fields when the HTML parser reaches the closing details tag."""
        if tag == "details":
            self.detail_fields = None


class InputSchemaTest(unittest.TestCase):
    def setUp(self):
        """Prepare editable copies of the model, profile and shapes and an authenticated reporter client."""
        self.enterContext(patch("hds_model._active", None))
        root = Path(self.enterContext(TemporaryDirectory()))
        self.model = root / "model.ttl"
        self.model.write_bytes((ROOT / "ontology/hds-cdm.ttl").read_bytes() + b"\n@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .\n")
        self.extension = root / "extension.ttl"
        self.extension.write_bytes((ROOT / "ontology/safeline-extension.ttl").read_bytes())
        self.shapes = root / "hds-cdm-shapes.ttl"
        self.shared_text = (ROOT / "ontology/hds-cdm-shapes.ttl").read_text(encoding="utf-8")
        self.shapes.write_text(self.shared_text, encoding="utf-8")
        self.csv = root / "input.csv"
        self.mapping = root / "mapping.json"
        self.mapping.write_bytes((ROOT / "config/direct-hds.json").read_bytes())
        self.enterContext(patch.dict(os.environ, HDS_MODEL_SOURCE=str(self.model), SAFELINE_EXTENSION=str(self.extension),
                                     HDS_SHARED_SHAPES="", HDS_MODEL_REFRESH_SECONDS="0", SAFELINE_DIRECT_MAPPING=str(self.mapping)))

        self.enterContext(patch.object(web, "CSV_FILE", str(self.csv)))
        self.enterContext(patch.dict(web.app.config, SECRET_KEY="test"))
        self.client = web.app.test_client()
        with self.client.session_transaction() as session:
            session["role"] = "reporter"

    def approve_property(self, predicate, owner):
        """Add the property as an approved CSV field for owner in the temporary profile."""
        settings = json.loads(self.mapping.read_text(encoding="utf-8"))
        settings["fields"][str(predicate)] = {"term": str(predicate), "entity": owner}
        self.mapping.write_text(json.dumps(settings))

    def test_rendered_controls_match_the_generated_schema(self):
        """Check rendered field names, input types and required markers against the active schema."""
        schema = load_active_model().schema
        # Ask the standard validator to check that the generated document is a legal JSON Schema.
        Draft202012Validator.check_schema(schema)
        form = RenderedForm(self.client.get("/form"))
        self.assertEqual(set(form.fields), set(schema["properties"]) - {"date_recorded"})
        self.assertEqual(form.fields["short_desc"][0], "textarea")
        self.assertEqual(form.fields["violence_type"][0], "select")
        self.assertEqual(form.fields["victim_age"][1]["max"], "130")
        self.assertEqual(form.fields["num_victims"][1]["value"], "1")
        self.assertEqual(form.fields["incident_date"][1]["type"], "date")
        self.assertIn("required", form.fields["incident_date"][1])
        self.assertEqual(json.dumps(schema), json.dumps(load_active_model().schema))
        self.assertEqual(schema["properties"]["incident_date"]["format"], "date")
        self.assertEqual(schema["properties"]["victim_age"]["maximum"], 130)

    def test_capture_dates_and_optional_source_document(self):
        """Check receipt and registration dates, historical CSV values and optional source information."""
        with patch("app.date", wraps=date) as clock:
            clock.today.return_value = date(2026, 11, 30)
            response = self.client.get("/form")
        form = RenderedForm(response)
        self.assertNotIn("date_recorded", form.fields)
        self.assertEqual(form.fields["date_received"][1]["value"], "2026-11-30")
        (attributes, fields), = form.details
        self.assertNotIn("open", attributes)
        self.assertEqual(fields, ["pub_type", "pub_date", "pub_link"])
        for name in fields:
            self.assertNotIn("required", form.fields[name][1])
        self.assertIn("Source / Publication details", response.get_data(as_text=True))
        self.assertIn("source document", response.get_data(as_text=True))

        # Submit the next day. The server stamp uses registration time.
        with patch("schema.date", wraps=date) as clock:
            clock.today.return_value = date(2026, 12, 1)
            data = {"incident_id": "FIRST", "incident_date": "2026-11-25"}
            forged = self.client.post(form.action, data={**data, "date_recorded": "2000-01-01"})
            self.assertEqual(forged.status_code, 400)
            self.assertFalse(self.csv.exists())
            self.assertEqual(self.client.post(form.action, data=data).status_code, 200)
            data.update(incident_id="SECOND", date_received="2026-11-29", pub_type="Bulletin",
                        pub_date="2026-11-28", pub_link="https://example.org/bulletin")
            self.assertEqual(self.client.post(form.action, data=data).status_code, 200)
        with self.csv.open(newline="", encoding="utf-8") as source:
            first, second = csv.DictReader(source)
        self.assertEqual(first["date_recorded"], "2026-12-01")
        self.assertEqual(first["date_received"], "2026-12-01")
        self.assertEqual([first[name] for name in fields], ["", "", ""])
        self.assertEqual(second["date_received"], "2026-11-29")
        self.assertEqual([second[name] for name in fields], [data[name] for name in fields])
        graph = validated_graph(self.csv)
        incident = URIRef("http://fieldlab2.org/data/SECOND")
        self.assertIn((incident, SAFELINE.dateReportRecorded, Literal("2026-12-01", datatype=XSD.date)), graph)
        self.assertIn((incident, SAFELINE.dateReportReceived, Literal("2026-11-29", datatype=XSD.date)), graph)

    def test_profile_controls_visibility_generation_and_grouping(self):
        """Change presentation settings in JSON and inspect the resulting controls and stored values."""
        config = json.loads(self.mapping.read_text(encoding="utf-8"))
        config["fields"]["date_recorded"]["visible"] = True
        config["fields"]["date_received"]["visible"] = False
        config["fields"]["incident_date"].update(section="Evidence", generate="today")
        config["sections"] = {"Evidence": {"collapsed": True, "title": "Evidence date"}}
        self.mapping.write_text(json.dumps(config), encoding="utf-8")
        form = RenderedForm(self.client.get("/form"))
        self.assertIn("date_recorded", form.fields)
        self.assertNotIn("date_received", form.fields)
        self.assertEqual(form.details[0][1], ["incident_date"])
        self.assertTrue(form.fields["incident_date"][1]["value"])
        self.assertEqual(self.client.post(form.action, data={"date_recorded": "2024-01-01"}).status_code, 200)
        with self.csv.open(newline="", encoding="utf-8") as source:
            record = next(csv.DictReader(source))
        self.assertEqual(record["date_recorded"], "2024-01-01")
        self.assertTrue(record["date_received"])

    def test_added_property_and_updated_datatype_reach_schema_and_rdf(self):
        """Add a declared field and change its type to verify the generated schema and typed release."""
        model = Graph().parse(self.model)
        extension = Graph().parse(self.extension)
        # set replaces the old range triple, simulating a changed declared datatype in Turtle.
        extension.set((SAFELINE.town, RDFS.range, XSD.integer))
        extension.serialize(self.extension, format="turtle")
        model.add((HDS.weight, RDF.type, OWL.DatatypeProperty))
        model.add((HDS.weight, RDFS.domain, HDS.Incident))
        model.add((HDS.weight, RDFS.range, XSD.float))
        model.add((HDS.weight, RDFS.label, Literal("Weight")))
        model.serialize(self.model, format="turtle")
        self.approve_property(HDS.weight, "Incident")
        schema = load_active_model().schema
        self.assertEqual(schema["properties"]["town"]["type"], "integer")
        key = str(HDS.weight)
        self.assertEqual(schema["properties"][key]["title"], "Weight")
        self.csv.write_text(f"incident_id,town,{key}\nTEST,42,1.5\n")
        graph = validated_graph(self.csv)
        self.assertIn((None, SAFELINE.town, Literal(42)), graph)
        self.assertIn((None, HDS.weight, Literal("1.5", datatype=XSD.float)), graph)

    def test_extra_property_requires_approval_and_a_current_declaration(self):
        """Require both a vocabulary declaration and a matching class-specific profile entry."""
        original = self.model.read_text()
        extension = "\nhds:privateScore a owl:DatatypeProperty ; rdfs:domain hds:Incident ; rdfs:range xsd:integer ."
        self.model.write_text(original + extension)
        key = str(HDS.privateScore)
        self.csv.write_text(f"incident_id,{key}\nTEST,7\n")
        self.assertNotIn(key, load_active_model().schema["properties"])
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

    def test_boolean_form_csv_and_rdf_round_trip(self):
        """Submit booleans and check their spelling in CSV and actual values in RDF."""
        model = Graph().parse(self.extension)
        model.set((SAFELINE.camp, RDFS.range, XSD.boolean))
        model.serialize(self.extension, format="turtle")
        for spelling in ("true", "false"):
            data = {"incident_id": spelling, "incident_date": "2026-01-01", "camp": spelling}
            response = self.client.post("/submit", data=data)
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
        """Edit shared SHACL and verify that capture and release both observe the new constraints."""
        self.shapes.write_text(self.shared_text + """
            @prefix sh: <http://www.w3.org/ns/shacl#> .
            @prefix hds: <https://vodan-development.github.io/HDS-Centralized-Common-Data-Model/hds-cdm.ttl#> .
            @prefix safeline: <urn:safeline:extension:> .
            <urn:rule> sh:targetClass safeline:Victim ;
                sh:property [ sh:path safeline:age ; sh:minCount 1 ; sh:maxInclusive 90 ] ;
                sh:property [ sh:path safeline:gender ; sh:in ("Unknown" "Female") ] .
        """)
        schema = load_active_model().schema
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
        """Check that a newly approved timestamp preserves time zone and subsecond precision."""
        with self.model.open("a") as output:
            output.write("\nhds:logged a owl:DatatypeProperty ; rdfs:domain hds:Incident ; rdfs:range xsd:dateTime .")
        self.approve_property(HDS.logged, "Incident")
        key = str(HDS.logged)
        self.assertEqual(load_active_model().schema["properties"][key]["format"], "date-time")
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
        """Add a mandatory property and follow it from the generated form into the stored release."""
        key = str(HDS.score)
        with self.model.open("a", encoding="utf-8") as model:
            model.write("\nhds:score a owl:DatatypeProperty ; rdfs:domain hds:Incident ; rdfs:range xsd:integer .")
        old = RenderedForm(self.client.get("/form"))
        self.assertNotIn(key, old.fields)
        self.approve_property(HDS.score, "Incident")
        self.shapes.write_text(self.shared_text + """
            @prefix sh: <http://www.w3.org/ns/shacl#> .
            @prefix hds: <https://vodan-development.github.io/HDS-Centralized-Common-Data-Model/hds-cdm.ttl#> .
            <urn:rule> sh:targetClass hds:Incident ; sh:path hds:score ;
                sh:minCount 1 ; sh:minInclusive 0 ; sh:maxInclusive 10 .
        """)
        form = RenderedForm(self.client.get("/form"))
        control = form.fields[key][1]
        self.assertIn("required", control)
        self.assertEqual((control["type"], control["min"], control["max"]), ("number", "0", "10"))
        data = {"incident_id": "TEST", "incident_date": "2026-01-01"}
        self.assertEqual(self.client.post(old.action, data=data).status_code, 409)
        self.assertEqual(self.client.post(form.action, data=data).status_code, 400)
        data[key] = "11"
        self.assertEqual(self.client.post(form.action, data=data).status_code, 400)
        self.assertFalse(self.csv.exists())
        data[key] = "0"
        self.assertEqual(self.client.post(form.action, data=data).status_code, 200)
        with self.csv.open(newline="", encoding="utf-8") as source:
            self.assertEqual(next(csv.DictReader(source))[key], "0")
        self.assertIn((None, HDS.score, Literal(0)), validated_graph(self.csv))

    def test_unsupported_cardinality_blocks_generation(self):
        """Require multiple values for a single CSV cell and verify that schema generation stops."""
        self.shapes.write_text(self.shared_text + """
            @prefix sh: <http://www.w3.org/ns/shacl#> .
            @prefix hds: <https://vodan-development.github.io/HDS-Centralized-Common-Data-Model/hds-cdm.ttl#> .
            @prefix safeline: <urn:safeline:extension:> .
            <urn:rule> sh:targetClass safeline:Victim ; sh:path safeline:age ; sh:minCount 2 .
        """)
        with self.assertRaisesRegex(ValueError, "multiple values"):
            load_active_model().schema

    def test_catalog_sources_and_copyable_fragment_follow_the_active_model(self):
        """Inspect provenance and copy a suggested field binding for a newly declared property."""
        with self.model.open("a", encoding="utf-8") as file:
            file.write("""
                hds:score a owl:DatatypeProperty ; rdfs:domain hds:Incident .
                hds:Unmapped a owl:Class .
                hds:other a owl:DatatypeProperty ; rdfs:domain hds:Unmapped ; rdfs:range xsd:string .
                hds:old a owl:DatatypeProperty ; owl:deprecated true .
                hds:price a owl:DatatypeProperty ; rdfs:domain hds:Incident ; rdfs:range xsd:decimal .
                hds:multiple a owl:DatatypeProperty ; rdfs:domain hds:Incident ; rdfs:range xsd:string .
            """)
        with self.extension.open("a", encoding="utf-8") as file:
            file.write('hds:score rdfs:comment "An example score." .')
        self.shapes.write_text(self.shared_text + f"""
            @prefix sh: <http://www.w3.org/ns/shacl#> .
            @prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
            <urn:test:shape> sh:targetClass <{HDS.Incident}> ;
                sh:property [ sh:path <{HDS.score}> ; sh:datatype xsd:integer ; sh:minCount 1 ] .
            <urn:test:multi> sh:targetSubjectsOf <{HDS.multiple}> ; sh:path <{HDS.multiple}> ; sh:minCount 2 .
            <urn:test:shapeOnly> sh:targetClass <{HDS.Incident}> ; sh:path <urn:shape-only> ; sh:datatype xsd:string .
            <urn:test:age> sh:targetClass <{SAFELINE.Victim}> ; sh:path <{SAFELINE.age}> ; sh:maxInclusive 95 .
            <urn:test:other> sh:targetClass <{HDS.Unmapped}> ; sh:path <{SAFELINE.age}> ; sh:minInclusive 80 .
        """, encoding="utf-8")
        active = load_active_model()
        classes = browser_rows(active, "classes")
        properties = browser_rows(active, "properties")
        entities = {row["iri"]: row["entity"] for row in classes}
        self.assertEqual(entities[str(HDS.Incident)], "Incident")
        self.assertIsNone(entities[str(HDS.Unmapped)])
        rows = {}
        for row in properties:
            if row["iri"] == str(SAFELINE.age) and row["owner_iri"] != str(SAFELINE.Victim):
                continue
            rows[row["iri"]] = row
        score = rows[str(HDS.score)]
        self.assertEqual(score["status"], "Available to add")
        self.assertEqual(score["origins"], ["Shared HDS CDM", "SafeLine extension"])
        self.assertIn("SafeLine extension: An example score.", score["definitions"])
        self.assertEqual(score["datatypes"], [str(XSD.integer)])
        age = rows[str(SAFELINE.age)]
        self.assertIn(("Local SafeLine SHACL", "sh:maxInclusive", "130"), age["rules"])
        self.assertIn(("Shared HDS SHACL", "sh:maxInclusive", "95"), age["rules"])
        self.assertNotIn(("Shared HDS SHACL", "sh:minInclusive", "80"), age["rules"])
        self.assertEqual(age["status"], "Form field: victim_age")
        self.assertEqual(rows[str(SAFELINE.hasVictim)]["status"], "Used in RDF")
        self.assertEqual(rows["urn:shape-only"]["status"], "Available to add")
        for predicate in (HDS.other, HDS.old, HDS.multiple, HDS.price):
            self.assertEqual(rows[str(predicate)]["status"], "Unsupported")
            self.assertFalse(rows[str(predicate)]["fragment"])

        # A browser visit only describes the field. A maintainer approves it in the profile.
        self.assertNotIn(str(HDS.score), load_active_model().schema["properties"])
        settings = json.loads(self.mapping.read_text(encoding="utf-8"))
        entry = json.loads(score["fragment"])
        field, = entry
        settings["fields"].update(entry)
        self.mapping.write_text(json.dumps(settings), encoding="utf-8")
        response = self.client.get("/form")
        form = RenderedForm(response)
        self.assertIn("required", form.fields[field][1])
        html = response.get_data(as_text=True)
        self.assertRegex(html, rf'for="field-{field}">[^<]*<strong>\(required\)</strong>')
        self.assertIn("Incident ID <span>(generated if blank)</span>", html)
        self.assertNotIn("required", form.fields["incident_id"][1])
        self.assertNotIn("required", form.fields["victim_age"][1])
        response = self.client.post(form.action, data={"incident_date": "2026-01-02", field: "7"})
        self.assertEqual(response.status_code, 200)
        self.assertIn((None, HDS.score, Literal(7)), validated_graph(self.csv))
