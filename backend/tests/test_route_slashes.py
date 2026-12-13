import os
import sys
import tempfile
import unittest
from pathlib import Path

if "models" not in sys.modules:
    for _name in ("DB_URL", "UG_DB_URL", "AUTH_DB_URL"):
        _f = tempfile.NamedTemporaryFile(prefix="fin_slash_", suffix=".db", delete=False)
        _f.close()
        os.environ[_name] = f"sqlite:///{_f.name}"
    for _name in ("TURSO_DATABASE_URL", "TURSO_AUTH_TOKEN", "UG_TURSO_DATABASE_URL",
                  "UG_TURSO_AUTH_TOKEN", "AUTH_TURSO_DATABASE_URL", "AUTH_TURSO_AUTH_TOKEN"):
        os.environ[_name] = ""
    os.environ.setdefault("JWT_SECRET", "test-secret-route-slashes")

BACKEND_DIR = str(Path(__file__).resolve().parents[1])
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

import asyncio  # noqa: E402

import main  # noqa: E402


def _status(method: str, path: str) -> int:
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
        "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
        "client": ("127.0.0.1", 50000), "server": ("testserver", 80),
    }
    out = {}

    async def receive():
        return {"type": "http.request", "body": b"{}", "more_body": False}

    async def send(msg):
        if msg["type"] == "http.response.start":
            out["status"] = msg["status"]

    asyncio.run(main.app(scope, receive, send))
    return out["status"]


class RouteSlashTests(unittest.TestCase):
    def test_every_slash_route_also_answers_without_the_slash(self):
        """Behind the Vercel proxy a 307 slash redirect points at the backend's own
        address, so the browser drops the session cookie and the request fails
        (this broke Assign Scholarship). Each "/x/" route needs a "/x" twin."""
        paths = main.app.openapi()["paths"]
        redirected = []
        for path, ops in paths.items():
            if not path.endswith("/") or path == "/" or "{" in path:
                continue
            for method in ops:
                if _status(method.upper(), path.rstrip("/")) in (307, 308):
                    redirected.append(f"{method.upper()} {path.rstrip('/')}")
        self.assertEqual(redirected, [])

    def test_collection_endpoints_the_pages_call_without_a_slash(self):
        for method, path in (
            ("POST", "/api/scholarships"),
            ("POST", "/api/registration"),
            ("GET", "/api/lookups"),
            ("GET", "/api/policies"),
            ("GET", "/api/sponsors"),
            ("POST", "/api/sponsors"),
            ("GET", "/api/payment-plans"),
            ("POST", "/api/payment-plans"),
        ):
            with self.subTest(route=f"{method} {path}"):
                self.assertNotIn(_status(method, path), (307, 308))


if __name__ == "__main__":
    unittest.main()
