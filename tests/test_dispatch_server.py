"""Dispatch page: allowlist, payload, and HTTP wiring. No GitHub calls."""

from __future__ import annotations

import json
import sys
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import dispatch_server


class ResolveDispatchTest(unittest.TestCase):
    def test_dashboard_order_ends_at_target_and_includes_roots(self) -> None:
        spec = dispatch_server.resolve_dispatch(
            "mv_reporting_dashboard", True, "main"
        )
        self.assertEqual(spec["mock_mode"], "true")
        self.assertEqual(spec["order"][-1], "mv_reporting_dashboard")
        self.assertIn("mv_dim_date", spec["order"])
        self.assertEqual(len(spec["order"]), 8)

    def test_mock_false_is_string_false(self) -> None:
        spec = dispatch_server.resolve_dispatch("mv_dim_date", False, "main")
        self.assertEqual(spec["mock_mode"], "false")
        self.assertEqual(spec["order"], ["mv_dim_date"])

    def test_unknown_target_is_rejected(self) -> None:
        with self.assertRaises(ValueError) as caught:
            dispatch_server.resolve_dispatch("mv_not_a_view", True, "main")
        self.assertIn("allowlist", str(caught.exception))

    def test_bad_ref_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            dispatch_server.resolve_dispatch("mv_dim_date", True, "../main")

    def test_catalog_sql_comes_from_the_same_helper_as_the_job(self) -> None:
        payload = dispatch_server.catalog_payload("bezimeni96/mv-refresh-playground", "main")
        date = next(view for view in payload["views"] if view["name"] == "mv_dim_date")
        self.assertEqual(
            date["refresh_order"][0]["sql"],
            'REFRESH MATERIALIZED VIEW CONCURRENTLY "public"."mv_dim_date";',
        )
        self.assertEqual(len(payload["views"]), 8)


class HttpDispatchTest(unittest.TestCase):
    def setUp(self) -> None:
        self.sent: list[dict] = []

        def sender(spec: dict) -> str:
            self.sent.append(spec)
            return "test"

        handler = dispatch_server.make_handler(
            "bezimeni96/mv-refresh-playground",
            "main",
            sender,
        )
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.httpd.server_address
        self.base = f"http://{host}:{port}"

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)

    def _json(self, path: str, payload: dict | None = None, method: str = "GET") -> tuple[int, dict]:
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            self.base + path,
            data=data,
            method=method,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_index_and_catalog(self) -> None:
        with urllib.request.urlopen(self.base + "/", timeout=5) as response:
            html = response.read().decode("utf-8")
        self.assertIn('id="view-search"', html)
        self.assertIn('id="mock-toggle"', html)

        status, body = self._json("/api/catalog")
        self.assertEqual(status, 200)
        names = {view["name"] for view in body["views"]}
        self.assertIn("mv_fact_orders", names)

    def test_post_dispatches_allowlisted_target(self) -> None:
        status, body = self._json(
            "/api/dispatch",
            {"target_mv": "mv_dim_date", "mock_mode": True, "ref": "main"},
            method="POST",
        )
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["via"], "test")
        self.assertEqual(self.sent[0]["target_mv"], "mv_dim_date")
        self.assertEqual(self.sent[0]["mock_mode"], "true")

    def test_post_rejects_unknown_target(self) -> None:
        status, body = self._json(
            "/api/dispatch",
            {"target_mv": "users; drop table", "mock_mode": False},
            method="POST",
        )
        self.assertEqual(status, 400)
        self.assertFalse(body["ok"])
        self.assertEqual(self.sent, [])


if __name__ == "__main__":
    unittest.main()
