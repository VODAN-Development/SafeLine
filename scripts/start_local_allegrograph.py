"""Start or reuse the persistent loopback-only SafeLine development repository."""
import json
import os
from pathlib import Path
import re
import subprocess
import time

from dotenv import dotenv_values
import requests

ROOT = Path(__file__).resolve().parents[1]
IMAGE = "franzinc/agraph:v9.0.3"
NAME = "safeline-dev-agraph"
VOLUMES = {"/agraph/data": NAME + "-data", "/agraph/etc": NAME + "-etc"}


def docker(*args, env=None):
    return subprocess.run(["docker", *args], check=True, text=True, stdout=subprocess.PIPE,
                          env=env).stdout.strip()


def ensure_container(port, user, password):
    context = docker("context", "show")
    endpoint = docker("context", "inspect", context, "--format", "{{.Endpoints.docker.Host}}")
    for address in (endpoint, os.environ.get("DOCKER_HOST") or endpoint):
        if not address.startswith(("unix://", "npipe:////./pipe/")):
            raise ValueError("Select a local Docker socket or Docker Desktop context.")

    existing = docker("container", "ls", "-a", "--filter", f"name=^/{NAME}$", "--format", "{{.Names}}")
    if not existing:
        mounts = []
        for destination, volume in VOLUMES.items():
            mounts.extend(["--volume", f"{volume}:{destination}"])
        docker("run", "--detach", "--name", NAME, "--publish", f"127.0.0.1:{port}:10035",
               "--shm-size", "2g", *mounts, "-e", "AGRAPH_SUPER_USER", "-e", "AGRAPH_SUPER_PASSWORD",
               IMAGE, env=dict(os.environ, AGRAPH_SUPER_USER=user, AGRAPH_SUPER_PASSWORD=password))
        return

    info = json.loads(docker("container", "inspect", NAME))[0]
    bindings = {"10035/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(port)}]}
    mounts = {m["Destination"]: m.get("Name") for m in info["Mounts"] if m["Type"] == "volume"}
    host = info["HostConfig"]
    if (info["Config"]["Image"] != IMAGE or host["PortBindings"] != bindings
            or host["NetworkMode"] not in ("bridge", "default") or host["PublishAllPorts"]
            or any(mounts.get(path) != volume for path, volume in VOLUMES.items())):
        raise ValueError(f"Existing {NAME} configuration differs. Inspect its port, image and volumes.")
    if not info["State"]["Running"]:
        docker("start", NAME)


def ensure_repository(session, base, repo):
    url = base + "/repositories"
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

    if any(entry["id"] == repo for entry in response.json()):
        return
    created = session.put(f"{url}/{repo}", params={"override": "false"}, timeout=30,
                          allow_redirects=False)
    if not 200 <= created.status_code < 300:
        raise ValueError(f"Repository creation returned HTTP {created.status_code}.")


def main():
    config = dotenv_values(ROOT / ".env")
    for key in ("AG_BASE_URL", "AG_USER", "AG_PASSWORD", "AG_REPO"):
        if not config.get(key):
            raise ValueError(f"Set {key} in the project .env file.")
    match = re.fullmatch(r"http://(?:localhost|127\.0\.0\.1):([0-9]{1,5})(?:/webview)?/?", config["AG_BASE_URL"])
    if not match or not 1 <= int(match[1]) <= 65535:
        raise ValueError("Use http://127.0.0.1:PORT or http://localhost:PORT for AG_BASE_URL.")
    port = int(match[1])
    base = f"http://127.0.0.1:{port}"
    repo = config["AG_REPO"]
    if not re.fullmatch(r"[A-Za-z0-9_-]+", repo):
        raise ValueError("Use letters, digits, underscores or hyphens in the development repository name.")
    ensure_container(port, config["AG_USER"], config["AG_PASSWORD"])
    with requests.Session() as session:
        session.trust_env = False
        session.auth = (config["AG_USER"], config["AG_PASSWORD"])
        ensure_repository(session, base, repo)
    print(f"Ready: {base}/webview (repository: {repo})")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, subprocess.CalledProcessError, requests.RequestException) as exc:
        raise SystemExit(str(exc))
