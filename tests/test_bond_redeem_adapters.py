"""Tests for the real-mint bond redeem adapters.

The CDK test uses a fake `cdk-cli`. The ingress test uses an in-process HTTP
server, so neither touches a mint or the network.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CDK = ROOT / "scripts" / "bond-redeem-cdk.sh"
INGRESS = ROOT / "scripts" / "bond-redeem-ingress.sh"


class TestCDKAdapter(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.log = self.dir / "args"
        self.fake = self.dir / "cdk-cli"
        self.fake.write_text(
            "#!/bin/sh\n"
            f"printf '%s\\n' \"$*\" >> {self.log}\n"
            "cmd=\"$3\"\n"
            "case \"$cmd\" in\n"
            "  decode-token)\n"
            "    cat <<'JSON'\n"
            "{\n"
            "    \"m\": \"https://testnut.example\",\n"
            "    \"u\": \"sat\",\n"
            "    \"t\": [\n"
            "        {\n"
            "            \"p\": [\n"
            "                {\n"
            "                    \"a\": 1,\n"
            "                    \"s\": \"x\"\n"
            "                },\n"
            "                {\n"
            "                    \"a\": 2,\n"
            "                    \"s\": \"y\"\n"
            "                }\n"
            "            ]\n"
            "        }\n"
            "    ]\n"
            "}\n"
            "JSON\n"
            "    ;;\n"
            "  receive)\n"
            "    echo 'Received: 3'\n"
            "    ;;\n"
            "  *) echo \"unexpected: $*\" >&2; exit 1 ;;\n"
            "esac\n"
        )
        self.fake.chmod(0o755)

    def run_adapter(self, token="cashuBtest", mint="https://testnut.example"):
        env = os.environ.copy()
        env.update(
            BOND_CDK_CLI=str(self.fake),
            BOND_CDK_WALLET=str(self.dir / "wallet"),
            BOND_CDK_MINT=mint,
            BOND_CDK_BYTES_PER_SAT="1024",
        )
        return subprocess.run(
            [str(CDK)], input=token, text=True, capture_output=True, env=env
        )

    def test_returns_allotment_for_the_configured_mint(self):
        proc = self.run_adapter()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["allotment"], 3 * 1024)
        self.assertEqual(payload["metric"], "bytes")
        self.assertNotIn("cashuBtest", proc.stdout)

    def test_rejects_a_token_from_another_mint(self):
        proc = self.run_adapter(mint="https://other.example")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("unexpected mint", proc.stderr)


class _Ingress(BaseHTTPRequestHandler):
    calls: list[tuple[str, dict, str]] = []
    token_seen = ""

    def log_message(self, *_args):  # silence
        pass

    def _json(self, code, payload):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        body = json.loads(raw or b"{}")
        auth = self.headers.get("Authorization", "")
        type(self).calls.append((self.path, body, auth))
        if auth != "Bearer s3cret":
            return self._json(401, {"error": "unauthorized"})
        if self.path == "/v1/quotes":
            return self._json(201, {"id": "quote-1", "price_msat": body["price_msat"]})
        if self.path == "/v1/commits":
            return self._json(
                201,
                {
                    "commit": {"id": "commit-1"},
                    "leases": [{"id": "lease-1", "port_start": 20000}],
                },
            )
        if self.path == "/v1/receipts":
            return self._json(201, {"id": "receipt-1", "msat": 1000})
        if self.path == "/v1/receipts/receipt-1/settle":
            type(self).token_seen = body.get("token", "")
            if body.get("token") == "cashuBtest":
                return self._json(201, {"state": "settled", "mint": "https://testnut.example"})
            return self._json(201, {"state": "failed", "detail": "bad token"})
        return self._json(404, {"error": "not found"})


class TestIngressAdapter(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        _Ingress.calls = []
        _Ingress.token_seen = ""
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Ingress)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def run_adapter(self, token="cashuBtest", bearer="s3cret"):
        env = os.environ.copy()
        env.update(
            BOND_INGRESS_URL=self.url,
            BOND_INGRESS_TOKEN=bearer,
            BOND_INGRESS_SERVICE_ID="bond-lab",
            BOND_INGRESS_PAYER_ID="npub1test",
            BOND_INGRESS_PRICE_MSAT="1000",
            BOND_INGRESS_BYTES_PER_SAT="1024",
        )
        return subprocess.run(
            [str(INGRESS)], input=token, text=True, capture_output=True, env=env
        )

    def test_quotes_commits_settles_and_returns_allotment(self):
        proc = self.run_adapter()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["allotment"], 1024)
        self.assertEqual(payload["metric"], "bytes")
        self.assertEqual(_Ingress.token_seen, "cashuBtest")
        paths = [call[0] for call in _Ingress.calls]
        self.assertEqual(
            paths,
            [
                "/v1/quotes",
                "/v1/commits",
                "/v1/receipts",
                "/v1/receipts/receipt-1/settle",
            ],
        )
        self.assertTrue(all(call[2] == "Bearer s3cret" for call in _Ingress.calls))
        # The idempotency key is the token hash, not the token itself.
        commit = _Ingress.calls[1][1]
        self.assertEqual(len(commit["idempotency_key"]), 64)
        self.assertNotIn("cashuBtest", json.dumps(commit))

    def test_rejects_a_failed_settlement(self):
        proc = self.run_adapter(token="cashuBspent")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("settlement not settled", proc.stderr)

    def test_rejects_a_bad_bearer(self):
        proc = self.run_adapter(bearer="wrong")
        self.assertNotEqual(proc.returncode, 0)


if __name__ == "__main__":
    unittest.main()
