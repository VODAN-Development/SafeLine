"""CSV conversion, RDF output and validation before export."""
import csv
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from pyshacl import validate
from rdflib import Graph, Literal, RDF, URIRef, XSD

from csv_reports_to_rdf import BASE, convert, validated_graph
from hds_mapping import SCHEMA, SAFELINE, GEO, HDS, ROOT
from input_schema import current_input_schema
from schema import CSV_HEADERS


class ReleaseTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.csv = Path(directory) / "reports.csv"
        self.enterContext(patch.dict(os.environ, HDS_MODEL_SOURCE="", SAFELINE_EXTENSION="", HDS_SHARED_SHAPES="",
                                     SAFELINE_DIRECT_MAPPING=""))

    def test_all_fields_match_the_reference_export(self):
        fixture = ROOT / "tests/fixtures"
        output = self.csv.with_suffix(".ttl")
        source = fixture / "direct-release.csv"
        with source.open(newline="", encoding="utf-8") as data:
            self.assertEqual(next(csv.reader(data)), CSV_HEADERS)
        convert(source, output)
        expected = Graph().parse(fixture / "expected-release.ttl")
        self.assertEqual(set(Graph().parse(output)), set(expected))
        self.assertEqual(set(validated_graph(source)), set(expected))

    def test_invalid_csv_preserves_existing_export(self):
        output = self.csv.with_suffix(".ttl")
        output.write_bytes(b"# Previous release")
        cases = [
            ("incident_id,typo\nTEST,private-value", "unapproved CSV column"),
            ("incident_id,camp,camp\nTEST,A,B", "Duplicate CSV column"),
            ("incident_id,camp\nFIRST,ok\nSECOND,ok,extra", "3 values for 2 columns"),
            ("incident_id,camp\nTEST,ok,", "3 values for 2 columns"),
            ("incident_id,camp\nTEST", "1 values for 2 columns"),
            ('incident_id,camp\nTEST,"unfinished', "Malformed CSV"),
            ("incident_id\nTEST\nTEST", "duplicate incident ID"),
            ("incident_id,victim_age\nTEST,131", "Victim age"),
        ]
        for data, error in cases:
            with self.subTest(data=data):
                self.csv.write_text(data, encoding="utf-8")
                with self.assertRaisesRegex(ValueError, error):
                    convert(self.csv, output)
                self.assertEqual(output.read_bytes(), b"# Previous release")

    def test_victim_counts_distinguish_zero_missing_and_invalid(self):
        self.csv.write_text("incident_id,num_victims\nZERO,0.0\nMISSING,\n")
        graph = validated_graph(self.csv)
        self.assertIn((URIRef(BASE + "ZERO"), HDS.victimCount, Literal(0)), graph)
        self.assertNotIn((URIRef(BASE + "MISSING"), HDS.victimCount, None), graph)
        for count in ("2.5", "-1"):
            with self.subTest(count=count):
                self.csv.write_text(f"incident_id,num_victims\nTEST,{count}\n")
                with self.assertRaises(ValueError):
                    validated_graph(self.csv)

    def test_allegrograph_integer_limit_and_age_boundaries(self):
        maximum = 154742504910672534362390527
        for age in ("", "0", "130"):
            with self.subTest(age=age):
                self.csv.write_text(f"incident_id,num_victims,victim_age\nTEST,{maximum},{age}\n")
                validated_graph(self.csv, for_allegrograph=True)

        self.csv.write_text(f"incident_id,num_victims\nTEST,{maximum + 1}\n")
        validated_graph(self.csv)
        with self.assertRaisesRegex(ValueError, "AllegroGraph storage limit"):
            validated_graph(self.csv, for_allegrograph=True)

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
        fields = current_input_schema()["properties"]

        for field, predicate in [("violence_type", SAFELINE.violenceType),
                                 ("incident_time_range", SAFELINE.temporal), ("victim_gender", SAFELINE.gender)]:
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
        fields = {"incident_date": SAFELINE.incidentDate, "date_received": SAFELINE.dateReportReceived,
                  "date_recorded": SAFELINE.dateReportRecorded, "pub_date": SCHEMA.datePublished}
        for field, predicate in fields.items():
            with self.subTest(field=field):
                self.csv.write_text(f"incident_id,{field}\nDATED,2024-02-29\nUNDATED,\n")
                graph = validated_graph(self.csv)
                day = Literal("2024-02-29", datatype=XSD.date)
                self.assertEqual(list(graph.objects(None, predicate)), [day])
        for field, value in [("incident_date", "2025-02-29"), ("date_received", "2026-04-31"),
                             ("date_recorded", "20260101"), ("pub_date", "2026-01-01T12:00:00")]:
            with self.subTest(field=field, value=value):
                self.csv.write_text(f"incident_id,{field}\nTEST,{value}\n")
                with self.assertRaisesRegex(ValueError, field):
                    validated_graph(self.csv)

    def test_shape_detects_missing_type_and_wrong_datatype(self):
        self.csv.write_text("incident_id,num_victims\nTEST-01,2\n")
        incident = URIRef(BASE + "TEST-01")
        for triple in [(incident, RDF.type, HDS.Incident), (incident, HDS.victimCount, Literal(2))]:
            graph = validated_graph(self.csv)
            graph.remove(triple)
            if triple[1] == HDS.victimCount:
                graph.add((incident, HDS.victimCount, Literal("two")))
            conforms, _, _ = validate(graph, shacl_graph=str(ROOT / "ontology/safeline-shapes.ttl"))
            self.assertFalse(conforms)
