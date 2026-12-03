"""Start or reuse the persistent loopback-only SafeLine development repository."""
import json
import os
from pathlib import Path
import re
import subprocess
import time
from urllib.parse import urlsplit

from dotenv import dotenv_values
import requests

ROOT = Path(__file__).resolve().parents[1]
IMAGE = "franzinc/agraph:v9.0.3"
NAME = "safeline-dev-agraph"
VOLUMES = {"/agraph/data": NAME + "-data", "/agraph/etc": NAME + "-etc"}


def docker(*args, env=None):
    """Run the local Docker CLI with these arguments and optional environment. Return its standard output or raise on failure."""
    return subprocess.run(["docker", *args], check=True, text=True, stdout=subprocess.PIPE,
                          env=env).stdout.strip()


def ensure_container(port, user, password):
    """Start the loopback container on port using the supplied credentials, or reuse a matching persistent container."""
    # Docker contexts can point to another computer. Only allow the local engine for this development script.
    context = docker("context", "show")
    endpoint = docker("context", "inspect", context, "--format", "{{.Endpoints.docker.Host}}")
    for address in (endpoint, os.environ.get("DOCKER_HOST") or endpoint):
        if not address.startswith(("unix://", "npipe:////./pipe/")):
            raise ValueError("Select a local Docker socket or Docker Desktop context.")

    # Match the exact container name, including stopped containers from previous sessions.
    existing = docker("container", "ls", "-a", "--filter", f"name=^/{NAME}$", "--format", "{{.Names}}")
    if not existing:
        mounts = []
        for destination, volume in VOLUMES.items():
            mounts.extend(["--volume", f"{volume}:{destination}"])
        # Bind only to loopback. Named volumes keep data and configuration when the container stops.
        docker("run", "--detach", "--name", NAME, "--publish", f"127.0.0.1:{port}:10035",
               "--shm-size", "2g", *mounts, "-e", "AGRAPH_SUPER_USER", "-e", "AGRAPH_SUPER_PASSWORD",
               IMAGE, env=dict(os.environ, AGRAPH_SUPER_USER=user, AGRAPH_SUPER_PASSWORD=password))
        return

    # Inspect a pre-existing container before starting it; never adopt a different image, network or data volume silently.
    info = json.loads(docker("container", "inspect", NAME))[0]
    bindings = {"10035/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(port)}]}
    mounts = {}
    for mount in info["Mounts"]:
        if mount["Type"] == "volume":
            mounts[mount["Destination"]] = mount.get("Name")
    host = info["HostConfig"]
    if (info["Config"]["Image"] != IMAGE or host["PortBindings"] != bindings
            or host["NetworkMode"] not in ("bridge", "default") or host["PublishAllPorts"]):
        raise ValueError(f"Existing {NAME} configuration differs. Inspect its port, image and volumes.")
    for destination, volume in VOLUMES.items():
        if mounts.get(destination) != volume:
            raise ValueError(f"Existing {NAME} must mount {volume} at {destination}.")
    if not info["State"]["Running"]:
        docker("start", NAME)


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
    ensure_container(port, config["AG_USER"], config["AG_PASSWORD"])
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
