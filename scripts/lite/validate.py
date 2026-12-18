#!/usr/bin/env python3
"""Validate a resolved Lite deployment and optionally probe its running API."""
from __future__ import annotations

import argparse
import json
import os
import platform
import statistics
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[2]
SERVICES = {"db", "redis", "migrate", "backend", "celery-worker", "frontend"}
SESSION_VARS = ("LITE_OWNER_TOKEN", "LITE_VIEWER_TOKEN", "LITE_SHARED_WORKSPACE", "LITE_PRIVATE_WORKSPACE")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def run(*args: str) -> str:
    result = subprocess.run(args, check=False, cwd=ROOT, capture_output=True, text=True, timeout=180)
    if result.returncode:
        # Resolved Compose output and database errors can contain secrets.
        raise RuntimeError(f"{args[0]} command failed (exit {result.returncode})")
    return result.stdout


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def request(base: str, path: str, token: str = "", workspace: str = "", data: bytes | None = None) -> tuple[int, float]:
    headers = {"Accept": "text/html" if path == "/" else "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if workspace:
        headers["X-Workspace-Id"] = workspace
    if data is not None:
        headers["Content-Type"] = "application/json"
    started = time.monotonic()
    try:
        with build_opener(NoRedirect).open(Request(base + path, data=data, headers=headers), timeout=45) as response:
            response.read()
            return response.status, time.monotonic() - started
    except HTTPError as exc:
        exc.close()
        return exc.code, time.monotonic() - started


def check_config(services: dict) -> None:
    require(set(services) == SERVICES, "Unexpected Compose services")
    for name, service in services.items():
        require(bool(service.get("ports")) == (name == "frontend"), f"Unexpected port publishing for {name}")
        logging = service.get("logging", {})
        require(
            logging.get("driver") == "json-file" and {"max-file", "max-size"} <= logging.get("options", {}).keys(),
            f"Missing log rotation for {name}",
        )
    require(services["frontend"]["ports"][0].get("host_ip") not in (None, "", "0.0.0.0", "::"),
            "Set an explicit loopback or LAN frontend bind")
    require(services["backend"]["command"][-2:] == ["--workers", "1"], "Expected one Uvicorn worker")
    worker = services["celery-worker"]
    require({"--pool=solo", "--concurrency=1", "--disable-prefetch"} <= set(worker["command"]),
            "Expected one solo Celery worker without prefetching")
    # The Lite worker is never resident (ADR 0096): created stopped under
    # its profile, woken by the host poller only while the broker has work.
    require(worker.get("profiles") == ["on-demand"] and worker.get("restart") == "no",
            "The on-demand worker must stay stopped until scheduled")
    for name in ("backend", "celery-worker"):
        env = services[name]["environment"]
        require(all(env.get(flag) == "false" for flag in ("AGENTS_ENABLED", "PLUGINS_ENABLED", "BANK_SYNC_AUTOMATIC_ENABLED", "MAINTENANCE_AUTOMATIC_ENABLED")),
                f"Unexpected optional capability enabled in {name}")
        require(services[name]["depends_on"]["migrate"]["condition"] == "service_completed_successfully",
                f"Missing migration gate for {name}")
    for name, target in (("db", "/var/lib/postgresql/data"), ("redis", "/data"),
                         ("backend", "/app/data/attachments"), ("backend", "/app/data/backups")):
        require(any(v["type"] == "volume" and v["target"] == target for v in services[name].get("volumes", [])),
                f"Missing persistent volume for {target}")


def check_sessions(base: str, requests: int, concurrency: int) -> None:
    owner, viewer, shared, private = (os.environ.get(key, "") for key in SESSION_VARS)
    require(all((owner, viewer, shared, private)), "Set the four LITE_* session variables first")
    require(shared != private and owner != viewer, "Use two different users and workspaces")
    for token in (owner, viewer):
        require(request(base, "/api/dashboard/summary", token, shared)[0] == 200, "Shared dashboard read failed")
    require(request(base, "/api/dashboard/summary", owner, private)[0] == 200, "Owner's private workspace read failed")
    require(request(base, "/api/dashboard/summary", viewer, private)[0] in (403, 404), "Private workspace was accessible")
    require(request(base, "/api/accounts", viewer, shared, data=b"{}")[0] == 403, "Viewer write gate did not return 403")
    if requests:
        def dashboard(index: int) -> tuple[int, float]:
            return request(base, "/api/dashboard/summary", owner if index % 2 else viewer, shared)

        with ThreadPoolExecutor(max_workers=concurrency) as executor:
            results = list(executor.map(dashboard, range(requests)))
        require(all(status == 200 for status, _ in results), "A concurrent dashboard request failed")
        durations = [round(seconds * 1000) for _, seconds in results]
        print(f"Dashboard ({concurrency} concurrent, {requests} requests): median {statistics.median(durations):g} ms, max {max(durations)} ms")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", default=str(ROOT / ".env.lite"))
    parser.add_argument("--project", default="securo-lite")
    parser.add_argument("--base-url", default="http://localhost:3000")
    parser.add_argument("--runtime", action="store_true", help="Check the running stack and proxied HTTP")
    parser.add_argument("--arm64-manifests", action="store_true", help="Check the configured registry image indexes")
    parser.add_argument("--require-arm64", action="store_true", help="Require a native ARM64 validation host")
    parser.add_argument("--on-demand", action="store_true", help="Accepted for compatibility; the Lite worker is always on-demand (ADR 0096)")
    parser.add_argument("--sessions", action="store_true", help="Check two users and workspaces on the running stack")
    parser.add_argument("--requests", type=int, default=0, help="Concurrent dashboard request count with --sessions")
    parser.add_argument("--concurrency", type=int, default=2)
    args = parser.parse_args()
    if args.requests < 0 or args.concurrency < 1 or (args.requests and not args.sessions):
        parser.error("requests must be nonnegative and require --sessions, concurrency must be positive")

    docker = os.environ.get("LITE_DOCKER", "docker")
    compose = (docker, "compose", "-p", args.project, "--env-file", args.env_file, "-f", "docker-compose.lite.yml")
    compose += ("--profile", "on-demand")
    try:
        if args.require_arm64:
            require(platform.machine() == "aarch64", "Expected a native Linux aarch64 validation host")
        services = json.loads(run(*compose, "config", "--format", "json"))["services"]
        check_config(services)
        print("Lite topology, sync settings, logging and volumes verified")
        if args.arm64_manifests:
            for image in sorted({service["image"] for service in services.values()}):
                index = json.loads(run(docker, "buildx", "imagetools", "inspect", "--raw", image))
                require(any(entry.get("platform", {}).get("architecture") == "arm64"
                            and entry["platform"].get("os") == "linux" for entry in index.get("manifests", [])),
                        "A configured image reference lacks a linux/arm64 index entry")
            print("All configured image indexes include linux/arm64")
        if args.runtime or args.sessions:
            run(*compose, "exec", "-T", "backend", "alembic", "current", "--check-heads")
            extensions = run(*compose, "exec", "-T", "db", "psql", "-U", "postgres", "-d", "securo",
                             "-Atc", "SELECT extname FROM pg_extension WHERE extname IN ('pgcrypto','vector')").split()
            require(set(extensions) == {"pgcrypto", "vector"}, "Missing required database extensions")
            require(run(*compose, "exec", "-T", "redis", "redis-cli", "ping").strip() == "PONG", "Redis ping failed")
            worker = run(*compose, "ps", "-a", "-q", "celery-worker").strip()
            require(bool(worker), "Celery worker container has not been created")
            worker_state = run(
                docker, "inspect", "--format", "{{.HostConfig.RestartPolicy.Name}} {{.State.ExitCode}}", worker,
            ).strip()
            require(worker_state == "no 0", "The on-demand worker has the wrong restart policy or last exited with an error")
            if args.require_arm64:
                for name in SERVICES - {"migrate"}:
                    container = worker if name == "celery-worker" else run(*compose, "ps", "--status", "running", "-q", name).strip()
                    image_id = run(docker, "inspect", "--format", "{{.Image}}", container).strip()
                    architecture = run(docker, "image", "inspect", "--format", "{{.Os}}/{{.Architecture}}", image_id).strip()
                    require(architecture == "linux/arm64", f"{name} is not using a linux/arm64 image")
            base = args.base_url.rstrip("/")
            require(request(base, "/api/health")[0] == 200 and request(base, "/")[0] == 200, "Proxied HTTP health failed")
            print("Migration head, extensions, Redis, worker and proxied HTTP verified")
            if args.sessions:
                check_sessions(base, args.requests, args.concurrency)
    except (RuntimeError, OSError, ValueError, URLError, subprocess.TimeoutExpired) as exc:
        # Only controlled errors include their messages. Never dump config, URLs, headers or responses.
        parser.exit(1, f"Validation failed: {exc if type(exc) is RuntimeError else type(exc).__name__}\n")


if __name__ == "__main__":
    main()
