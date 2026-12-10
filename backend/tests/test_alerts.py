import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import alerts  # noqa: E402


class AlertTests(unittest.TestCase):
    def setUp(self):
        alerts._last_sent.clear()
        alerts._held_back.clear()

    def test_off_without_webhook(self):
        with mock.patch.object(alerts, "WEBHOOK_URL", ""):
            self.assertIsNone(alerts.notify_error("server error", "GET /api/x", "ValueError"))

    def test_sends_route_and_type_only_then_throttles(self):
        sent = []
        with mock.patch.object(alerts, "_post", side_effect=lambda url, text: sent.append((url, text))):
            first = alerts.notify_error("server error", "GET /api/statement/{student_id}", "KeyError",
                                        status=500, url="https://hook.test/x")
            first.result(timeout=5)
            # Same route and error inside the cooldown: held back.
            self.assertIsNone(alerts.notify_error("server error", "GET /api/statement/{student_id}", "KeyError",
                                                  url="https://hook.test/x"))
            # A different error type still goes out.
            alerts.notify_error("server error", "GET /api/statement/{student_id}", "TypeError",
                                url="https://hook.test/x").result(timeout=5)
            # After the cooldown the next alert reports the held-back count.
            key = ("GET /api/statement/{student_id}", "KeyError")
            alerts._last_sent[key] -= alerts.COOLDOWN_SECONDS + 1
            alerts.notify_error("server error", key[0], key[1], url="https://hook.test/x").result(timeout=5)

        self.assertEqual(len(sent), 3)
        url, text = sent[0]
        self.assertEqual(url, "https://hook.test/x")
        self.assertIn("Route: GET /api/statement/{student_id}", text)
        self.assertIn("Error: KeyError", text)
        self.assertIn("Status: 500", text)
        self.assertIn("1 more time(s)", sent[2][1])

    def test_webhook_failure_is_swallowed(self):
        with mock.patch("urllib.request.urlopen", side_effect=OSError("down")):
            alerts._post("https://hook.test/x", "hi")  # must not raise

    def test_unhandled_api_error_triggers_alert_without_details(self):
        import asyncio
        import tempfile
        # Run alone, importing main must not touch the local finance.db.
        if not os.environ.get("DB_URL"):
            tmp = tempfile.mkdtemp(prefix="alerts_test_")
            os.environ["DB_URL"] = f"sqlite:///{os.path.join(tmp, 'ar.db')}"
            os.environ["AUTH_DB_URL"] = f"sqlite:///{os.path.join(tmp, 'fawry.db')}"
            os.environ["TURSO_DATABASE_URL"] = ""
            os.environ["AUTH_TURSO_DATABASE_URL"] = ""
        os.environ.setdefault("JWT_SECRET", "x")
        from starlette.requests import Request
        from starlette.routing import Route
        import main

        route = Route("/profile/{student_id}", endpoint=lambda r: None)
        scope = {
            "type": "http", "method": "GET", "path": "/api/explorer/profile/202301234",
            "headers": [], "query_string": b"", "route": route,
            "path_params": {"student_id": "202301234"},
        }
        with mock.patch.object(main, "notify_error") as notify:
            resp = asyncio.run(main.global_exception_handler(Request(scope), RuntimeError("secret detail 202301234")))
        self.assertEqual(resp.status_code, 500)
        notify.assert_called_once()
        args, _ = notify.call_args
        self.assertEqual(args, ("server error", "GET /api/explorer/profile/{student_id}", "RuntimeError"))
        self.assertNotIn("202301234", repr(notify.call_args))
        self.assertNotIn("secret detail", repr(notify.call_args))

if __name__ == "__main__":
    unittest.main()
