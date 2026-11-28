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

IMAGE = "franzinc/agraph:v9.0.3"
LIVE_TEST = Path(__file__).with_name("live_allegrograph.py").resolve()


def docker(*args, **kwargs):
    return subprocess.run(["docker", *args], check=True, text=True, **kwargs)


def main():
    context = docker("context", "show", capture_output=True).stdout.strip()
    endpoint = docker("context", "inspect", context, "--format",
                      "{{.Endpoints.docker.Host}}", capture_output=True).stdout.strip()
    host = os.environ.get("DOCKER_HOST") or endpoint
    if not all(address.startswith(("unix://", "npipe://")) for address in (host, endpoint)):
        raise SystemExit("Select a local Docker Desktop or Unix-socket context.")
    name = "safeline-test-" + uuid4().hex
    user = "safelinetest"
    password = secrets.token_urlsafe(32)
    env = dict(os.environ, AGRAPH_SUPER_USER=user, AGRAPH_SUPER_PASSWORD=password)
    docker("run", "--detach", "--name", name, "--publish", "127.0.0.1::10035",
           "--shm-size", "2g", "-e", "AGRAPH_SUPER_USER", "-e", "AGRAPH_SUPER_PASSWORD",
           IMAGE, env=env)
    try:
        address = docker("port", name, "10035/tcp", capture_output=True).stdout.strip()
        if not address.startswith("127.0.0.1:"):
            raise RuntimeError("Expected a loopback-only port binding")
        base = "http://" + address
        session = requests.Session()
        session.trust_env = False
        session.auth = (user, password)
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            try:
                version = session.get(base + "/version", timeout=3)
                if version.ok:
                    break
            except requests.ConnectionError:
                pass
            time.sleep(1)
        else:
            raise RuntimeError("AllegroGraph did not become ready within 120 seconds")
        print("AllegroGraph:", version.text.strip(), flush=True)
        repo = "safeline-test"
        session.put(base + "/repositories/" + repo, params={"override": "false"}, timeout=30).raise_for_status()
        test_env = dict(os.environ, AG_BASE_URL=base, AG_REPO=repo, AG_USER=user, AG_PASSWORD=password,
                        NO_PROXY="127.0.0.1,localhost", no_proxy="127.0.0.1,localhost", PYTHONOPTIMIZE="")
        with TemporaryDirectory() as work:
            subprocess.run([sys.executable, str(LIVE_TEST)], cwd=work, env=test_env, check=True)
    finally:
        docker("rm", "--force", "--volumes", name)


if __name__ == "__main__":
    main()
