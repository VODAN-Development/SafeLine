"""Static report capture and reviewer publication through the Flask routes."""
import csv
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from rdflib import Dataset, Literal, RDF, URIRef

import app as web
from hds_mapping import ROOT

AG_ROUTE = "/convert_and_upload_allegrograph"
TARGET = URIRef("urn:test:release")


class WebPipelineTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.csv = Path(directory) / "reports.csv"
        self.enterContext(patch.dict(os.environ, HDS_MODEL_SOURCE="", SAFELINE_EXTENSION="", HDS_SHARED_SHAPES="",
                                     SAFELINE_DIRECT_MAPPING="", SAFELINE_RELEASE_CSV="",
                                     AG_RELEASE_GRAPH=str(TARGET)))
        self.enterContext(patch.multiple(web, CSV_FILE=str(self.csv), REPORTER_PASS="report",
                                         REVIEWER_PASS="review", AG_BASE_URL="https://example.invalid",
                                         AG_REPO="test", AG_USER="test", AG_PASSWORD="test"))
        self.enterContext(patch.dict(web.app.config, SECRET_KEY="test"))
        self.client = web.app.test_client()

    def login(self, role, password):
        response = self.client.post("/", data={"role": role, "password": password})
        self.assertEqual(response.status_code, 302)

    def test_only_reviewers_can_publish(self):
        self.assertEqual(self.client.post(AG_ROUTE).status_code, 403)
        self.login("reporter", "report")
        self.assertEqual(self.client.post(AG_ROUTE).status_code, 403)

    def test_unset_passwords_do_not_grant_access(self):
        with patch.multiple(web, REVIEWER_PASS=None, REPORTER_PASS=None):
            for role in ("reviewer", "reporter"):
                self.client.post("/", data={"role": role})
                with self.client.session_transaction() as session:
                    self.assertNotIn("role", session)

    def test_rejected_submissions_preserve_the_csv(self):
        self.login("reporter", "report")
        for fields in ({"unknown": "value"}, {"town": ["first", "second"]}):
            with self.subTest(fields=fields):
                response = self.client.post("/submit", data={"incident_date": "2026-01-01", **fields})
                self.assertEqual(response.status_code, 400)
                self.assertFalse(self.csv.exists())

        previous = b"camp,incident_id\nprevious,TEST\n"
        self.csv.write_bytes(previous)
        response = self.client.post("/submit", data={"incident_date": "2026-01-01"})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.csv.read_bytes(), previous)

    def test_append_after_a_missing_final_newline(self):
        self.login("reporter", "report")
        data = {"incident_id": "FIRST", "incident_date": "2026-01-01", "town": "Léiden"}
        self.assertEqual(self.client.post("/submit", data=data).status_code, 200)
        self.csv.write_bytes(self.csv.read_bytes().rstrip(b"\r\n"))
        data["incident_id"] = "SECOND"
        self.assertEqual(self.client.post("/submit", data=data).status_code, 200)
        with self.csv.open(newline="", encoding="utf-8") as source:
            records = list(csv.DictReader(source))
        self.assertEqual([row["incident_id"] for row in records], ["FIRST", "SECOND"])
        self.assertEqual([row["town"] for row in records], ["Léiden", "Léiden"])

    def test_invalid_releases_stop_before_allegrograph_upload(self):
        self.login("reviewer", "review")
        cases = [
            ("incident_id,camp\nFIRST,ok\nSECOND,ok,extra", "3 values for 2 columns"),
            ("incident_id,latitude\nTEST,91", "Latitude"),
            ("incident_id,date_received\nTEST,2025-02-29", "date_received"),
            ("incident_id,violence_type\nTEST,unlisted", "violence_type"),
            ("incident_id,incident_time_range\nTEST,unlisted", "incident_time_range"),
            ("incident_id,victim_gender\nTEST,unlisted", "victim_gender"),
        ]
        with patch("requests.sessions.Session.request") as send:
            for data, message in cases:
                self.csv.write_text(data, encoding="utf-8")
                with self.subTest(message=message):
                    response = self.client.post(AG_ROUTE)
                    self.assertEqual(response.status_code, 422)
                    self.assertIn(message, response.json["message"])
            send.assert_not_called()

    def test_reporter_to_allegrograph_repeat_correct_and_reject(self):
        self.login("reporter", "report")
        self.assertEqual(self.client.get("/form").status_code, 200)
        response = self.client.post("/submit", data={"incident_id": "TEST", "incident_date": "2026-01-02",
                                                     "num_victims": "2", "violence_type": "Sexual Assault"})
        self.assertEqual(response.status_code, 200)
        self.login("reviewer", "review")

        # Execute the actual outgoing SPARQL against a local RDF dataset.
        store = Dataset()
        other = URIRef("urn:test:other")
        marker = (other, RDF.type, other)
        store.graph(other).add(marker)
        query = (ROOT / "queries/hds-incident-counts.rq").read_text(encoding="utf-8")
        approved = self.csv.with_name("approved.csv")
        with patch.object(web.requests, "post") as publish:
            for expected in (2, 2, 3):
                if expected == 3:
                    # Corrections can come from an approved CSV outside the reporting form.
                    approved.write_text("incident_id,num_victims\nTEST,3\n")
                    os.environ["SAFELINE_RELEASE_CSV"] = str(approved)
                self.assertEqual(self.client.post(AG_ROUTE).status_code, 200)
                self.assertEqual(publish.call_args.args[0], "https://example.invalid/repositories/test")
                request = publish.call_args.kwargs["data"]
                self.assertEqual(request["infer"], "false")
                store.update(request["query"])
                self.assertEqual(list(store.query(query)), [(TARGET, Literal(1), Literal(expected))])

            for field, value, message in [("victim_age", "9999999", "Victim age"),
                                          ("num_victims", "9" * 68, "storage limit"),
                                          ("num_perpetrators", "9" * 68, "storage limit")]:
                with self.subTest(field=field):
                    approved.write_text(f"incident_id,{field}\nTEST,{value}\n")
                    response = self.client.post(AG_ROUTE)
                    self.assertEqual(response.status_code, 422)
                    self.assertIn(message, response.json["message"])
            self.assertEqual(publish.call_count, 3)
        self.assertIn(marker, store.graph(other))
