"""No-network regressions for the registered HTTPS transport boundary."""
import json
import os
import socket
import unittest
from unittest.mock import MagicMock, patch

from sourcing_mcp.core.merchant_transport import (
    MAX_RESPONSE_BYTES, _PinnedHTTPSConnection, endpoint_parts, https_rpc, public_addresses, load_agents,
)


class MerchantTransportTests(unittest.TestCase):
    def setUp(self):
        self.agent = {"endpoint": "https://merchant.example/procurement", "token": "fixture-token"}

    def addresses(self, *values):
        return [(socket.AF_INET6 if ":" in value else socket.AF_INET, socket.SOCK_STREAM,
                 6, "", (value, 443)) for value in values]

    def test_invalid_urls_and_private_or_mixed_dns_fail_before_connect(self):
        for endpoint in ("http://merchant.example/rpc", "https://user:pass@merchant.example/rpc",
                         "https://merchant.example/rpc?token=secret", "https://merchant.example:0/rpc",
                         "https://merchant.example/rpc#next", "https://merchant.example\\@localhost/rpc"):
            with self.subTest(endpoint=endpoint), self.assertRaises(ValueError):
                endpoint_parts(endpoint)
        for addresses in (("127.0.0.1",), ("10.1.2.3",), ("169.254.169.254",),
                          ("8.8.8.8", "192.168.0.1"), ("::1",), ("224.0.0.1",), ("ff02::1",), ("fec0::1",)):
            with self.subTest(addresses=addresses), \
                    patch("sourcing_mcp.core.merchant_transport.socket.getaddrinfo", return_value=self.addresses(*addresses)), \
                    patch("sourcing_mcp.core.merchant_transport._PinnedHTTPSConnection") as connect:
                with self.assertRaises(ValueError):
                    https_rpc(self.agent, "get_quote", "id", {})
                connect.assert_not_called()

    def test_dns_pinning_preserves_original_tls_identity(self):
        context, plain_socket, tls_socket = MagicMock(), MagicMock(), MagicMock()
        context.wrap_socket.return_value = tls_socket
        with patch("sourcing_mcp.core.merchant_transport.ssl.create_default_context", return_value=context), \
                patch("sourcing_mcp.core.merchant_transport.socket.create_connection", return_value=plain_socket) as connect:
            connection = _PinnedHTTPSConnection("merchant.example", 443, "8.8.8.8")
            connection.connect()
            connect.assert_called_once_with(("8.8.8.8", 443), timeout=3)
            context.wrap_socket.assert_called_once_with(plain_socket, server_hostname="merchant.example")
            tls_socket.settimeout.assert_called_once_with(8)
            connection.close()

    def fake_transport(self, connection):
        return patch.multiple("sourcing_mcp.core.merchant_transport",
                              _PinnedHTTPSConnection=MagicMock(return_value=connection),
                              public_addresses=MagicMock(return_value=["8.8.8.8"]))

    def connection(self, status=200, body=b'{}', media_type="application/json", encoding="identity"):
        connection = MagicMock()
        response = connection.getresponse.return_value
        response.status = status
        response.read.return_value = body
        response.getheader.side_effect = lambda name, default=None: {
            "Content-Type": media_type, "Content-Encoding": encoding,
        }.get(name, default)
        return connection

    def test_registered_path_headers_and_unicode_payload_are_preserved(self):
        connection = self.connection(body=b'{"status":"pending"}')
        payload = {"product_description": "🧵" * 4000, "requirements": {"材质": "棉" * 4000}}
        with self.fake_transport(connection):
            result = https_rpc(self.agent, "qualify", "run-1", payload)
        self.assertEqual(result["status"], "pending")
        call = connection.request.call_args
        self.assertEqual(call.args, ("POST", "/procurement"))
        self.assertEqual(call.kwargs["headers"]["Idempotency-Key"], "run-1:qualify")
        self.assertEqual(json.loads(call.kwargs["body"])["payload"], payload)
        self.assertLess(len(call.kwargs["body"]), 64 * 1024)
        connection.getresponse.return_value.read.assert_called_once_with(MAX_RESPONSE_BYTES + 1)
        connection.close.assert_called()

    def test_redirect_non_json_encoding_and_oversized_response_are_rejected(self):
        for options in ({"status": 302}, {"media_type": "text/html"}, {"encoding": "gzip"},
                        {"body": b"x" * (MAX_RESPONSE_BYTES + 1)}, {"body": b"not json"}):
            connection = self.connection(**options)
            with self.subTest(options=list(options)), self.fake_transport(connection), self.assertRaises(ValueError):
                https_rpc(self.agent, "get_quote", "id", {})
            self.assertEqual(connection.request.call_count, 1)
            connection.close.assert_called()

    def test_deadline_closes_socket_even_after_connection_close_header(self):
        connection = self.connection()
        original_socket = connection.sock
        callbacks = []
        timer = MagicMock()

        def make_timer(seconds, callback):
            self.assertEqual(seconds, 12)
            callbacks.append(callback)
            return timer

        response = connection.getresponse.return_value

        def getresponse():
            connection.sock = None
            callbacks[0]()
            return response

        connection.getresponse.side_effect = getresponse
        with self.fake_transport(connection), patch("sourcing_mcp.core.merchant_transport.threading.Timer", side_effect=make_timer):
            https_rpc(self.agent, "get_quote", "id", {})
        original_socket.shutdown.assert_called_once_with(socket.SHUT_RDWR)
        timer.cancel.assert_called_once()

    def test_registry_requires_verified_unique_supplier_identity_and_secret(self):
        entry = {"agent_id": "merchant-a", "merchant_name": "Fixture merchant",
                 "supplier_id": "31cb2d6a-2b02-497a-9661-e1eeb35be180",
                 "endpoint": "https://merchant.example/procurement", "token_env": "TEST_MERCHANT_TOKEN",
                 "enabled": True, "verified": True}
        env = {"BUYER_MERCHANT_AGENTS_JSON": json.dumps([entry]), "TEST_MERCHANT_TOKEN": "x" * 40}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(entry["supplier_id"], load_agents()["merchant-a"]["supplier_id"])
        for change in ({"supplier_id": "invalid"}, {"token_env": "UNSET"}, {"endpoint": "http://merchant.example"}):
            with patch.dict(os.environ, {**env, "BUYER_MERCHANT_AGENTS_JSON": json.dumps([{**entry, **change}])}, clear=True):
                with self.subTest(change=change), self.assertRaises(ValueError):
                    load_agents()
        for flag in ("enabled", "verified"):
            with patch.dict(os.environ, {**env, "BUYER_MERCHANT_AGENTS_JSON": json.dumps([{**entry, flag: "true"}])}, clear=True):
                self.assertEqual({}, load_agents())
        with patch.dict(os.environ, {**env, "BUYER_MERCHANT_AGENTS_JSON": json.dumps([entry, {**entry, "agent_id": "other"}])}, clear=True):
            with self.assertRaises(ValueError):
                load_agents()


if __name__ == "__main__":
    unittest.main()
