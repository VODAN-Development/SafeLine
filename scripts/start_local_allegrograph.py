"""Start or reuse the persistent loopback-only SafeLine development repository."""
import os
from pathlib import Path
import re
import subprocess
import time
from urllib.parse import urlsplit

from dotenv import dotenv_values
import requests

ROOT = Path(__file__).resolve().parents[1]
NAME = "safeline-dev-agraph"


def ensure_repository(session, base, repo):
    """Poll the authenticated server at base and create repo when absent. Raise on timeout or configuration errors."""
    url = base + "/repositories"
    # A container can be running before the HTTP server is ready; monotonic time is unaffected by clock corrections.
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        try:
            response = session.get(url, headers={"Accept": "application/json"}, timeout=3,
                                   allow_redirects=False)
            if response.status_code == 200:
                break
            if response.status_code < 500:
                raise ValueError(f"Repository listing returned HTTP {response.status_code}. Check .env credentials.")
        except (requests.ConnectionError, requests.Timeout):
            pass
        time.sleep(1)
    else:
        raise ValueError(f"AllegroGraph did not become ready. Check docker logs {NAME}.")

    for entry in response.json():
        if entry["id"] == repo:
            return
    # override=false preserves repositories created by a previous session.
    created = session.put(f"{url}/{repo}", params={"override": "false"}, timeout=30,
                          allow_redirects=False)
    if not 200 <= created.status_code < 300:
        raise ValueError(f"Repository creation returned HTTP {created.status_code}.")


def main():
    """Read the project .env and start the persistent development repository with its named volumes."""
    config = dotenv_values(ROOT / ".env")
    for key in ("AG_BASE_URL", "AG_USER", "AG_PASSWORD", "AG_REPO"):
        if not config.get(key):
            raise ValueError(f"Set {key} in the project .env file.")
    # urlsplit separates host, port and path and checks that the port is numeric and in range.
    address = urlsplit(config["AG_BASE_URL"])
    if address.scheme != "http" or address.hostname not in ("localhost", "127.0.0.1") or not address.port:
        raise ValueError("Use http://127.0.0.1:PORT or http://localhost:PORT for AG_BASE_URL.")
    port = address.port
    base = f"http://127.0.0.1:{port}"
    repo = config["AG_REPO"]
    if not re.fullmatch(r"[A-Za-z0-9_-]+", repo):
        raise ValueError("Use letters, digits, underscores or hyphens in the development repository name.")
    # Docker contexts may point at a remote machine. Only launch against a local Unix socket or Windows pipe.
    endpoint = os.environ.get("DOCKER_HOST")
    context = ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"]
    selected = subprocess.check_output(context, text=True).strip()
    for host in (selected, endpoint or selected):
        if not host.startswith(("unix://", "npipe:////./pipe/")):
            raise ValueError("Select a local Docker Engine or Docker Desktop context.")
    # Compose starts or reuses the service and its named volumes. Pass secrets in the environment.
    environment = dict(os.environ, SAFELINE_DEV_PORT=str(port), AG_USER=config["AG_USER"], AG_PASSWORD=config["AG_PASSWORD"])
    subprocess.run(["docker", "compose", "-f", str(ROOT / "compose.yaml"), "up", "-d"],
                   env=environment, cwd=ROOT, check=True)
    with requests.Session() as session:
        # Connect directly to loopback even if the operating system defines an HTTP proxy.
        session.trust_env = False
        session.auth = (config["AG_USER"], config["AG_PASSWORD"])
        ensure_repository(session, base, repo)
    print(f"Ready: {base}/webview (repository: {repo})")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, subprocess.CalledProcessError, requests.RequestException) as exc:
        raise SystemExit(str(exc))
