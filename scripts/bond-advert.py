#!/usr/bin/env python3
"""Generate, sign, and optionally publish a bonding kind-10021 advert.

The event carries the ADR D6 extension tags:

    ["metric", ...], ["step_size", ...], ["price_per_step", ...],
    ["capability", "bonding"], ["bonding", "mptcp"],
    ["endpoint", "host:port"], ["accounting", "tunnel-bytes"]

Signing and publishing are delegated to `nak` (the Nostr army knife), which is
already the fleet's Nostr CLI. The key is read from a file (or
`NOSTR_SECRET_KEY`) and passed to nak through the environment, never argv or
stdout.

Usage:
    bond-advert.py --endpoint 203.0.113.10:65101 --mint https://mint.example \
        --sec-file /etc/tollgate/bond-advert.nsec --out /etc/tollgate/bond-advert.json
    bond-advert.py ... --relay wss://relay.example
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

KIND = 10021


def build_tags(args: argparse.Namespace) -> list[str]:
    return [
        f"metric={args.metric}",
        f"step_size={args.step_size}",
        "price_per_step="
        + ";".join(["cashu", str(args.price_per_step), "sat", args.mint, str(args.min_steps)]),
        "capability=bonding",
        "bonding=mptcp",
        f"endpoint={args.endpoint}",
        f"accounting={args.accounting}",
    ]


def read_secret(args: argparse.Namespace) -> str:
    if args.sec_file:
        try:
            value = Path(args.sec_file).read_text().strip()
        except OSError as exc:
            raise SystemExit(f"cannot read secret file: {exc}") from exc
        if value:
            return value
    env = os.environ.get("NOSTR_SECRET_KEY", "").strip()
    if env:
        return env
    raise SystemExit("no signing key: pass --sec-file or set NOSTR_SECRET_KEY")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Generate/sign/publish a bonding advert")
    ap.add_argument("--endpoint", required=True, help="de-aggregation endpoint host:port")
    ap.add_argument("--mint", required=True, help="accepted Cashu mint URL")
    ap.add_argument("--price-per-step", type=int, default=1)
    ap.add_argument("--step-size", type=int, default=1048576)
    ap.add_argument("--min-steps", type=int, default=1)
    ap.add_argument("--metric", choices=["bytes", "milliseconds"], default="bytes")
    ap.add_argument("--accounting", default="tunnel-bytes")
    ap.add_argument("--sec-file", default="", help="file containing the nsec/hex key")
    ap.add_argument("--out", default="", help="write the signed event here")
    ap.add_argument("--relay", action="append", default=[], help="relay to publish to")
    ap.add_argument("--created-at", type=int, default=None)
    args = ap.parse_args(argv)

    if not shutil.which("nak"):
        raise SystemExit("nak is not installed")
    if args.price_per_step <= 0 or args.step_size <= 0 or args.min_steps <= 0:
        raise SystemExit("price, step size, and min steps must be positive")

    key = read_secret(args)
    cmd = ["nak", "event", "-k", str(KIND)]
    if args.created_at is not None:
        cmd += ["--created-at", str(args.created_at)]
    for tag in build_tags(args):
        cmd += ["-t", tag]

    env = os.environ.copy()
    env["NOSTR_SECRET_KEY"] = key
    proc = subprocess.run(cmd, input="{}", text=True, capture_output=True, env=env)
    if proc.returncode != 0:
        sys.stderr.write(proc.stderr)
        return proc.returncode

    body = proc.stdout.strip()
    if not body:
        raise SystemExit("nak returned no event")
    try:
        event = json.loads(body)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"nak returned invalid JSON: {exc}") from exc

    if args.relay:
        # `nak event <relay>` publishes an already-signed event; it does not
        # always print the event, so sign first and publish the signed body.
        publish = subprocess.run(
            ["nak", "event", *args.relay], input=body, text=True,
            capture_output=True, env=env,
        )
        if publish.returncode != 0:
            sys.stderr.write(publish.stderr)
            return publish.returncode

    if args.out:
        path = Path(args.out)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(event, indent=2) + "\n")
        tmp.chmod(0o644)
        tmp.replace(path)

    print(json.dumps({
        "kind": event.get("kind"),
        "id": event.get("id"),
        "pubkey": event.get("pubkey"),
        "published_to": args.relay,
        "file": args.out or None,
    }))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
