"""Exercise the reporting, review and administration pages through Flask."""
import csv
from datetime import date
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from cryptography.fernet import Fernet
from rdflib import Dataset, FOAF, Literal, RDF, URIRef

import app as web
from csv_reports_to_rdf import BASE, validated_graph
from deidentify import pseudonymise
from encrypted_csv import EncryptedCSV
from hds_mapping import HDS, ROOT, load_profile
from hds_model import DEFAULT_MODEL

PUBLISH = "/convert_and_upload_allegrograph"
RELEASE = URIRef("urn:test:release")
DEID_KEY = "d" * 64


class WebPipelineTest(unittest.TestCase):
    def setUp(self):
        """Use a private encrypted CSV, the bundled vocabulary and test credentials for each scenario."""
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.store = EncryptedCSV(self.folder / "reports.csv.enc", Fernet.generate_key())
        self.enterContext(patch.dict(os.environ, HDS_MODEL_SOURCE=str(DEFAULT_MODEL),
            HDS_MODEL_REFRESH_SECONDS="0", HDS_SHARED_SHAPES="",
            SAFELINE_DIRECT_MAPPING="", SAFELINE_RELEASE_CSV="", AG_RELEASE_GRAPH=str(RELEASE),
            DEID_KEY=DEID_KEY, SECRET_KEY="test-session-key"))
        self.enterContext(patch.multiple(web, _store=self.store, REPORTER_PASS="report",
            REVIEWER_PASS="review", ADMIN_PASS="inspect", AG_BASE_URL="http://127.0.0.1:1",
            AG_REPO="test", AG_USER="test", AG_PASSWORD="test"))
        self.enterContext(patch.dict(web.app.config, SECRET_KEY="test-session-key"))
        # The client keeps the signed login cookie across requests, as a browser would.
        # Its requests use https:// (PREFERRED_URL_SCHEME), which the Secure session cookie needs.
        self.client = web.app.test_client()

    def login(self, role, password):
        """Sign in through the public login page with the supplied test credentials."""
        response = self.client.post("/", data={"role": role, "password": password})
        self.assertEqual(response.status_code, 302)

    def test_plain_http_is_redirected_to_https(self):
        """Every plain-HTTP request, including a POST, is redirected; HTTPS responses set HSTS."""
        response = self.client.post("/", base_url="http://localhost",
                                    data={"role": "reporter", "password": "report"})
        self.assertEqual(response.status_code, 308)
        self.assertTrue(response.location.startswith("https://"))
        page = self.client.get("/")
        self.assertIn("max-age=", page.headers["Strict-Transport-Security"])

    def test_upload_to_a_remote_http_server_is_refused(self):
        """Credentials and the release never travel over plain HTTP outside this machine."""
        self.store.write_text("incident_id,num_victims\nONE,2\n")
        self.login("reviewer", "review")
        with patch.object(web, "AG_BASE_URL", "http://example.org:10035"), \
                patch.object(web.requests, "post") as upload:
            response = self.client.post(PUBLISH)
        self.assertEqual(response.status_code, 500)
        self.assertIn("https://", response.json["message"])
        upload.assert_not_called()

    def test_reports_are_encrypted_at_rest(self):
        """A submitted report is readable through the store but not in the file on disk."""
        self.login("reporter", "report")
        response = self.client.post("/submit", data={"org_id": "SECRETORG", "incident_date": "2026-01-02",
                                                     "town": "Hiddentown"})
        self.assertEqual(response.status_code, 200)
        incident_id = response.json["incident_id"]
        raw = self.store.path.read_bytes()
        self.assertNotIn(incident_id.encode(), raw)
        self.assertNotIn(b"Hiddentown", raw)
        self.assertIn(incident_id, self.store.read_text())

    def test_release_is_deidentified(self):
        """The outgoing SPARQL contains a pseudonym and generalised values only."""
        self.store.write_text("incident_id,town,victim_age,incident_date,date_received\n"
                              "REAL-ID,Hiddentown,23,2026-03-01,2026-05-01\n")
        self.login("reviewer", "review")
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
        os.environ["DEID_KEY"] = ""
        self.login("reviewer", "review")
        with patch.object(web.requests, "post") as upload:
            response = self.client.post(PUBLISH)
        self.assertEqual(response.status_code, 422)
        self.assertIn("DEID_KEY", response.json["message"])
        upload.assert_not_called()

    def test_reporting_and_review_require_the_correct_role(self):
        """A wrong password grants no access. Each signed-in role can only do its own work."""
        self.client.post("/", data={"role": "reviewer", "password": "wrong"})
        self.assertEqual(self.client.post(PUBLISH).status_code, 403)
        self.assertEqual(self.client.post("/submit").status_code, 403)
        self.login("reporter", "report")
        self.assertEqual(self.client.post(PUBLISH).status_code, 403)
        self.assertEqual(self.client.get("/reviewer").location, "/")
        self.login("reviewer", "review")
        self.assertEqual(self.client.get("/reviewer").status_code, 200)
        self.assertEqual(self.client.post("/submit").status_code, 403)

    def test_only_the_administrator_can_inspect_the_form_and_model(self):
        """The browser shows configured fields and the official vocabulary behind them."""
        self.assertEqual(self.client.get("/ontology").status_code, 403)
        self.login("reporter", "report")
        self.assertEqual(self.client.get("/ontology").status_code, 403)
        self.login("reviewer", "review")
        self.assertEqual(self.client.get("/ontology").status_code, 403)
        self.login("admin", "inspect")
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
        self.login("reporter", "report")
        page = self.client.get("/form")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Town of the incident", page.data)
        self.assertIn(b'<option value="Delft"', page.data)
        self.assertNotIn(b'name="camp"', page.data)

    def test_valid_submission_preserves_an_older_csv_record(self):
        """Save a new report next to an older report with a shorter, differently ordered header."""
        self.store.write_text("town,incident_id,pub_link\nLeiden,OLD,  \n")
        self.login("reporter", "report")
        response = self.client.post("/submit", data={
            "org_id": "KCEI", "incident_date": "2026-01-02", "pub_type": "Bulletin"
        })
        self.assertEqual(response.status_code, 200)
        # DictReader matches cells by column name, even after the header has grown.
        old, new = csv.DictReader(io.StringIO(self.store.read_text(), newline=""))
        self.assertEqual((old["incident_id"], old["town"]), ("OLD", "Leiden"))
        self.assertEqual((new["incident_id"], new["incident_date"]), (response.json["incident_id"], "2026-01-02"))
        self.assertRegex(new["incident_id"], r"^KCEI-\d{4}-0001$")
        self.assertTrue(new["date_recorded"])

        # Only the new report supplies a source. Check both the link and the document itself.
        # The release only contains pseudonyms, so look up the new report by its pseudonym.
        graph = validated_graph(self.store.read_text())
        new_id = pseudonymise(response.json["incident_id"], DEID_KEY.encode())
        document = URIRef(BASE + "publication_" + new_id)
        self.assertEqual(list(graph.subjects(RDF.type, FOAF.Document)), [document])
        self.assertEqual(list(graph.subject_objects(HDS.sourceDocument)), [(URIRef(BASE + new_id), document)])

    def test_invalid_submission_leaves_saved_reports_untouched(self):
        """The server rejects an age beyond the configured limit before it writes the CSV."""
        self.store.write_text("incident_id\nOLD\n")
        original = self.store.path.read_bytes()
        self.login("reporter", "report")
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
        self.login("reviewer", "review")
        with patch.object(web.requests, "post") as upload:
            response = self.client.post(PUBLISH)
            self.assertEqual(response.status_code, 422)
            self.assertIn("shared HDS SHACL", response.json["message"])
            upload.assert_not_called()

    def test_republishing_returns_one_incident_with_its_current_victim_count(self):
        """Execute the actual outgoing SPARQL and check the totals using the shipped reporting query."""
        self.login("reviewer", "review")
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

    # ---- generated incident IDs --------------------------------------------------------
    def submit(self, **data):
        return self.client.post("/submit", data={"incident_date": "2026-01-02", **data})

    def test_incident_id_is_not_on_the_form_and_cannot_be_supplied(self):
        self.login("reporter", "report")
        self.assertNotIn(b'name="incident_id"', self.client.get("/form").data)
        response = self.submit(incident_id="MY-OWN-ID")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.store.read_text(), "")

    def test_ids_count_per_organisation_and_never_reuse_a_deleted_number(self):
        year = date.today().year
        self.login("reporter", "report")
        ids = [self.submit(org_id=org).json["incident_id"] for org in ("KCEI", "KCEI", "Org 2", "")]
        self.assertEqual(ids, [f"KCEI-{year}-0001", f"KCEI-{year}-0002", f"ORG2-{year}-0001", f"SL-{year}-0001"])
        self.login("reviewer", "review")
        self.client.post(f"/reviewer/reports/KCEI-{year}-0002/delete")
        self.login("reporter", "report")
        self.assertEqual(self.submit(org_id="KCEI").json["incident_id"], f"KCEI-{year}-0002")

    # ---- editing and deleting ------------------------------------------------------------
    def test_reviewer_edits_a_report_but_not_its_id_or_recorded_date(self):
        self.store.write_text("incident_id,date_recorded,town,victim_age,incident_date\n"
                              "A-1,2026-01-05,Leiden,30,2026-01-01\n")
        self.login("reviewer", "review")
        page = self.client.get("/reviewer/reports/A-1/edit")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b'value="Leiden"', page.data)
        response = self.client.post("/reviewer/reports/A-1/edit",
                                    data={"town": "Delft", "incident_date": "2026-01-02"})
        self.assertEqual(response.status_code, 200, response.json)
        (row,) = csv.DictReader(io.StringIO(self.store.read_text(), newline=""))
        self.assertEqual((row["incident_id"], row["date_recorded"]), ("A-1", "2026-01-05"))
        self.assertEqual((row["town"], row["incident_date"]), ("Delft", "2026-01-02"))
        # A field left blank on the form is cleared.
        self.assertEqual(row["victim_age"], "")

    def test_invalid_edit_and_id_change_leave_the_report_untouched(self):
        self.store.write_text("incident_id,incident_date\nA-1,2026-01-01\n")
        original = self.store.path.read_bytes()
        self.login("reviewer", "review")
        bad_age = self.client.post("/reviewer/reports/A-1/edit", data={"incident_date": "2026-01-02", "victim_age": "131"})
        self.assertEqual(bad_age.status_code, 400)
        new_id = self.client.post("/reviewer/reports/A-1/edit", data={"incident_date": "2026-01-02", "incident_id": "B-2"})
        self.assertEqual(new_id.status_code, 400)
        self.assertEqual(self.store.path.read_bytes(), original)
        self.assertEqual(self.client.get("/reviewer/reports/NOPE/edit").status_code, 404)

    def test_reviewer_deletes_a_report(self):
        self.store.write_text("incident_id,town\nA-1,Leiden\nB-2,Delft\n")
        self.login("reviewer", "review")
        self.assertEqual(self.client.post("/reviewer/reports/A-1/delete").status_code, 200)
        self.assertEqual(self.client.post("/reviewer/reports/A-1/delete").status_code, 404)
        rows = list(csv.DictReader(io.StringIO(self.store.read_text(), newline="")))
        self.assertEqual([r["incident_id"] for r in rows], ["B-2"])

    def test_only_the_reviewer_can_edit_or_delete(self):
        self.store.write_text("incident_id,incident_date\nA-1,2026-01-01\n")
        original = self.store.path.read_bytes()
        self.login("reporter", "report")
        self.assertEqual(self.client.get("/reviewer/reports/A-1/edit").location, "/")
        self.assertEqual(self.client.post("/reviewer/reports/A-1/edit", data={"incident_date": "2026-01-02"}).status_code, 403)
        self.assertEqual(self.client.post("/reviewer/reports/A-1/delete").status_code, 403)
        self.assertEqual(self.store.path.read_bytes(), original)

    def test_a_deleted_report_disappears_from_the_next_release(self):
        """Publishing replaces the whole named graph, so a deleted report is removed from AllegroGraph too."""
        self.store.write_text("incident_id,num_victims\nKEEP,1\nGONE,2\n")
        self.login("reviewer", "review")
        self.client.post("/reviewer/reports/GONE/delete")
        with patch.object(web.requests, "post") as upload:
            upload.return_value.status_code = 204
            self.assertEqual(self.client.post(PUBLISH).status_code, 200)
        update = upload.call_args.kwargs["data"]["query"]
        self.assertIn("CLEAR SILENT GRAPH", update)
        self.assertIn(pseudonymise("KEEP", DEID_KEY.encode()), update)
        self.assertNotIn(pseudonymise("GONE", DEID_KEY.encode()), update)
