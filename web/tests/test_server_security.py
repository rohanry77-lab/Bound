"""Security tests for the local BOUND web server.

Run from the repository root:

    python3 -m unittest discover -s web/tests -v

These tests never read the real RPC cookie, wallet database, chain data or keys.
They start the web server on an ephemeral loopback port with a fake RPC client and
check the Host/Origin checks that stop DNS rebinding and cross-site wallet calls.
"""

from __future__ import annotations

import http.client
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import server  # noqa: E402


class FakeRpc:
    def __init__(self) -> None:
        self.calls: list[tuple[str, list]] = []

    def call(self, method: str, params: list | None = None):
        self.calls.append((method, params or []))
        if method == "getblockcount":
            return 700
        if method == "sendtoaddress":
            return "faketxid"
        raise AssertionError(f"unexpected RPC method {method}")


class ServerSecurityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.rpc = FakeRpc()
        self.config = server.Config(
            host="127.0.0.1",
            port=1,  # replaced with the bound port below
            rpc_port=18545,
            datadir=Path("/nonexistent"),
            cookie=Path("/nonexistent/.cookie"),
            db_path=Path("/nonexistent/management.db"),
            backup_dir=Path("/nonexistent/backups"),
            sync_enabled=False,
        )
        server.Handler.store = None  # type: ignore[assignment]
        server.Handler.rpc_client = self.rpc  # type: ignore[assignment]
        server.Handler.config = self.config
        self.httpd = server.LocalServer(("127.0.0.1", 0), server.Handler)
        self.port = self.httpd.server_address[1]
        self.config.port = self.port
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.token_patch = mock.patch.object(server, "TOKEN", "test-token")
        self.token_patch.start()

    def tearDown(self) -> None:
        self.token_patch.stop()
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)

    def request(
        self,
        method: str,
        path: str,
        *,
        host: str | None = None,
        token: str | None = None,
        origin: str | None = None,
        fetch_site: str | None = None,
        body: object | None = None,
    ) -> tuple[int, str]:
        import json

        payload = None if body is None else json.dumps(body).encode()
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        conn.putheader("Host", host if host is not None else f"127.0.0.1:{self.port}")
        if token is not None:
            conn.putheader("X-BOUND-Token", token)
        if origin is not None:
            conn.putheader("Origin", origin)
        if fetch_site is not None:
            conn.putheader("Sec-Fetch-Site", fetch_site)
        if payload is not None:
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", str(len(payload)))
        conn.endheaders(payload)
        response = conn.getresponse()
        text = response.read().decode("utf-8", "replace")
        conn.close()
        return response.status, text

    def test_session_is_served_only_for_this_host(self) -> None:
        status, body = self.request("GET", "/api/session")
        self.assertEqual(status, 200)
        self.assertIn("test-token", body)

        status, body = self.request("GET", "/api/session", host=f"evil.example:{self.port}")
        self.assertEqual(status, 403)
        self.assertNotIn("test-token", body)

    def test_rpc_rejects_cross_origin_and_cross_site(self) -> None:
        body = {"method": "getblockcount", "params": []}
        status, _ = self.request(
            "POST",
            "/api/rpc",
            token="test-token",
            origin=f"http://evil.example:{self.port}",
            body=body,
        )
        self.assertEqual(status, 403)
        self.assertEqual(self.rpc.calls, [])

        status, _ = self.request(
            "POST",
            "/api/rpc",
            token="test-token",
            fetch_site="cross-site",
            body=body,
        )
        self.assertEqual(status, 403)
        self.assertEqual(self.rpc.calls, [])

    def test_rpc_allows_same_origin_with_token(self) -> None:
        status, body = self.request(
            "POST",
            "/api/rpc",
            token="test-token",
            origin=f"http://127.0.0.1:{self.port}",
            body={"method": "getblockcount", "params": []},
        )
        self.assertEqual(status, 200)
        self.assertIn('"result": 700', body)
        self.assertEqual(self.rpc.calls, [("getblockcount", [])])

    def test_fractional_sendtoaddress_amount_accepted_as_decimal(self) -> None:
        # Regression: bodies are parsed with parse_float=Decimal, so a
        # fractional JSON amount arrives as Decimal; the amount check
        # must accept it (it previously required int/float only).
        from decimal import Decimal

        status, body = self.request(
            "POST",
            "/api/rpc",
            token="test-token",
            origin=f"http://127.0.0.1:{self.port}",
            body={"method": "sendtoaddress",
                  "params": ["95WalletAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA", 1.25]},
        )
        self.assertEqual(status, 200, body)
        method, params = self.rpc.calls[-1]
        self.assertEqual(method, "sendtoaddress")
        self.assertIsInstance(params[1], Decimal)
        self.assertEqual(params[1], Decimal("1.25"))

    def test_decimal_safe_converts_before_sqlite_binding(self) -> None:
        from decimal import Decimal

        converted = server._decimal_safe({
            "amount": Decimal("1.50"),
            "threads": Decimal("2.0"),
            "nested": [Decimal("0.00000001"), "x", 3],
        })
        self.assertEqual(converted, {"amount": "1.5", "threads": 2,
                                     "nested": ["0.00000001", "x", 3]})
        self.assertIsInstance(converted["threads"], int)

    def test_rpc_rejects_methods_outside_the_allow_list(self) -> None:
        status, body = self.request(
            "POST",
            "/api/rpc",
            token="test-token",
            origin=f"http://127.0.0.1:{self.port}",
            body={"method": "dumpseed", "params": []},
        )
        self.assertEqual(status, 400)
        self.assertIn("not allowed", body)
        self.assertEqual(self.rpc.calls, [])

    def test_remote_bind_needs_explicit_flag(self) -> None:
        with mock.patch("sys.stderr"):
            self.assertEqual(server.main(["--host", "0.0.0.0", "--port", "8766"]), 2)
        with mock.patch("sys.stderr"):
            self.assertEqual(server.main(["--host", "192.0.2.10", "--port", "8766"]), 2)

    def test_authority_policy(self) -> None:
        local = server.Config(host="127.0.0.1", port=8765)
        self.assertTrue(local.authority_allowed("127.0.0.1:8765"))
        self.assertTrue(local.authority_allowed("localhost:8765"))
        self.assertTrue(local.authority_allowed("[::1]:8765"))
        self.assertFalse(local.authority_allowed("127.0.0.1:9999"))
        self.assertFalse(local.authority_allowed("evil.example:8765"))
        self.assertFalse(local.authority_allowed("192.168.1.5:8765"))

        remote = server.Config(host="0.0.0.0", port=8765, allow_remote=True)
        self.assertTrue(remote.authority_allowed("192.168.1.5:8765"))
        self.assertFalse(remote.authority_allowed("evil.example:8765"))
        self.assertFalse(remote.authority_allowed("192.168.1.5:9999"))


if __name__ == "__main__":
    unittest.main()
