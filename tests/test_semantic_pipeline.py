import csv
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch, Mock

from pyshacl import validate
import requests
from requests.exceptions import HTTPError
from rdflib import Dataset, Graph, Literal, RDF, URIRef, XSD
from rdflib.compare import isomorphic

import app as web
from csv_reports_to_rdf import BASE, convert, validated_graph
from hds_mapping import GEO, HDS

ROOT = Path(__file__).resolve().parents[1]
TARGET = URIRef("urn:safeline:test:release:v1")


class PipelineTest(unittest.TestCase):
    def setUp(self):
        config = patch.dict(os.environ, HDS_MODEL_SOURCE="", HDS_MODEL_FALLBACK="", SAFELINE_DIRECT_MAPPING="", HDS_SHARED_SHAPES="")
        config.start()
        self.addCleanup(config.stop)
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.csv = Path(directory.name) / "test.csv"

    def write(self, count="2", category="Sexual Assault", copies=1, age="", perpetrators=""):
        with self.csv.open("w", encoding="utf-8-sig", newline="") as output:
            writer = csv.writer(output)
            writer.writerow(["incident_id", "violence_type", "num_victims", "incident_date", "victim_age", "num_perpetrators"])
            writer.writerows([["TEST-01", category, count, "2026-01-02", age, perpetrators]] * copies)

    def test_uploads_require_a_reviewer(self):
        client = web.app.test_client()
        with patch.dict(web.app.config, SECRET_KEY="test"), patch.object(web, "validated_graph") as convert:
            for role in (None, "reporter"):
                with client.session_transaction() as session:
                    if role:
                        session["role"] = role
                for route in ("/convert_and_upload", "/convert_and_upload_allegrograph"):
                    self.assertEqual(client.post(route).status_code, 403)
        convert.assert_not_called()

    def test_missing_role_password_does_not_open_a_session(self):
        with patch.multiple(web, REVIEWER_PASS=None, REPORTER_PASS=None), patch.dict(web.app.config, SECRET_KEY="test"):
            client = web.app.test_client()
            for role in ("reviewer", "reporter"):
                client.post("/", data={"role": role})
                with client.session_transaction() as session:
                    self.assertNotIn("role", session)

    def test_invalid_csv_structure_blocks_export_and_both_uploads(self):
        self.write()
        output = self.csv.with_suffix(".ttl")
        convert(self.csv, output)
        previous = output.read_bytes()
        cases = [
            ("incident_id,typo\nTEST,private-value\n", "unapproved CSV column"),
            ("incident_id,num_victims,num_victims\nTEST,1,2\n", "Duplicate CSV column"),
            ("incident_id,camp\nFIRST,ok\nSECOND,ok,extra\n", "3 values for 2 columns"),
            ("incident_id,camp\nTEST,ok,\n", "3 values for 2 columns"),
            ("incident_id,camp\nTEST\n", "1 values for 2 columns"),
            ('incident_id,camp\nTEST,"unfinished', "Malformed CSV"),
        ]
        with patch.dict(web.app.config, SECRET_KEY="test"), patch.object(web, "requests") as http, \
             patch.multiple(web, AG_BASE_URL="http://localhost", AG_REPO="test", AG_USER="test", AG_PASSWORD="test"), \
             patch.dict(os.environ, SAFELINE_RELEASE_CSV=str(self.csv), AG_RELEASE_GRAPH=str(TARGET)):
            client = web.app.test_client()
            with client.session_transaction() as session:
                session["role"] = "reviewer"
            for text, error in cases:
                with self.subTest(error=error):
                    self.csv.write_text(text)
                    with self.assertRaisesRegex(ValueError, error):
                        convert(self.csv, output)
                    for route in ("/convert_and_upload", "/convert_and_upload_allegrograph"):
                        response = client.post(route)
                        self.assertEqual(response.status_code, 422)
                        self.assertIn(error, response.json["message"])
                    self.assertEqual(output.read_bytes(), previous)
            self.assertFalse(http.mock_calls)

    def test_form_refuses_to_append_under_a_different_header(self):
        self.csv.write_text("camp,incident_id\nprevious,TEST\n")
        previous = self.csv.read_bytes()
        with patch.object(web, "CSV_FILE", str(self.csv)), patch.dict(web.app.config, SECRET_KEY="test"):
            client = web.app.test_client()
            with client.session_transaction() as session:
                session["role"] = "reporter"
            response = client.post("/submit", data={"incident_date": "2026-01-01"})
            self.assertEqual(response.status_code, 409)
        self.assertEqual(self.csv.read_bytes(), previous)

    def test_fuseki_receives_validated_turtle_and_stops_on_setup_failure(self):
        self.write(count="3")
        with patch.dict(web.app.config, SECRET_KEY="test"), patch.object(web, "requests") as http, \
             patch.dict(os.environ, SAFELINE_RELEASE_CSV=str(self.csv)):
            http.exceptions = requests.exceptions
            client = web.app.test_client()
            with client.session_transaction() as session:
                session["role"] = "reviewer"
            http.get.return_value.json.return_value = {"datasets": []}
            http.put.return_value.status_code = 204
            self.assertEqual(client.post("/convert_and_upload").status_code, 200)
            url, = http.put.call_args.args
            self.assertTrue(url.endswith("/sord/data?default"))
            uploaded = Graph().parse(data=http.put.call_args.kwargs["data"], format="turtle")
            self.assertEqual(set(uploaded), set(validated_graph(self.csv)))
            http.post.return_value.raise_for_status.side_effect = HTTPError("Dataset creation failed")
            self.assertEqual(client.post("/convert_and_upload").status_code, 502)
            self.assertEqual(http.put.call_count, 1)

    def test_semantics_and_repeatability(self):
        self.write()
        graph = validated_graph(self.csv)
        incident = URIRef(BASE + "TEST-01")
        for pair in [(RDF.type, HDS.Incident), (HDS.victimCount, Literal(2)),
                     (HDS.violenceType, Literal("Sexual Assault")),
                     (HDS.incidentDomain, HDS.sexualViolence)]:
            self.assertIn((incident, *pair), graph)
        self.assertTrue(isomorphic(graph, validated_graph(self.csv)))

    def test_zero_missing_and_unspecified_domain(self):
        self.write("0.0", "Other")
        graph = validated_graph(self.csv)
        self.assertIn((None, HDS.victimCount, Literal(0)), graph)
        self.assertNotIn((None, HDS.incidentDomain, None), graph)
        self.write("")
        self.assertNotIn((None, HDS.victimCount, None), validated_graph(self.csv))

    def test_numeric_boundaries(self):
        maximum = 154742504910672534362390527
        for age in ("", "0", "130"):
            self.write(str(maximum), age=age)
            validated_graph(self.csv, for_allegrograph=True)
        self.write(str(maximum + 1))
        validated_graph(self.csv)
        with self.assertRaisesRegex(ValueError, "AllegroGraph storage limit"):
            validated_graph(self.csv, for_allegrograph=True)
        self.write(age="131")
        with self.assertRaisesRegex(ValueError, "Victim age"):
            validated_graph(self.csv)

    def test_coordinate_bounds_and_missing_values(self):
        for lat, lon in [("-90", "180"), ("90", "-180"), ("0", "0"),
                         ("12.25", ""), ("None", "-33.5")]:
            with self.subTest(lat=lat, lon=lon):
                self.csv.write_text(f"incident_id,latitude,longitude\nTEST,{lat},{lon}\n")
                graph = validated_graph(self.csv)
                for predicate, value in [(GEO.lat, lat), (GEO.long, lon)]:
                    expected = [] if value in ("", "None") else [float(value)]
                    self.assertEqual([float(obj) for obj in graph.objects(None, predicate)], expected)

    def test_invalid_coordinates(self):
        for field, values in [("latitude", ["-90.01", "90.01", "NaN", "invalid"]),
                              ("longitude", ["-180.01", "180.01", "INF", "-INF"])]:
            for value in values:
                with self.subTest(field=field, value=value):
                    self.csv.write_text(f"incident_id,{field}\nTEST,{value}\n")
                    with self.assertRaisesRegex(ValueError, field.capitalize()):
                        validated_graph(self.csv)

    def test_release_choices(self):
        from input_schema import current_input_schema
        fields = current_input_schema()["properties"]

        for field, predicate in [("violence_type", HDS.violenceType),
                                 ("incident_time_range", HDS.temporal), ("victim_gender", HDS.gender)]:
            for value in ["", *fields[field]["enum"]]:
                with self.subTest(field=field, value=value):
                    self.csv.write_text(f"incident_id,{field}\nTEST, {value} \n")
                    graph = validated_graph(self.csv)
                    omitted = not value or (field == "incident_time_range" and value == "Unknown")
                    expected = [] if omitted else [Literal(value)]
                    self.assertEqual(list(graph.objects(None, predicate)), expected)
                    self.assertEqual((None, HDS.incidentDomain, HDS.sexualViolence) in graph,
                                     field == "violence_type" and value in ("Rape", "Sexual Assault"))

    def test_calendar_dates(self):
        fields = {"incident_date": HDS.incidentDate, "date_received": HDS.dateReportReceived,
                  "date_recorded": HDS.dateReportRecorded, "pub_date": HDS.datePublished}
        for field, predicate in fields.items():
            for value in ("2024-02-29", "", "2025-02-29", "2026-04-31", "20260101", "2026-01-01T12:00:00"):
                with self.subTest(field=field, value=value):
                    self.csv.write_text(f"incident_id,{field}\nTEST,{value}\n")
                    if value == "2024-02-29":
                        self.assertEqual(list(validated_graph(self.csv).objects(None, predicate)),
                                         [Literal(value, datatype=XSD.date)])
                    elif not value:
                        self.assertNotIn((None, predicate, None), validated_graph(self.csv))
                    else:
                        with self.assertRaisesRegex(ValueError, field):
                            validated_graph(self.csv)

    def test_conflicting_input(self):
        for count, copies in [("2.5", 1), ("-1", 1), ("2", 2)]:
            with self.subTest(count=count, copies=copies):
                self.write(count, copies=copies)
                with self.assertRaises(ValueError):
                    validated_graph(self.csv)

    def test_shape_detects_missing_type_and_wrong_datatype(self):
        self.write()
        incident = URIRef(BASE + "TEST-01")
        for triple in [(incident, RDF.type, HDS.Incident), (incident, HDS.victimCount, Literal(2))]:
            graph = validated_graph(self.csv)
            graph.remove(triple)
            if triple[1] == HDS.victimCount:
                graph.add((incident, HDS.victimCount, Literal("two")))
            conforms, _, _ = validate(graph, shacl_graph=str(ROOT / "ontology/safeline-shapes-v1.ttl"))
            self.assertFalse(conforms)

    def test_static_form_csv_upload_query_correction_and_rejection(self):
        store = Dataset()
        other = URIRef("urn:safeline:test:other")
        marker = (other, RDF.type, other)
        store.graph(other).add(marker)

        def receive(url, data, auth, timeout):
            self.assertEqual(url, "https://example.invalid/repositories/test")
            self.assertEqual(data["infer"], "false")
            store.update(data["query"])
            return Mock()

        with patch.multiple(web, CSV_FILE=str(self.csv), AG_BASE_URL="https://example.invalid",
                            AG_REPO="test", AG_USER="test", AG_PASSWORD="test"), \
             patch.dict(os.environ, {"AG_RELEASE_GRAPH": str(TARGET), "HDS_MODEL_SOURCE": "",
                                     "SAFELINE_RELEASE_CSV": ""}), \
             patch.dict(web.app.config, SECRET_KEY="test"), \
             patch.object(web.requests, "post", side_effect=receive) as upload:
            client = web.app.test_client()
            with client.session_transaction() as session:
                session["role"] = "reporter"
            self.assertEqual(client.get("/form").status_code, 200)
            response = client.post("/submit", data={"incident_id": "TEST-01", "incident_date": "2026-01-02",
                                                    "num_victims": "2", "violence_type": "Sexual Assault"})
            self.assertEqual(response.status_code, 200)
            with client.session_transaction() as session:
                session["role"] = "reviewer"
            route = "/convert_and_upload_allegrograph"
            query = (ROOT / "queries/hds-incident-counts.rq").read_text()
            for count in [2, 2, 3]:
                if count == 3:
                    self.write("3")
                self.assertEqual(client.post(route).status_code, 200)
                result = list(store.query(query))
                self.assertEqual(result, [(TARGET, Literal(1), Literal(count))])
            previous = set(store.graph(TARGET))
            self.write("bad")
            self.assertEqual(client.post(route).status_code, 422)
            for fields, message in [({"age": "9999999"}, "Victim age"),
                                    ({"count": "9" * 68}, "storage limit"),
                                    ({"perpetrators": "9" * 68}, "storage limit")]:
                with self.subTest(fields=fields):
                    self.write(**fields)
                    response = client.post(route)
                    self.assertEqual(response.status_code, 422)
                    self.assertIn(message, response.json["message"])
            for field, value, message in [("latitude", "91", "Latitude"),
                                          ("date_received", "2025-02-29", "date_received"),
                                          ("violence_type", "unlisted", "violence_type"),
                                          ("incident_time_range", "unlisted", "incident_time_range"),
                                          ("victim_gender", "unlisted", "victim_gender")]:
                self.csv.write_text(f"incident_id,{field}\nTEST-01,{value}\n")
                for endpoint in (route, "/convert_and_upload"):
                    with patch.object(web, "ensure_fuseki_dataset") as ensure_dataset:
                        response = client.post(endpoint)
                        self.assertEqual(response.status_code, 422)
                        self.assertIn(message, response.json["message"])
                        ensure_dataset.assert_not_called()
            self.assertEqual(upload.call_count, 3)
            self.assertEqual(set(store.graph(TARGET)), previous)
            self.assertIn(marker, store.graph(other))
