"""Unit tests for the bonding session endpoint.

Run with:  python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "library"))

import bond_session as bs  # noqa: E402


class FakeClock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: int) -> None:
        self.now += timedelta(seconds=seconds)


class FakeRedeem:
    def __init__(self, result=None, error=None) -> None:
        self.result = result or {"allotment": 1048576, "metric": "bytes", "credential": "eph-1"}
        self.error = error
        self.tokens: list[str] = []

    def __call__(self, token: str):
        self.tokens.append(token)
        if self.error:
            raise self.error
        return dict(self.result)


class FakeCredential:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.result = None

    def __call__(self, action: str, session: dict):
        self.calls.append((action, dict(session)))
        return self.result


class FakeBudget:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.error = None

    def __call__(self, action: str, session: dict) -> None:
        if self.error:
            raise self.error
        self.calls.append((action, dict(session)))


def make_service(tmp: str, **overrides):
    clock = FakeClock()
    redeem = FakeRedeem()
    credential = FakeCredential()
    budget = FakeBudget()
    config = bs.Config(
        db_path=str(Path(tmp) / "sessions.db"),
        advert_file=overrides.pop("advert_file", ""),
        ttl_seconds=overrides.pop("ttl_seconds", 3600),
        **overrides,
    )
    service = bs.BondSessionService(
        config, redeem_fn=redeem, credential_fn=credential, budget_fn=budget, now=clock
    )
    return service, redeem, credential, budget, clock


class TestRedeem(unittest.TestCase):
    def test_success_and_idempotency(self):
        with tempfile.TemporaryDirectory() as tmp:
            service, redeem, credential, budget, _ = make_service(tmp)
            first = service.redeem("cashu-token")
            self.assertEqual(first["credential"], "eph-1")
            self.assertEqual(first["allotment"], 1048576)
            self.assertEqual(len(redeem.tokens), 1)
            self.assertEqual(credential.calls[0][0], "add")

            second = service.redeem("cashu-token")
            self.assertEqual(second["session_id"], first["session_id"])
            self.assertEqual(len(redeem.tokens), 1, "duplicate token must not be redeemed twice")
            self.assertEqual(budget.calls[0][0], "add")
            self.assertEqual(budget.calls[0][1]["allotment"], 1048576)

    def test_rejection_is_failed_not_active(self):
        with tempfile.TemporaryDirectory() as tmp:
            service, redeem, _, _, _ = make_service(tmp)
            redeem.error = bs.SessionError(402, "invalid token")
            with self.assertRaises(bs.SessionError) as ctx:
                service.redeem("bad")
            self.assertEqual(ctx.exception.status, 402)
            rows = service.sessions()
            self.assertEqual(rows[0]["state"], "failed")

    def test_backend_failure_is_502(self):
        with tempfile.TemporaryDirectory() as tmp:
            service, redeem, _, _, _ = make_service(tmp)
            redeem.error = RuntimeError("mint down")
            with self.assertRaises(bs.SessionError) as ctx:
                service.redeem("token")
            self.assertEqual(ctx.exception.status, 502)
            self.assertEqual(service.sessions()[0]["state"], "failed")

    def test_expiry_removes_credential_and_blocks_reuse(self):
        with tempfile.TemporaryDirectory() as tmp:
            service, redeem, credential, budget, clock = make_service(tmp, ttl_seconds=60)
            service.redeem("token")
            self.assertEqual(service.expire_once(), 0)
            clock.advance(61)
            self.assertEqual(service.expire_once(), 1)
            self.assertEqual(credential.calls[-1][0], "remove")
            self.assertEqual(service.sessions()[0]["state"], "expired")
            with self.assertRaises(bs.SessionError) as ctx:
                service.redeem("token")
            self.assertEqual(ctx.exception.status, 409)
            self.assertEqual(len(redeem.tokens), 1)

    def test_empty_token_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            service, _, _, _, _ = make_service(tmp)
            with self.assertRaises(bs.SessionError) as ctx:
                service.redeem("   ")
            self.assertEqual(ctx.exception.status, 400)


class TestTransport(unittest.TestCase):
    def test_credential_adapter_can_supply_a_per_session_endpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            service, _, credential, *_ = make_service(tmp)
            credential.result = {
                "endpoint": "198.51.100.9:20001",
                "method": "chacha20-ietf-poly1305",
            }
            session = service.redeem("token", client_ip="192.0.2.5")
            self.assertEqual(session["endpoint"], "198.51.100.9:20001")
            self.assertEqual(session["method"], "chacha20-ietf-poly1305")
            self.assertEqual(session["client_ip"], "192.0.2.5")


class TestBudget(unittest.TestCase):
    def test_budget_failure_removes_credential_and_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            service, _, credential, budget, _ = make_service(tmp)
            budget.error = RuntimeError("nft failed")
            with self.assertRaises(bs.SessionError) as ctx:
                service.redeem("token")
            self.assertEqual(ctx.exception.status, 502)
            self.assertEqual(credential.calls[0][0], "add")
            self.assertEqual(credential.calls[1][0], "remove")
            self.assertEqual(service.sessions()[0]["state"], "failed")


class TestBudgetScript(unittest.TestCase):
    def _run(self, action: str, payload: dict):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        log = Path(tmp.name) / "args"
        fake = Path(tmp.name) / "meter.sh"
        fake.write_text(
            "import sys\n"
            "open(" + repr(str(log)) + ", 'w').write('\\n'.join(sys.argv[1:]))\n"
        )
        fake.chmod(0o755)
        env = os.environ.copy()
        env["TG_METER"] = str(fake)
        env["BOND_SESSION_ACTION"] = action
        script = ROOT / "scripts" / "bond-session-budget.sh"
        proc = subprocess.run(
            [str(script)], input=json.dumps(payload), text=True,
            capture_output=True, env=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return log.read_text().split()

    def test_add_arms_the_client_budget(self):
        args = self._run("add", {"client_ip": "10.0.0.5", "allotment": 1048576})
        self.assertIn("--client", args)
        self.assertIn("10.0.0.5", args)
        self.assertIn("--budget", args)
        self.assertIn("1048576", args)
        self.assertIn("--state", args)

    def test_remove_resets_the_client(self):
        args = self._run("remove", {"client_ip": "10.0.0.5", "allotment": 1})
        self.assertIn("--reset", args)
        self.assertIn("10.0.0.5", args)


class TestSSManagerAdapter(unittest.TestCase):
    def _run(self, action: str, session: dict):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = str(Path(tmp.name) / "manager.sock")
        sock = __import__("socket").socket(__import__("socket").AF_UNIX, __import__("socket").SOCK_DGRAM)
        sock.bind(path)
        self.addCleanup(sock.close)
        env = os.environ.copy()
        env["BOND_SESSION_ACTION"] = action
        env["BOND_SS_MANAGER_SOCKET"] = path
        env["BOND_SS_PUBLIC_HOST"] = "203.0.113.9"
        proc = subprocess.run(
            [str(ROOT / "scripts" / "bond-session-ss-manager.sh")],
            input=json.dumps(session), text=True, capture_output=True, env=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data, _ = sock.recvfrom(4096)
        return json.loads(proc.stdout), data.decode()

    def test_add_registers_a_port_and_returns_endpoint(self):
        out, command = self._run("add", {"session_id": "bond-abc", "credential": "eph-1"})
        self.assertIn("endpoint", out)
        self.assertTrue(out["endpoint"].startswith("203.0.113.9:"))
        self.assertTrue(command.startswith("add: "))
        self.assertIn('"password": "eph-1"', command)

    def test_remove_unregisters_the_same_port(self):
        add_out, _ = self._run("add", {"session_id": "bond-abc", "credential": "eph-1"})
        remove_out, command = self._run("remove", {"session_id": "bond-abc"})
        self.assertEqual(remove_out, {})
        self.assertTrue(command.startswith("remove: "))


class TestHTTP(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.advert = Path(self.tmp.name) / "advert.json"
        self.advert.write_text('{"kind":10021,"tags":[["capability","bonding"]]}')
        self.service, self.redeem, _, _, _ = make_service(
            self.tmp.name, advert_file=str(self.advert)
        )
        handler = type("BoundHandler", (bs.Handler,), {"service": self.service})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def _post(self, token: str):
        req = urllib.request.Request(
            self.base + "/", data=token.encode(), method="POST",
            headers={"Content-Type": "text/plain"},
        )
        return urllib.request.urlopen(req, timeout=5)

    def test_post_redeems_and_get_sessions_hides_credential(self):
        with self._post("token-http") as resp:
            body = json.loads(resp.read())
        self.assertEqual(body["credential"], "eph-1")
        with urllib.request.urlopen(self.base + "/sessions", timeout=5) as resp:
            sessions = json.loads(resp.read())
        self.assertEqual(len(sessions), 1)
        self.assertNotIn("credential", sessions[0])

    def test_get_advert(self):
        with urllib.request.urlopen(self.base + "/", timeout=5) as resp:
            self.assertEqual(resp.headers.get_content_type(), "application/json")
            self.assertIn("capability", resp.read().decode())

    def test_get_advert_missing_is_503(self):
        self.service.config.advert_file = ""
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(self.base + "/", timeout=5)
        self.assertEqual(ctx.exception.code, 503)

    def test_post_rejection_is_402(self):
        self.redeem.error = bs.SessionError(402, "invalid token")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._post("bad")
        self.assertEqual(ctx.exception.code, 402)


class TestRecovery(unittest.TestCase):
    def test_active_session_survives_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            service, _, credential, budget, clock = make_service(tmp, ttl_seconds=60)
            service.redeem("token")
            service.db.close()

            config = bs.Config(db_path=str(Path(tmp) / "sessions.db"), ttl_seconds=60)
            restored = bs.BondSessionService(
                config,
                redeem_fn=FakeRedeem(),
                credential_fn=credential,
                budget_fn=budget,
                now=clock,
            )
            self.assertEqual(len(restored.sessions()), 1)
            self.assertEqual(restored.sessions()[0]["state"], "active")
            clock.advance(61)
            self.assertEqual(restored.expire_once(), 1)
            self.assertEqual(restored.sessions()[0]["state"], "expired")


if __name__ == "__main__":
    unittest.main()
