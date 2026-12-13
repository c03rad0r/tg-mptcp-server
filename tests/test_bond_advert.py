"""Tests for the signed kind-10021 bonding advert generator.

The real-signature test needs `nak`; it is skipped when the CLI is absent.
The relay-wiring test uses a fake `nak` and never touches the network.
"""
from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "bond-advert.py"


class TestAdvert(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.key = self.dir / "key"
        self.key.write_text(secrets.token_hex(32))
        self.key.chmod(0o600)
        self.out = self.dir / "advert.json"

    def run_script(self, *extra, env=None, include_key=True):
        cmd = [
            sys.executable, str(SCRIPT),
            "--endpoint", "203.0.113.10:65101",
            "--mint", "https://mint.example",
            "--price-per-step", "1",
            "--step-size", "1048576",
            "--min-steps", "1",
            "--out", str(self.out),
            "--created-at", "1797000000",
            *extra,
        ]
        if include_key:
            cmd += ["--sec-file", str(self.key)]
        return subprocess.run(cmd, text=True, capture_output=True, env=env)

    @unittest.skipUnless(shutil.which("nak"), "nak is not installed")
    def test_signs_a_verifiable_bonding_advert(self):
        proc = self.run_script()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        event = json.loads(self.out.read_text())
        self.assertEqual(event["kind"], 10021)
        self.assertIn("sig", event)
        self.assertIn("pubkey", event)
        tags = {tag[0]: tag[1:] for tag in event["tags"]}
        self.assertEqual(tags["capability"], ["bonding"])
        self.assertEqual(tags["bonding"], ["mptcp"])
        self.assertEqual(tags["endpoint"], ["203.0.113.10:65101"])
        self.assertEqual(tags["accounting"], ["tunnel-bytes"])
        self.assertEqual(tags["price_per_step"], ["cashu", "1", "sat", "https://mint.example", "1"])
        self.assertNotIn(self.key.read_text().strip(), self.out.read_text())
        verify = subprocess.run(
            ["nak", "verify"], input=self.out.read_text(), text=True, capture_output=True
        )
        self.assertEqual(verify.returncode, 0, verify.stderr)

    def test_missing_key_fails(self):
        self.key.unlink()
        env = os.environ.copy()
        env.pop("NOSTR_SECRET_KEY", None)
        proc = self.run_script(env=env, include_key=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("no signing key", proc.stderr)

    def test_relays_are_passed_to_nak(self):
        fake_dir = self.dir / "bin"
        fake_dir.mkdir()
        log = self.dir / "nak-args"
        fake = fake_dir / "nak"
        fake.write_text(
            "#!/usr/bin/env python3\n"
            "import json,os,sys\n"
            "open(" + repr(str(log)) + ", 'a').write(' '.join(sys.argv[1:]) + '\\n')\n"
            "print(json.dumps({'kind':10021,'id':'00'*32,'pubkey':'11'*32,"
            "'created_at':0,'tags':[],'content':'','sig':'22'*64}))\n"
        )
        fake.chmod(0o755)
        env = os.environ.copy()
        env["PATH"] = str(fake_dir) + os.pathsep + env.get("PATH", "")
        proc = self.run_script("--relay", "wss://relay.example", env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        args = log.read_text()
        self.assertIn("wss://relay.example", args)
        self.assertIn("capability=bonding", args)

    def test_invalid_price_is_refused(self):
        proc = self.run_script("--price-per-step", "0")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("must be positive", proc.stderr)


if __name__ == "__main__":
    unittest.main()
