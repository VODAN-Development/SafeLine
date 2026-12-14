"""Shared setup for the Flask tests: private encrypted stores, test settings and one account per role."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from cryptography.fernet import Fernet
from rdflib import URIRef

import app as web
from encrypted_csv import EncryptedCSV
from hds_model import DEFAULT_MODEL
from reviews import append_review
from users import UserStore

PUBLISH = "/convert_and_upload_allegrograph"
RELEASE = URIRef("urn:test:release")
DEID_KEY = "d" * 64
PASSWORD = "correct-horse-battery"

# One account per role. Collector and reviewer share an organisation, so the
# reviewer can also be chosen as record author.
ACCOUNTS = {
    "carla": (["collector"], "ORG-1"),
    "colin": (["collector"], "ORG-1"),
    "rita": (["reviewer"], "ORG-1"),
    "ruben": (["reviewer"], "ORG-1"),
    "stan": (["steward"], "ORG-1"),
    "anna": (["analyst"], ""),
    "adam": (["admin"], ""),
    "otto": (["collector"], "ORG-2"),
}


class WebTestCase(unittest.TestCase):
    def setUp(self):
        """Use private encrypted files, the bundled vocabulary and test accounts for each scenario."""
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        key = Fernet.generate_key()
        self.store = EncryptedCSV(self.folder / "reports.csv.enc", key)
        self.reviews = EncryptedCSV(self.folder / "reviews.csv.enc", key)
        self.users = UserStore(str(self.folder / "users.json"))
        for name, (roles, org) in ACCOUNTS.items():
            self.users.add(name, PASSWORD, roles, org_id=org)
        self.enterContext(patch.dict(os.environ, HDS_MODEL_SOURCE=str(DEFAULT_MODEL),
            HDS_MODEL_REFRESH_SECONDS="0", HDS_SHARED_SHAPES="", SAFELINE_EXTENSION="",
            SAFELINE_DIRECT_MAPPING="", SAFELINE_RELEASE_CSV="", AG_RELEASE_GRAPH=str(RELEASE),
            DEID_KEY=DEID_KEY, SECRET_KEY="test-session-key"))
        self.enterContext(patch.multiple(web, _store=self.store, _review_store=self.reviews, USERS=self.users,
            AG_BASE_URL="http://127.0.0.1:1", AG_REPO="test", AG_USER="test", AG_PASSWORD="test"))
        self.enterContext(patch.dict(web.app.config, SECRET_KEY="test-session-key"))
        # The client keeps the signed login cookie across requests, as a browser would.
        # Its requests use https:// (PREFERRED_URL_SCHEME), which the Secure session cookie needs.
        self.client = web.app.test_client()

    def login(self, username, password=PASSWORD):
        """Sign in through the public login page."""
        response = self.client.post("/", data={"username": username, "password": password})
        self.assertEqual(response.status_code, 302)

    def verify(self, *incident_ids, reviewer="rita"):
        """Mark reports as verified, as a reviewer would."""
        for incident_id in incident_ids:
            append_review(self.reviews, incident_id, "verified", "", reviewer)
