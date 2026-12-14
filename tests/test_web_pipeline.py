"""Exercise the reporting, review and administration pages through Flask."""
import csv
import io
import json
import os
from unittest.mock import patch

from rdflib import Dataset, Literal

import app as web
from deidentify import pseudonymise
from hds_mapping import ROOT, load_profile
from hds_model import DEFAULT_MODEL
from web_base import DEID_KEY, PUBLISH, RELEASE, WebTestCase


class WebPipelineTest(WebTestCase):
    def test_plain_http_is_redirected_to_https(self):
        """Every plain-HTTP request, including a POST, is redirected; HTTPS responses set HSTS."""
        response = self.client.post("/", base_url="http://localhost",
                                    data={"username": "carla", "password": "x"})
        self.assertEqual(response.status_code, 308)
        self.assertTrue(response.location.startswith("https://"))
        page = self.client.get("/")
        self.assertIn("max-age=", page.headers["Strict-Transport-Security"])

    def test_upload_to_a_remote_http_server_is_refused(self):
        """Credentials and the release never travel over plain HTTP outside this machine."""
        self.store.write_text("incident_id,num_victims\nONE,2\n")
        self.verify("ONE")
        self.login("stan")
        with patch.object(web, "AG_BASE_URL", "http://example.org:10035"), \
                patch.object(web.requests, "post") as upload:
            response = self.client.post(PUBLISH)
        self.assertEqual(response.status_code, 500)
        self.assertIn("https://", response.json["message"])
        upload.assert_not_called()

    def test_reports_are_encrypted_at_rest(self):
        """A submitted report is readable through the store but not in the file on disk."""
        self.login("carla")
        response = self.client.post("/submit", data={"incident_id": "SECRET-ID", "incident_date": "2026-01-02",
                                                     "town": "Hiddentown"})
        self.assertEqual(response.status_code, 200)
        raw = self.store.path.read_bytes()
        self.assertNotIn(b"SECRET-ID", raw)
        self.assertNotIn(b"Hiddentown", raw)
        self.assertIn("SECRET-ID", self.store.read_text())

    def test_release_is_deidentified(self):
        """The outgoing SPARQL contains a pseudonym and generalised values only."""
        self.store.write_text("incident_id,town,victim_age,incident_date,date_received\n"
                              "REAL-ID,Hiddentown,23,2026-03-01,2026-05-01\n")
        self.verify("REAL-ID")
        self.login("stan")
        with patch.object(web.requests, "post") as upload:
            upload.return_value.status_code = 204
            self.assertEqual(self.client.post(PUBLISH).status_code, 200)
        update = upload.call_args.kwargs["data"]["query"]
        for value in ("REAL-ID", "Hiddentown", "2026-03-01", "2026-05-01", '"23"'):
            self.assertNotIn(value, update)
        self.assertIn(pseudonymise("REAL-ID", DEID_KEY.encode()), update)
        self.assertIn('"18-24"', update)
        self.assertIn('"2026-03"^^<http://www.w3.org/2001/XMLSchema#gYearMonth>', update)
        self.assertIn('"1-6 months"', update)

    def test_release_is_refused_without_a_deidentification_key(self):
        self.store.write_text("incident_id,num_victims\nONE,2\n")
        self.verify("ONE")
        os.environ["DEID_KEY"] = ""
        self.login("stan")
        with patch.object(web.requests, "post") as upload:
            response = self.client.post(PUBLISH)
        self.assertEqual(response.status_code, 422)
        self.assertIn("DEID_KEY", response.json["message"])
        upload.assert_not_called()

    def test_reporting_and_release_require_the_correct_role(self):
        """A wrong password grants no access. Each signed-in role can only do its own work."""
        self.client.post("/", data={"username": "stan", "password": "wrong"})
        self.assertEqual(self.client.post(PUBLISH).status_code, 401)
        self.assertEqual(self.client.post("/submit").status_code, 401)
        self.login("carla")
        self.assertEqual(self.client.post(PUBLISH).status_code, 403)
        self.assertEqual(self.client.get("/reports").status_code, 200)
        self.login("rita")
        self.assertEqual(self.client.get("/reviewer").location, "/reports")
        self.assertEqual(self.client.get("/reports").status_code, 200)
        self.assertEqual(self.client.post("/submit").status_code, 403)
        # Reviewers verify; only the data steward releases (separation of duties).
        self.assertEqual(self.client.post(PUBLISH).status_code, 403)

    def test_only_the_administrator_can_inspect_the_form_and_model(self):
        """The browser shows configured fields and the official vocabulary behind them."""
        self.assertEqual(self.client.get("/ontology").location, "/")
        self.login("carla")
        self.assertEqual(self.client.get("/ontology").status_code, 403)
        self.login("rita")
        self.assertEqual(self.client.get("/ontology").status_code, 403)
        self.login("adam")
        page = self.client.get("/ontology")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Victim age", page.data)
        self.assertIn(b"Shared HDS CDM", page.data)
        self.assertIn(b"skos:ConceptScheme", page.data)
        self.assertEqual(self.client.post(PUBLISH).status_code, 403)

    def test_form_displays_fields_selected_in_json(self):
        """Edit a temporary copy of direct-hds.json and inspect the resulting reporter page."""
        profile = load_profile()
        profile["fields"]["town"]["title"] = "Town of the incident"
        profile["fields"]["town"]["enum"] = ["Leiden", "Delft"]
        profile["fields"]["camp"]["visible"] = False
        path = self.folder / "direct-hds.json"
        path.write_text(json.dumps(profile), encoding="utf-8")
        os.environ["SAFELINE_DIRECT_MAPPING"] = str(path)
        self.login("carla")
        page = self.client.get("/form")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Town of the incident", page.data)
        self.assertIn(b'<option value="Delft"', page.data)
        self.assertNotIn(b'name="camp"', page.data)

    def test_valid_submission_preserves_an_older_csv_record(self):
        """Save a new report next to an older report with a shorter, differently ordered header."""
        self.store.write_text("town,incident_id\nLeiden,OLD\n")
        self.login("carla")
        response = self.client.post("/submit", data={"incident_id": "NEW", "incident_date": "2026-01-02"})
        self.assertEqual(response.status_code, 200)
        # DictReader matches cells by column name, even after the header has grown.
        old, new = csv.DictReader(io.StringIO(self.store.read_text(), newline=""))
        self.assertEqual((old["incident_id"], old["town"]), ("OLD", "Leiden"))
        self.assertEqual((new["incident_id"], new["incident_date"]), ("NEW", "2026-01-02"))
        self.assertTrue(new["date_recorded"])

    def test_invalid_submission_leaves_saved_reports_untouched(self):
        """The server rejects an age beyond the configured limit before it writes the CSV."""
        self.store.write_text("incident_id\nOLD\n")
        original = self.store.path.read_bytes()
        self.login("carla")
        response = self.client.post("/submit", data={"incident_date": "2026-01-02", "victim_age": "131"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("Victim age", " ".join(response.json["errors"]))
        self.assertEqual(self.store.path.read_bytes(), original)

    def test_shared_shacl_can_block_an_otherwise_valid_release(self):
        """Apply a stricter shared rule to valid CSV and verify that no upload leaves SafeLine."""
        model = self.folder / "hds-cdm.ttl"
        model.write_bytes(DEFAULT_MODEL.read_bytes())
        shared = DEFAULT_MODEL.with_name("hds-cdm-shapes.ttl").read_text(encoding="utf-8")
        # This shape limits the victim count to two. The regular input configuration accepts three.
        rule = "shapes:Limit sh:targetClass hds:Incident ; sh:property [ sh:path hds:victimCount ; sh:maxInclusive 2 ] ."
        model.with_name("hds-cdm-shapes.ttl").write_text(shared + "\n" + rule, encoding="utf-8")
        os.environ["HDS_MODEL_SOURCE"] = str(model)
        self.store.write_text("incident_id,num_victims\nONE,3\n")
        self.verify("ONE")
        self.login("stan")
        with patch.object(web.requests, "post") as upload:
            response = self.client.post(PUBLISH)
            self.assertEqual(response.status_code, 422)
            self.assertIn("shared HDS SHACL", response.json["message"])
            upload.assert_not_called()

    def test_republishing_returns_one_incident_with_its_current_victim_count(self):
        """Execute the actual outgoing SPARQL and check the totals using the shipped reporting query."""
        self.verify("ONE")
        self.login("stan")
        store = Dataset()
        query = (ROOT / "queries/hds-incident-counts.rq").read_text(encoding="utf-8")
        with patch.object(web.requests, "post") as upload:
            upload.return_value.status_code = 204
            # Publish, repeat the same release and then correct its count. The old count must disappear.
            for count in (2, 2, 3):
                self.store.write_text(f"incident_id,num_victims\nONE,{count}\n")
                self.assertEqual(self.client.post(PUBLISH).status_code, 200)
                upload.assert_called_once()
                store.update(upload.call_args.kwargs["data"]["query"])
                self.assertEqual(list(store.query(query)), [(RELEASE, Literal(1), Literal(count))])
                upload.reset_mock()
