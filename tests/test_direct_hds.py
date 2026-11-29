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
from hds_mapping import GEO, SCHEMA as SCHEMA_ORG, SORD_FIELDS, ROOT, incident_counts_query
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
                        "temporal": "Night", "violenceType": "Sexual Assault"}),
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
        self.assertIn((incident, SCHEMA_ORG.description, Literal("test-short_desc")), graph)
        location, = graph.objects(incident, HDS.hasLocation)
        for predicate, value in [(GEO.lat, "23"), (GEO.long, "12")]:
            self.assertIn((location, predicate, Literal(value, datatype=XSD.float)), graph)
        for _, predicate, obj in graph:
            if predicate in (GEO.lat, GEO.long, SCHEMA_ORG.description):
                continue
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

    def test_legacy_mapping_preserves_deployed_predicates(self):
        self.write()
        mapping = json.loads((ROOT / "config/direct-hds.json").read_text())
        legacy = {str(SORD_FIELDS[role]): str(HDS[role]) for role in mapping["fieldTerms"]}
        mapping["fieldTerms"] = legacy
        path = self.csv.with_suffix(".json")
        path.write_text(json.dumps(mapping))
        with patch.dict(os.environ, SAFELINE_DIRECT_MAPPING=str(path)):
            graph = validated_graph(self.csv)
            self.assertIn((None, HDS.description, Literal("test-short_desc")), graph)
            self.assertIn((None, HDS.lat, Literal("23", datatype=XSD.float)), graph)
            self.assertNotIn((None, GEO.lat, None), graph)
            legacy["age"] = "urn:duplicate"
            path.write_text(json.dumps(mapping))
            with self.assertRaisesRegex(ValueError, "Duplicate"):
                validated_graph(self.csv)

    def test_both_modes_share_predicates_shapes_and_reporting(self):
        self.write()
        shapes = self.csv.with_suffix(".ttl")
        shapes.write_text("""
            @prefix sh: <http://www.w3.org/ns/shacl#> .
            <urn:shape> a sh:PropertyShape ; sh:targetSubjectsOf <http://schema.org/description> ;
                sh:path <http://schema.org/description> ; sh:maxLength 3 .
        """)
        for mode in ("direct-hds", "sord-cdm"):
            with self.subTest(mode=mode), patch.dict(os.environ, SAFELINE_RELEASE_MODE=mode):
                release = validated_graph(self.csv)
                store = Dataset()
                target = URIRef("urn:test:paired")
                named = store.graph(target)
                named += release
                self.assertEqual(list(store.query(incident_counts_query())), [(target, Literal(1), Literal(2))])
                with patch.dict(os.environ, HDS_SHARED_SHAPES=str(shapes)):
                    with self.assertRaisesRegex(ValueError, "shared HDS"):
                        validated_graph(self.csv)

    def test_incompatible_external_property_is_rejected(self):
        self.write()
        path = self.csv.with_suffix(".ttl")
        model = Graph().parse(ROOT / "ontology/hds-provisional.ttl")
        model.set((GEO.lat, RDFS.range, XSD.date))
        model.serialize(path, format="turtle")
        with patch.dict(os.environ, HDS_MODEL_SOURCE=str(path)):
            with self.assertRaisesRegex(ValueError, "Incompatible direct HDS"):
                validated_graph(self.csv)

    def test_direct_mapping_and_model_must_agree(self):
        self.write()
        path = self.csv.with_suffix(".ttl")
        mapping = self.csv.with_suffix(".json")
        targets = json.loads((ROOT / "config/direct-hds.json").read_text())
        age_key = "age"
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
