"""Run with python3 .github/ci/test_nginx_conf.py; needs Docker.

The frontend image serves the build through nginx with
frontend/default.conf.template, and the Helm chart ships its own copy of that
server block in charts/securo/templates/frontend/configmap-nginx.yaml. Caching
mistakes there only show up in a browser after a deploy (a shell cached under
a chunk's URL, a stale index.html), so both configs are loaded into the same
nginx image the Dockerfile uses and asked over HTTP.
"""

import re
import shutil
import subprocess
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
TEMPLATE = REPO / "frontend" / "default.conf.template"
CHART = REPO / "charts" / "securo" / "templates" / "frontend" / "configmap-nginx.yaml"
IMAGE = "nginxinc/nginx-unprivileged:alpine"

IMMUTABLE = "public, max-age=31536000, immutable"
NO_STORE = "no-store, no-cache, must-revalidate"
SHELL = '<!doctype html><div id="root"></div>'


def template_conf() -> str:
    return TEMPLATE.read_text()


def chart_conf() -> str:
    """The server block under `default.conf.template: |`, de-indented."""
    text = CHART.read_text()
    block = text.split("default.conf.template: |\n", 1)[1]
    return "\n".join(line[4:] for line in block.splitlines()) + "\n"


def render(conf: str) -> str:
    # What the image's entrypoint fills in with envsubst. No request in these
    # tests reaches /api, so the backend address is never resolved.
    return (
        conf.replace("${NGINX_RESOLVER}", "127.0.0.11")
        .replace("${BACKEND_URL}", "http://backend:8000")
        .replace("${NGINX_CLIENT_MAX_BODY_SIZE}", "30m")
        .replace("${PORT}", "8080")
        .replace("${PROXY_HOST}", "$host")
        .replace("${PROXY_SSL_VERIFY}", "off")
    )


def get(base: str, path: str):
    try:
        with urllib.request.urlopen(base + path, timeout=5) as response:
            return response.status, response.headers, response.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, error.headers, error.read().decode()


class NginxConf:
    conf: str = ""

    @classmethod
    def setUpClass(cls):
        if shutil.which("docker") is None:
            raise unittest.SkipTest("docker is not available")
        cls.tmp = Path(tempfile.mkdtemp())
        html = cls.tmp / "html"
        (html / "static").mkdir(parents=True)
        (html / "index.html").write_text(SHELL)
        (html / "sw.js").write_text("// sw")
        (html / "registerSW.js").write_text("// register")
        (html / "static" / "index-a1b2c3d4.js").write_text("console.log(1)")
        (html / "static" / "index-a1b2c3d4.css").write_text("body{}")
        (html / "static" / "pdf.worker-e5f6a7b8.mjs").write_text("// worker")
        (cls.tmp / "default.conf").write_text(render(cls.conf))
        for path in (cls.tmp, html, html / "static"):
            path.chmod(0o755)
        for path in (*html.rglob("*.*"), cls.tmp / "default.conf"):
            path.chmod(0o644)

        cls.container = subprocess.run(
            [
                "docker", "run", "-d", "--rm", "-p", "127.0.0.1::8080",
                "-v", f"{html}:/usr/share/nginx/html:ro",
                "-v", f"{cls.tmp / 'default.conf'}:/etc/nginx/conf.d/default.conf:ro",
                IMAGE,
            ],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
        port = subprocess.run(
            ["docker", "port", cls.container, "8080/tcp"],
            check=True, capture_output=True, text=True,
        ).stdout.split()[0].rsplit(":", 1)[1]
        cls.base = f"http://127.0.0.1:{port}"
        for _ in range(50):
            try:
                urllib.request.urlopen(cls.base + "/index.html", timeout=1)
                return
            except (urllib.error.URLError, ConnectionError):
                time.sleep(0.2)
        logs = subprocess.run(
            ["docker", "logs", cls.container], capture_output=True, text=True
        )
        cls.tearDownClass()
        raise RuntimeError(f"nginx did not start:\n{logs.stdout}{logs.stderr}")

    @classmethod
    def tearDownClass(cls):
        subprocess.run(["docker", "rm", "-f", cls.container], capture_output=True)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_hashed_chunk_is_cached_for_a_year(self):
        status, headers, body = get(self.base, "/static/index-a1b2c3d4.js")
        self.assertEqual(status, 200)
        self.assertEqual(body, "console.log(1)")
        self.assertEqual(headers["Cache-Control"], IMMUTABLE)

    def test_module_worker_is_served_as_javascript(self):
        """Chrome refuses a module worker (the PDF.js one) sent as octet-stream."""
        status, headers, body = get(self.base, "/static/pdf.worker-e5f6a7b8.mjs")
        self.assertEqual(status, 200)
        self.assertEqual(body, "// worker")
        self.assertEqual(headers.get_content_type(), "text/javascript")
        self.assertEqual(headers["Cache-Control"], IMMUTABLE)

    def test_chunks_keep_their_content_types(self):
        for path, expected in (
            ("/static/index-a1b2c3d4.js", "application/javascript"),
            ("/static/index-a1b2c3d4.css", "text/css"),
            ("/index.html", "text/html"),
        ):
            with self.subTest(path=path):
                _, headers, _ = get(self.base, path)
                self.assertEqual(headers.get_content_type(), expected)

    def test_missing_chunk_is_a_404_not_the_shell(self):
        status, headers, body = get(self.base, "/static/index-gone1234.js")
        self.assertEqual(status, 404)
        self.assertNotIn('id="root"', body)
        self.assertIsNone(headers["Cache-Control"])

    def test_entry_page_is_never_cached(self):
        for path in ("/", "/index.html"):
            with self.subTest(path=path):
                status, headers, body = get(self.base, path)
                self.assertEqual(status, 200)
                self.assertEqual(body, SHELL)
                self.assertEqual(headers["Cache-Control"], NO_STORE)

    def test_app_route_gets_the_uncached_shell(self):
        status, headers, body = get(self.base, "/transactions")
        self.assertEqual(status, 200)
        self.assertEqual(body, SHELL)
        self.assertEqual(headers["Cache-Control"], NO_STORE)
        self.assertEqual(headers["X-Robots-Tag"], "noindex, nofollow")

    def test_service_worker_is_never_cached(self):
        status, headers, _ = get(self.base, "/sw.js")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Cache-Control"], NO_STORE)

    def test_unhashed_root_files_are_not_cached_forever(self):
        """registerSW.js keeps its name across builds, so it must revalidate."""
        status, headers, _ = get(self.base, "/registerSW.js")
        self.assertEqual(status, 200)
        self.assertNotEqual(headers["Cache-Control"], IMMUTABLE)


class FrontendImageConf(NginxConf, unittest.TestCase):
    conf = template_conf()


class HelmChartConf(NginxConf, unittest.TestCase):
    conf = chart_conf()


class ChartMirrorsTemplate(unittest.TestCase):
    def test_same_locations(self):
        """The chart's copy keeps the same location blocks as the image's."""
        pattern = re.compile(r"^\s*location\s+([^{]+?)\s*\{", re.M)
        self.assertEqual(
            pattern.findall(chart_conf()), pattern.findall(template_conf())
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
