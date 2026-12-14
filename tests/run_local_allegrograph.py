"""Run the SafeLine acceptance test in a disposable, loopback-only Docker container."""
import os
from pathlib import Path
import secrets
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from uuid import uuid4

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deidentify import pseudonymise

IMAGE = "franzinc/agraph:v9.0.3"
LIVE_TEST = Path(__file__).with_name("live_allegrograph.py").resolve()


def docker(*args, **kwargs):
    """Run one Docker command and return its completed process. Forward options such as output capture."""
    return subprocess.run(["docker", *args], check=True, text=True, **kwargs)


def local_address(name):
    """Return this test container's loopback URL, including Docker's assigned host port."""
    # Publishing without a host port lets the OS pick a free port, also after a restart.
    address = docker("port", name, "10035/tcp", capture_output=True).stdout.strip()
    if not address.startswith("127.0.0.1:"):
        raise RuntimeError("Expected a loopback-only port binding")
    return "http://" + address


def wait_for_server(session, base):
    """Poll the version endpoint using session and return the first successful HTTP response before the deadline."""
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        try:
            version = session.get(base + "/version", timeout=3)
            if version.ok:
                return version
        except (requests.ConnectionError, requests.Timeout):
            pass
        time.sleep(1)
    raise RuntimeError("AllegroGraph did not become ready within 120 seconds")


def main():
    """Start an isolated test server, run the live release checks, verify restart persistence and remove the test container."""
    context = docker("context", "show", capture_output=True).stdout.strip()
    endpoint = docker("context", "inspect", context, "--format",
                      "{{.Endpoints.docker.Host}}", capture_output=True).stdout.strip()
    host = os.environ.get("DOCKER_HOST") or endpoint
    if not all(address.startswith(("unix://", "npipe://")) for address in (host, endpoint)):
        raise SystemExit("Select a local Docker Desktop or Unix-socket context.")
    # Use a fresh name and random credentials so this test never reuses the permanent development repository.
    name = "safeline-test-" + uuid4().hex
    user = "safelinetest"
    password = secrets.token_urlsafe(32)
    env = dict(os.environ, AGRAPH_SUPER_USER=user, AGRAPH_SUPER_PASSWORD=password)
    docker("run", "--detach", "--name", name, "--publish", "127.0.0.1::10035",
           "--shm-size", "2g", "-e", "AGRAPH_SUPER_USER", "-e", "AGRAPH_SUPER_PASSWORD",
           IMAGE, env=env)
    try:
        base = local_address(name)
        session = requests.Session()
        session.trust_env = False
        session.auth = (user, password)
        version = wait_for_server(session, base)
        print("AllegroGraph:", version.text.strip(), flush=True)
        repo = "safeline-test"
        session.put(base + "/repositories/" + repo, params={"override": "false"}, timeout=30).raise_for_status()
        # A new de-identification key for this test run, so we know which pseudonym TEST-01 gets
        deid_key = secrets.token_hex(32)
        test_env = dict(os.environ, AG_BASE_URL=base, AG_REPO=repo, AG_USER=user, AG_PASSWORD=password,
                        DEID_KEY=deid_key,
                        NO_PROXY="127.0.0.1,localhost", no_proxy="127.0.0.1,localhost", PYTHONOPTIMIZE="")
        # Run the Flask acceptance test outside the project directory so a developer's reports.csv is never used.
        with TemporaryDirectory() as work:
            run_id = uuid4()
            subprocess.run([sys.executable, str(LIVE_TEST), "--disposable-run", str(run_id)],
                           cwd=work, env=test_env, check=True)
        docker("restart", name)
        # Docker can assign a different ephemeral host port on restart.
        base = local_address(name)
        wait_for_server(session, base)
        target = "urn:safeline:test:" + run_id.hex
        other = target + ":other"
        # The release does not contain TEST-01 itself, only its pseudonym
        incident_id = pseudonymise("TEST-01", deid_key.encode())
        query = f"""
            PREFIX safeline: <urn:safeline:extension:>
            PREFIX hds: <https://vodan-development.github.io/HDS-Centralized-Common-Data-Model/hds-cdm.ttl#>
            ASK {{
              GRAPH <{target}> {{
                <http://fieldlab2.org/data/{incident_id}> a hds:Incident ;
                    hds:victimCount 3 ; safeline:violenceType "Sexual Assault" .
              }}
              GRAPH <{other}> {{ <{other}> a <{other}> }}
            }}
        """
        # ASK returns a boolean. Check both the corrected graph and the independent marker after restarting Docker.
        result = session.post(f"{base}/repositories/{repo}", data={"query": query, "infer": "false"},
                              headers={"Accept": "application/sparql-results+json"}, timeout=20)
        result.raise_for_status()
        if not result.json()["boolean"]:
            raise RuntimeError("Corrected release or isolation marker missing after restart")
        print("Corrected release and separate graph survived the container restart.")
    finally:
        docker("rm", "--force", "--volumes", name)


if __name__ == "__main__":
    main()
