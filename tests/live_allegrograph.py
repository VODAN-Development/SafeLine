"""Run manually against an existing local test repository with synthetic data."""
import argparse
import csv
import io
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import UUID, uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cryptography.fernet import Fernet
from encrypted_csv import EncryptedCSV
from hds_mapping import ROOT
import app as web
import requests


def main(disposable_graph=None):
    """Exercise real HTTP publication to a local repository. Keep the two test graphs for restart checks only when disposable_graph is set."""
    if urlsplit(web.AG_BASE_URL or "").hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise SystemExit("Set AG_BASE_URL to the local test server.")
    if not all([web.AG_REPO, web.AG_USER, web.AG_PASSWORD]):
        raise SystemExit("Configure the local test repository and credentials.")
    url = web.AG_BASE_URL.rstrip("/").removesuffix("/webview") + "/repositories/" + web.AG_REPO
    if not __debug__:
        raise SystemExit("Run without Python optimization to enable the acceptance checks.")
    auth = (web.AG_USER, web.AG_PASSWORD)
    target = disposable_graph or "urn:safeline:test:" + uuid4().hex
    other = target + ":other"

    def query(sparql, results=False):
        """Send SPARQL to this test repository. Return decoded JSON for a query requesting results."""
        headers = {"Accept": "application/sparql-results+json"} if results else {}
        response = requests.post(url, data={"query": sparql, "infer": "false"}, headers=headers,
                                 auth=auth, timeout=20)
        response.raise_for_status()
        if results:
            return response.json()

    # The Flask test client calls real routes in this process. Only the CSV and
    # graph names are temporary; SPARQL updates go to the actual local server.
    # The reports are stored encrypted, so the test uses its own encrypted file with a new key.
    # Publishing also needs DEID_KEY (from .env, or set by run_local_allegrograph.py).
    with TemporaryDirectory() as temp, \
         patch.object(web, "_store", EncryptedCSV(Path(temp) / "test.csv.enc", Fernet.generate_key())), \
         patch.dict(os.environ, AG_RELEASE_GRAPH=target, SAFELINE_RELEASE_CSV="", HDS_MODEL_SOURCE="ontology/hds-cdm.ttl", SAFELINE_EXTENSION="", SAFELINE_DIRECT_MAPPING="", HDS_SHARED_SHAPES=""), \
         patch.dict(web.app.config, SECRET_KEY="synthetic-test"):
        aggregate = (ROOT / "queries/hds-incident-counts.rq").read_text(encoding="utf-8")
        client = web.app.test_client()
        # Set the role in a signed test session; access-control tests exercise the real login separately.
        with client.session_transaction() as session:
            session["role"] = "reporter"
        data = dict(incident_id="TEST-01", incident_date="2026-01-02",
                    violence_type="Sexual Assault", num_victims="2")
        assert client.post("/submit", data=data).status_code == 200
        with client.session_transaction() as session:
            session["role"] = "reviewer"
        try:
            query(f"INSERT DATA {{ GRAPH <{other}> {{ <{other}> a <{other}> }} }}")
            for correction, status, expected in [
                ({}, 200, 2), ({}, 200, 2), ({"num_victims": "3"}, 200, 3),
                ({"num_victims": "invalid"}, 422, 3),
                ({"num_victims": "9" * 68}, 422, 3),
                ({"num_victims": "3", "victim_age": "9999999"}, 422, 3),
            ]:
                if correction:
                    data.update(correction)
                    # Write the corrected report to the encrypted store
                    output = io.StringIO()
                    writer = csv.DictWriter(output, fieldnames=data)
                    writer.writeheader()
                    writer.writerow(data)
                    web._store.write_text(output.getvalue())
                response = client.post("/convert_and_upload_allegrograph")
                assert response.status_code == status, response.json
                # Read the count back from the server so a successful HTTP status alone cannot pass the test.
                result = query(aggregate, True)
                rows = [row for row in result["results"]["bindings"] if row["release"]["value"] == target]
                counts = [(int(row["incidents"]["value"]), int(row["victims"]["value"])) for row in rows]
                assert counts == [(1, expected)], counts
                print(f"HTTP {response.status_code}; incidents=1, victims={expected}", flush=True)
            assert query(f"ASK {{ GRAPH <{other}> {{ <{other}> a <{other}> }} }}", True)["boolean"]
        finally:
            # The disposable runner checks these same graphs again after restart.
            if disposable_graph is None:
                query(f"DROP SILENT GRAPH <{target}>; DROP SILENT GRAPH <{other}>")
    print("Local AllegroGraph release checks passed.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--disposable-run", type=UUID)
    args = parser.parse_args()
    if args.disposable_run:
        main("urn:safeline:test:" + args.disposable_run.hex)
    else:
        main()
