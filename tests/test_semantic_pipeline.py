import csv
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch, Mock

from pyshacl import validate
from rdflib import Dataset, Graph, Literal, RDF, RDFS, URIRef, XSD
from rdflib.compare import isomorphic

import app as web
from csv_reports_to_rdf import BASE, GEO, HDS, SCHEMA, SORD, build_graph, validated_graph

ROOT = Path(__file__).resolve().parents[1]
TARGET = URIRef("urn:safeline:test:release:v1")


class PipelineTest(unittest.TestCase):
    def setUp(self):
        config = patch.dict(os.environ, HDS_MODEL_SOURCE="", HDS_MODEL_FALLBACK="", HDS_TERM_MAPPING="", SAFELINE_RELEASE_MODE="sord-cdm", HDS_SHARED_SHAPES="")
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

    def test_field_inventory_and_ontology_alignment(self):
        import re
        from schema import SCHEMA as fields

        table = (ROOT / "docs/field-mapping.md").read_text(encoding="utf-8")
        rows = re.findall(r"^\| ([a-z_]+) \|", table, re.MULTILINE)
        self.assertCountEqual(rows, fields)
        terms = Graph().parse(ROOT / "sord_ontology.ttl")
        links = Graph().parse(ROOT / "sord_to_cdm_mapper.ttl")
        self.assertIn((SORD.SexualViolenceIncident, RDFS.subClassOf, HDS.Incident), links)
        self.assertIn((SORD.numberOfVictims, RDFS.subPropertyOf, HDS.victimCount), links)
        self.assertIn((SORD.numberOfVictims, RDFS.domain, SORD.SexualViolenceIncident), terms)
        with self.csv.open("w", encoding="utf-8", newline="") as output:
            writer = csv.DictWriter(output, fieldnames=fields)
            writer.writeheader()
            values = {name: rules.get("choices", ["synthetic"])[0] for name, rules in fields.items()}
            for name in ("incident_date", "date_received", "date_recorded", "pub_date"):
                values[name] = "2026-01-02"
            for name in ("latitude", "longitude", "num_victims", "num_perpetrators", "victim_age"):
                values[name] = "2"
            writer.writerow(values)
        for subject, predicate, obj in validated_graph(self.csv):
            for term in (predicate, obj):
                if str(term).startswith(str(SORD)):
                    self.assertIn((term, RDF.type, None), terms)

    def test_semantics_and_repeatability(self):
        self.write()
        graph = validated_graph(self.csv)
        incident = URIRef(BASE + "TEST-01")
        for pair in [(RDF.type, HDS.Incident), (HDS.victimCount, Literal(2)),
                     (SORD.violenceType, Literal("Sexual Assault")),
                     (HDS.incidentDomain, HDS.sexualViolence)]:
            self.assertIn((incident, *pair), graph)
        self.assertTrue(isomorphic(graph, build_graph(self.csv)))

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
        from schema import SCHEMA as fields

        for field, predicate in [("violence_type", SORD.violenceType),
                                 ("incident_time_range", SCHEMA.temporal), ("victim_gender", SORD.gender)]:
            for value in ["", *fields[field]["choices"]]:
                with self.subTest(field=field, value=value):
                    self.csv.write_text(f"incident_id,{field}\nTEST, {value} \n")
                    graph = validated_graph(self.csv)
                    omitted = not value or (field == "incident_time_range" and value == "Unknown")
                    expected = [] if omitted else [Literal(value)]
                    self.assertEqual(list(graph.objects(None, predicate)), expected)
                    self.assertEqual((None, HDS.incidentDomain, HDS.sexualViolence) in graph,
                                     field == "violence_type" and value in ("Rape", "Sexual Assault"))

    def test_calendar_dates(self):
        fields = {"incident_date": SORD.incidentDate, "date_received": SORD.dateReportReceived,
                  "date_recorded": SORD.dateReportRecorded, "pub_date": SCHEMA.datePublished}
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
            graph = build_graph(self.csv)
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
