import csv
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from rdflib import Dataset, Graph, Literal, RDF, RDFS, URIRef, XSD

import app as web
from csv_reports_to_rdf import BASE, HDS, validated_graph
from hds_mapping import ROOT, incident_counts_query
from schema import SCHEMA


class DirectHDSTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.csv = Path(temp.name) / "reports.csv"
        self.settings = patch.dict(os.environ, SAFELINE_RELEASE_MODE="direct-hds", SAFELINE_DIRECT_MAPPING="",
                                   HDS_MODEL_SOURCE="", HDS_TERM_MAPPING="", HDS_SHARED_SHAPES="",
                                   AG_RELEASE_GRAPH="urn:test:direct", SAFELINE_RELEASE_CSV=str(self.csv))
        self.settings.start()
        self.addCleanup(self.settings.stop)

    def write(self, **changes):
        values = {field: f"test-{field}" for field in SCHEMA}
        values.update(incident_id="TEST", incident_time_range="Night", violence_type="Sexual Assault",
                      victim_gender="Unknown", latitude="23", longitude="12", victim_age="35",
                      num_victims="2", num_perpetrators="1")
        for field in ("incident_date", "date_received", "date_recorded", "pub_date"):
            if field in values:
                values[field] = "2024-02-29"
        values.update(changes)
        with self.csv.open("w", newline="", encoding="utf-8") as out:
            writer = csv.DictWriter(out, fieldnames=SCHEMA)
            writer.writeheader()
            writer.writerow(values)

    def test_all_fields_and_entities(self):
        self.write()
        with patch("csv_reports_to_rdf.materialize_cdm", side_effect=AssertionError):
            graph = validated_graph(self.csv)
        incident = URIRef(BASE + "TEST")
        self.assertIn((incident, RDF.type, HDS.Incident), graph)
        self.assertIn((incident, HDS.incidentDomain, HDS.sexualViolence), graph)
        groups = [
            (incident, {"organisationId": "test-org_id", "inputBy": "test-input_by", "victimCount": 2,
                        "temporal": "Night", "violenceType": "Sexual Assault", "description": "test-short_desc"}),
        ]
        for link, kind, fields in [
            ("hasVictim", "Victim", {"age": 35, "gender": "Unknown"}),
            ("hasPerpetrator", "Perpetrator", {"numberOfPerpetrators": 1, "affiliation": "test-perp_affiliation"}),
            ("hasLocation", "Location", {field: "test-" + field for field in ("country", "state", "town", "village", "camp")}),
            ("hasSource", "Publication", {"publicationType": "test-pub_type", "url": "test-pub_link"}),
        ]:
            entity, = graph.objects(incident, HDS[link])
            self.assertIn((entity, RDF.type, HDS[kind]), graph)
            groups.append((entity, fields))
        for entity, fields in groups:
            for predicate, value in fields.items():
                self.assertIn((entity, HDS[predicate], Literal(value)), graph)
        for predicate in ("dateReportReceived", "dateReportRecorded", "incidentDate", "datePublished"):
            self.assertIn((None, HDS[predicate], Literal("2024-02-29", datatype=XSD.date)), graph)
        for predicate, value in [(HDS.lat, "23"), (HDS.long, "12")]:
            self.assertIn((None, predicate, Literal(value, datatype=XSD.float)), graph)
        for _, predicate, obj in graph:
            self.assertTrue(predicate == RDF.type or str(predicate).startswith(str(HDS)))
            if predicate == RDF.type:
                self.assertTrue(str(obj).startswith(str(HDS)))

    def test_reviewer_release_correction_and_rejection(self):
        store = Dataset()
        def upload(url, data, **kwargs):
            self.assertEqual(data["infer"], "false")
            store.update(data["query"])
            return Mock()
        with patch.multiple(web, AG_BASE_URL="https://example.invalid", AG_REPO="test", AG_USER="test",
                            AG_PASSWORD="test"), patch.dict(web.app.config, SECRET_KEY="test"), \
             patch.object(web.requests, "post", side_effect=upload) as post:
            client = web.app.test_client()
            with client.session_transaction() as session:
                session["role"] = "reviewer"
            for changes, status, expected in [
                ({}, 200, 2), ({}, 200, 2), ({"num_victims": "3"}, 200, 3),
                ({"victim_age": "9999999"}, 422, 3), ({"latitude": "91"}, 422, 3),
                ({"num_victims": "9" * 68}, 422, 3),
            ]:
                self.write(**changes)
                self.assertEqual(client.post("/convert_and_upload_allegrograph").status_code, status)
                self.assertEqual(list(store.query(incident_counts_query())),
                                 [(URIRef("urn:test:direct"), Literal(1), Literal(expected))])
            self.assertEqual(post.call_count, 3)

    def test_direct_mapping_and_model_must_agree(self):
        self.write()
        path = self.csv.with_suffix(".ttl")
        mapping = self.csv.with_suffix(".json")
        targets = json.loads((ROOT / "config/direct-hds.json").read_text())
        age_key = "http://fieldlab2.org/ontology/sord#age"
        targets["fieldTerms"][age_key] = "urn:example:ageInYears"
        mapping.write_text(json.dumps(targets))
        model = (ROOT / "ontology/hds-provisional.ttl").read_text().replace("hds:age ", "<urn:example:ageInYears> ")
        path.write_text(model)
        with patch.dict(os.environ, SAFELINE_DIRECT_MAPPING=str(mapping), HDS_MODEL_SOURCE=str(path)):
            self.assertIn((None, URIRef(targets["fieldTerms"][age_key]), Literal(35)), validated_graph(self.csv))
            self.write(victim_age="131")
            with self.assertRaisesRegex(ValueError, "Victim age"):
                validated_graph(self.csv)
            graph = Graph().parse(path)
            graph.set((URIRef(targets["fieldTerms"][age_key]), RDFS.range, XSD.string))
            graph.serialize(path, format="turtle")
            with self.assertRaisesRegex(ValueError, "Incompatible direct HDS"):
                validated_graph(self.csv)
