"""System roles, permissions, review workflow and provenance (R4.1). Synthetic data only."""
import csv
import io
import json
from unittest.mock import patch

import app as web
from reviews import append_review, latest_reviews
from roles import check_role_combination
from users import UserError, UserStore
from web_base import PASSWORD, PUBLISH, WebTestCase

REPORT = {"incident_date": "2026-03-14", "violence_type": "Rape", "country": "Testland",
          "state": "North Province", "victim_age": "16", "victim_gender": "Female"}


class RoleTest(WebTestCase):
    def submit(self, **extra):
        return self.client.post("/submit", data={**REPORT, **extra})

    def stored(self):
        return list(csv.DictReader(io.StringIO(self.store.read_text(), newline="")))

    def review(self, incident_id, status, comment=""):
        return self.client.post(f"/reports/{incident_id}/review", data={"status": status, "comment": comment})

    # ---- accounts and sign-in ----------------------------------------------
    def test_wrong_password_and_inactive_account_are_rejected(self):
        self.assertEqual(self.client.post("/", data={"username": "carla", "password": "nope"}).status_code, 401)
        self.users.set_active("carla", False)
        self.assertEqual(self.client.post("/", data={"username": "carla", "password": PASSWORD}).status_code, 401)

    def test_deactivation_takes_effect_immediately(self):
        self.login("carla")
        self.assertEqual(self.client.get("/form").status_code, 200)
        self.users.set_active("carla", False)
        self.assertEqual(self.client.get("/form").location, "/")

    def test_users_land_on_their_own_page(self):
        expected = {"carla": "/form", "rita": "/reports", "stan": "/reports", "anna": "/analysis",
                    "adam": "/admin/users"}
        for username, page in expected.items():
            self.client.get("/logout")
            response = self.client.post("/", data={"username": username, "password": PASSWORD})
            self.assertEqual(response.location, page, username)

    def test_page_access_per_role(self):
        pages = ["/form", "/reports", "/analysis", "/admin/users"]
        allowed = {"carla": {"/form", "/reports"}, "rita": {"/reports"}, "stan": {"/reports", "/analysis"},
                   "anna": {"/analysis"}, "adam": {"/admin/users"}}
        for username, ok in allowed.items():
            self.login(username)
            for page in pages:
                status = self.client.get(page).status_code
                self.assertEqual(status, 200 if page in ok else 403, f"{username} {page}")

    def test_reviewer_and_steward_cannot_be_combined(self):
        self.assertIsNotNone(check_role_combination(["reviewer", "steward"]))
        self.assertIsNone(check_role_combination(["collector", "reviewer"]))
        with self.assertRaises(UserError):
            self.users.add("both", PASSWORD, ["reviewer", "steward"])

    def test_passwords_are_hashed(self):
        raw = (self.folder / "users.json").read_text()
        self.assertNotIn(PASSWORD, raw)

    def test_empty_users_file_means_no_accounts(self):
        empty = self.folder / "empty.json"
        empty.write_text("")
        self.assertTrue(UserStore(str(empty)).is_empty())

    # ---- provenance --------------------------------------------------------
    def test_entered_by_and_org_come_from_login(self):
        self.login("carla")
        self.assertEqual(self.submit(org_id="FAKE-ORG").status_code, 200)
        row = self.stored()[0]
        self.assertEqual((row["entered_by"], row["authored_by"], row["org_id"]), ("carla", "carla", "ORG-1"))
        self.assertTrue(row["entered_at"])

    def test_form_cannot_set_entered_by(self):
        self.login("carla")
        response = self.submit(entered_by="someone-else")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.store.read_text(), "")

    def test_author_can_be_colleague_but_not_outsider(self):
        self.login("carla")
        self.assertEqual(self.submit(incident_id="A", authored_by="rita").status_code, 200)
        self.assertEqual(self.submit(incident_id="B", authored_by="otto").status_code, 400)
        self.assertEqual(self.submit(incident_id="C", authored_by="anna").status_code, 400)
        self.assertEqual([r["authored_by"] for r in self.stored()], ["rita"])

    def test_collector_sees_only_own_reports(self):
        self.login("carla")
        self.submit(incident_id="MINE")
        self.login("colin")
        self.submit(incident_id="THEIRS")
        page = self.client.get("/reports").data
        self.assertIn(b"THEIRS", page)
        self.assertNotIn(b"MINE", page)

    # ---- review workflow ---------------------------------------------------
    def test_reviewer_cannot_review_own_record(self):
        self.login("carla")
        self.submit(incident_id="R1", authored_by="rita")
        self.login("rita")
        self.assertEqual(self.review("R1", "verified").status_code, 403)
        self.login("ruben")
        self.assertEqual(self.review("R1", "verified").status_code, 200)
        self.assertEqual(latest_reviews(self.reviews)["R1"]["reviewed_by"], "ruben")

    def test_correction_needs_comment_and_reviews_are_encrypted(self):
        self.login("carla")
        self.submit(incident_id="R2")
        self.login("rita")
        self.assertEqual(self.review("R2", "needs_correction").status_code, 400)
        self.assertEqual(self.review("R2", "needs_correction", "Secret detail wrong").status_code, 200)
        self.assertNotIn(b"Secret detail", self.reviews.path.read_bytes())
        self.assertEqual(latest_reviews(self.reviews)["R2"]["status"], "needs_correction")

    def test_collector_cannot_review(self):
        self.login("carla")
        self.submit(incident_id="R3")
        self.assertEqual(self.review("R3", "verified").status_code, 403)

    # ---- release -----------------------------------------------------------
    def test_only_verified_reports_are_released(self):
        self.store.write_text("incident_id,num_victims\nGOOD,1\nPENDING,2\nBAD,3\n")
        self.verify("GOOD", "BAD")
        append_review(self.reviews, "BAD", "rejected", "Duplicate", "ruben")
        self.login("stan")
        with patch.object(web.requests, "post") as upload:
            upload.return_value.status_code = 204
            response = self.client.post(PUBLISH)
        self.assertEqual(response.status_code, 200, response.json)
        self.assertIn("1 verified", response.json["message"])
        update = upload.call_args.kwargs["data"]["query"]
        self.assertIn('"1"', update)
        self.assertNotIn('"2"', update)
        self.assertNotIn('"3"', update)

    def test_nothing_is_released_without_verified_reports(self):
        self.store.write_text("incident_id,num_victims\nPENDING,2\n")
        self.login("stan")
        with patch.object(web.requests, "post") as upload:
            response = self.client.post(PUBLISH)
        self.assertEqual(response.status_code, 422)
        upload.assert_not_called()

    # ---- analysis ----------------------------------------------------------
    def test_small_counts_suppressed_and_unverified_excluded(self):
        rows = "".join(f"V{i},Rape,2026-03-0{i % 9 + 1},North\n" for i in range(6)) + "U1,Other,2026-03-01,South\n"
        self.store.write_text("incident_id,violence_type,incident_date,state\n" + rows)
        self.verify(*[f"V{i}" for i in range(6)])
        self.login("anna")
        page = self.client.get("/analysis").data.decode()
        self.assertIn("Verified incidents: 6", page)
        self.assertNotIn("South", page)
        self.assertNotIn("V1", page)
        self.assertIn("2026-03", page)

    def test_small_total_is_shown_as_less_than_five(self):
        self.store.write_text("incident_id,state\nV1,North\n")
        self.verify("V1")
        self.login("anna")
        self.assertIn("Verified incidents: &lt;5", self.client.get("/analysis").data.decode())

    # ---- administration ----------------------------------------------------
    def test_admin_creates_user_and_changes_roles(self):
        self.login("adam")
        self.client.post("/admin/users", data={"action": "add", "username": "nina", "password": PASSWORD,
                                               "roles": ["collector"], "org_id": "ORG-1"})
        self.assertEqual(self.users.get("nina")["roles"], ["collector"])
        self.client.post("/admin/users", data={"action": "set_roles", "username": "nina",
                                               "roles": ["collector", "reviewer"]})
        self.assertEqual(self.users.get("nina")["roles"], ["collector", "reviewer"])
        page = self.client.post("/admin/users", data={"action": "set_roles", "username": "nina",
                                                      "roles": ["reviewer", "steward"]}).data
        self.assertIn(b"separation of duties", page)

    def test_admin_cannot_lock_themselves_out(self):
        self.login("adam")
        self.client.post("/admin/users", data={"action": "deactivate", "username": "adam"})
        self.client.post("/admin/users", data={"action": "set_roles", "username": "adam", "roles": ["analyst"]})
        user = self.users.get("adam")
        self.assertTrue(user["active"])
        self.assertEqual(user["roles"], ["admin"])

    def test_admin_cannot_see_reports(self):
        self.login("adam")
        self.assertEqual(self.client.get("/reports").status_code, 403)
        self.assertEqual(self.client.get("/analysis").status_code, 403)
