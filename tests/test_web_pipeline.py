"""Model-driven report capture and reviewer publication through the Flask routes."""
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
        """Create a temporary CSV, test credentials and a Flask client with its own session."""
        self.enterContext(patch("hds_model._active", None))
        directory = self.enterContext(TemporaryDirectory())
        self.csv = Path(directory) / "reports.csv"
        self.enterContext(patch.dict(os.environ, HDS_MODEL_SOURCE="ontology/hds-cdm.ttl", SAFELINE_EXTENSION="", HDS_SHARED_SHAPES="",
                                     SAFELINE_DIRECT_MAPPING="", SAFELINE_RELEASE_CSV="",
                                     AG_RELEASE_GRAPH=str(TARGET)))
        self.enterContext(patch.multiple(web, CSV_FILE=str(self.csv), REPORTER_PASS="report",
                                         REVIEWER_PASS="review", AG_BASE_URL="https://example.invalid",
                                         AG_REPO="test", AG_USER="test", AG_PASSWORD="test"))
        self.enterContext(patch.dict(web.app.config, SECRET_KEY="test"))
        # The test client runs the real Flask routing and session machinery without opening a network port.
        self.client = web.app.test_client()

    def login(self, role, password):
        """Sign in through the real Flask route and verify that the role is redirected to its dashboard."""
        response = self.client.post("/", data={"role": role, "password": password})
        self.assertEqual(response.status_code, 302)

    def test_only_reviewers_can_publish(self):
        """Verify the publication endpoint rejects anonymous users and reporters."""
        self.assertEqual(self.client.post(AG_ROUTE).status_code, 403)
        self.login("reporter", "report")
        self.assertEqual(self.client.post(AG_ROUTE).status_code, 403)

    def test_unset_passwords_do_not_grant_access(self):
        """Check that empty passwords disable a role rather than allowing a blank login."""
        with patch.multiple(web, REVIEWER_PASS=None, REPORTER_PASS=None):
            for role in ("reviewer", "reporter"):
                self.client.post("/", data={"role": role})
                with self.client.session_transaction() as session:
                    self.assertNotIn("role", session)

    def test_rejected_submissions_preserve_the_csv(self):
        """Submit invalid fields and verify that the original file contents survive."""
        self.login("reporter", "report")
        for fields in ({"unknown": "value"}, {"town": ["first", "second"]}):
            with self.subTest(fields=fields):
                response = self.client.post("/submit", data={"incident_date": "2026-01-01", **fields})
                self.assertEqual(response.status_code, 400)
                self.assertFalse(self.csv.exists())

        for previous in [b"obsolete,incident_id\nprivate,TEST\n", b"camp,camp,incident_id\na,b,TEST",
                         b"camp,incident_id\na,TEST,extra", b'camp,incident_id\n"unclosed']:
            with self.subTest(previous=previous):
                self.csv.write_bytes(previous)
                response = self.client.post("/submit", data={"incident_date": "2026-01-01"})
                self.assertEqual(response.status_code, 409)
                self.assertEqual(self.csv.read_bytes(), previous)

    def test_existing_csv_is_widened_by_name_without_changing_old_values(self):
        """Append a report to an older column layout and compare the preserved values by header."""
        self.login("reporter", "report")
        # Legacy file: different order, fewer fields, BOM, quoted newline and no final newline.
        self.csv.write_bytes('\ufefftown,incident_id\r\n"Léiden,\nNL",FIRST'.encode("utf-8"))
        data = {"incident_id": "SECOND", "incident_date": "2026-01-01", "town": "Léiden"}
        self.assertEqual(self.client.post("/submit", data=data).status_code, 200)
        with self.csv.open(newline="", encoding="utf-8") as source:
            records = list(csv.DictReader(source))
        self.assertEqual([row["incident_id"] for row in records], ["FIRST", "SECOND"])
        self.assertEqual([row["town"] for row in records], ["Léiden,\nNL", "Léiden"])

    def test_busy_file_and_duplicate_id_preserve_existing_reports(self):
        """Exercise lock contention and duplicate IDs and verify that both leave the CSV intact."""
        self.login("reporter", "report")
        data = {"incident_id": "TEST", "incident_date": "2026-01-01"}
        self.assertEqual(self.client.post("/submit", data=data).status_code, 200)
        saved = self.csv.read_bytes()
        self.assertEqual(self.client.post("/submit", data=data).status_code, 409)
        self.csv.with_name(self.csv.name + ".lock").touch()
        data["incident_id"] = "NEXT"
        self.assertEqual(self.client.post("/submit", data=data).status_code, 409)
        self.assertEqual(self.csv.read_bytes(), saved)

    def test_invalid_releases_stop_before_allegrograph_upload(self):
        """Check validation responses and verify that no HTTP write occurs for invalid releases."""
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
        """Run capture, repeated publication and a correction; execute the outgoing SPARQL and check graph isolation."""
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
                # Execute the generated query itself to catch invalid SPARQL and accidental writes to other graphs.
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

    def test_ontology_browser_is_read_only_and_requires_a_separate_admin_login(self):
        """Verify role isolation and that browser access does not grant capture or publication rights."""
        with patch.object(web, "ADMIN_PASS", None):
            self.assertNotIn(b'value="admin"', self.client.get("/").data)
            self.client.post("/", data={"role": "admin", "password": ""})
            self.assertEqual(self.client.get("/ontology").status_code, 403)

        with patch.object(web, "ADMIN_PASS", "inspect"):
            for role, password in (("reporter", "report"), ("reviewer", "review")):
                self.login(role, password)
                self.assertEqual(self.client.get("/ontology").status_code, 403)
            self.client.post("/", data={"role": "admin", "password": "review"})
            self.assertEqual(self.client.get("/ontology").status_code, 403)
            self.login("admin", "inspect")
            response = self.client.get("/ontology")
            self.assertEqual(response.status_code, 200)
            self.assertIn(b"Ontology Browser", response.data)
            self.assertEqual(self.client.post("/ontology").status_code, 405)
            self.assertEqual(self.client.post("/submit").status_code, 403)
            self.assertEqual(self.client.post(AG_ROUTE).status_code, 403)
            self.assertEqual(self.client.get("/reviewer").status_code, 302)
            self.client.get("/logout")
            self.assertEqual(self.client.get("/ontology").status_code, 403)

    def test_only_admin_can_force_a_refresh_with_the_form_token(self):
        """Check status visibility and exercise the real refresh button's access checks."""
        with patch.object(web, "ADMIN_PASS", "inspect"):
            for role, password in (("reporter", "report"), ("reviewer", "review")):
                self.login(role, password)
                self.assertEqual(self.client.post("/ontology/refresh").status_code, 403)
            self.login("admin", "inspect")
            page = self.client.get("/ontology")
            for label in (b"Local file:", b"Git revision", b"Last successful download",
                          b"Last update check", b"Refresh model now"):
                self.assertIn(label, page.data)
            with self.client.session_transaction() as session:
                token = session["refresh_token"]
            with patch.object(web, "load_active_model", wraps=web.load_active_model) as load:
                self.assertEqual(self.client.post("/ontology/refresh", data={"token": "wrong"}).status_code, 403)
                load.assert_not_called()
                response = self.client.post("/ontology/refresh", data={"token": token})
                self.assertEqual(response.status_code, 200)
                load.assert_called_once_with(force=True)
            with patch.dict(os.environ, HDS_MODEL_SOURCE=str(self.csv.with_suffix(".missing"))):
                unavailable = self.client.post("/ontology/refresh", data={"token": token})
                self.assertEqual(unavailable.status_code, 422)
                self.assertIn(b"Refresh model now", unavailable.data)
            self.client.get("/logout")
            self.assertEqual(self.client.post("/ontology/refresh", data={"token": token}).status_code, 403)
