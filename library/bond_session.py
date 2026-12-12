#!/usr/bin/env python3
"""Bond session endpoint for the MPTCP bonding server.

The data plane is still `ss-server --mptcp`; this service is the payment and
credential boundary the client hits at `:2121/`.

The two external actions are deliberately commands, not an embedded wallet:

* `BOND_SESSION_REDEEM_COMMAND` reads a Cashu token on stdin and returns the
  session JSON (`{"allotment": ..., "metric": ..., "credential": ...}`). It is
  the adapter to the TollGate ingress control plane or a wallet CLI.
* `BOND_SESSION_CREDENTIAL_COMMAND` receives `BOND_SESSION_ACTION=add|remove`
  and the session JSON on stdin. It is the adapter to `ss-manager`, a
  per-session Shadowsocks config, or a WireGuard peer.

The service owns the durable session journal: a pending row is written *before*
the redeem command runs, so a crash or a lost response can be reconciled. A
token is identified only by its SHA-256 hash; the raw token is never stored or
logged.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

MAX_BODY = 64 * 1024
DEFAULT_TTL = 3600
DEFAULT_DB = "/var/lib/tg-meter/bond-sessions.db"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(value: datetime | None = None) -> str:
    return (value or utcnow()).isoformat()


def parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value)


class SessionError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass
class Config:
    db_path: str = DEFAULT_DB
    listen_host: str = "0.0.0.0"
    listen_port: int = 2121
    advert_file: str = ""
    redeem_command: str = ""
    credential_command: str = ""
    budget_command: str = ""
    ttl_seconds: int = DEFAULT_TTL
    command_timeout: int = 30

    @classmethod
    def from_env(cls) -> "Config":
        def env(name: str, default: str = "") -> str:
            return os.environ.get(name, default)

        return cls(
            db_path=env("BOND_SESSION_DB", DEFAULT_DB),
            listen_host=env("BOND_SESSION_LISTEN_HOST", "0.0.0.0"),
            listen_port=int(env("BOND_SESSION_LISTEN_PORT", "2121")),
            advert_file=env("BOND_SESSION_ADVERT_FILE", ""),
            redeem_command=env("BOND_SESSION_REDEEM_COMMAND", ""),
            credential_command=env("BOND_SESSION_CREDENTIAL_COMMAND", ""),
            budget_command=env("BOND_SESSION_BUDGET_COMMAND", ""),
            ttl_seconds=int(env("BOND_SESSION_TTL_SECONDS", str(DEFAULT_TTL))),
            command_timeout=int(env("BOND_SESSION_COMMAND_TIMEOUT", "30")),
        )


def _run_json_command(command: str, stdin: str, timeout: int) -> dict[str, Any]:
    proc = subprocess.run(
        ["/bin/sh", "-c", command],
        input=stdin,
        text=True,
        capture_output=True,
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"command failed ({proc.returncode}): {proc.stderr.strip()[:200]}"
        )
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"command returned invalid JSON: {exc}") from exc


def _run_credential_command(command: str, action: str, session: dict[str, Any]) -> dict[str, Any] | None:
    if not command:
        return None
    env = os.environ.copy()
    env["BOND_SESSION_ACTION"] = action
    proc = subprocess.run(
        ["/bin/sh", "-c", command],
        input=json.dumps(session),
        text=True,
        capture_output=True,
        env=env,
        timeout=30,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"credential command {action} failed ({proc.returncode}): "
            f"{proc.stderr.strip()[:200]}"
        )
    out = proc.stdout.strip()
    if not out:
        return None
    try:
        parsed = json.loads(out)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"credential command returned invalid JSON: {exc}") from exc
    return parsed if isinstance(parsed, dict) else None


class BondSessionService:
    def __init__(
        self,
        config: Config,
        *,
        redeem_fn: Callable[[str], dict[str, Any]] | None = None,
        credential_fn: Callable[[str, dict[str, Any]], dict[str, Any] | None] | None = None,
        budget_fn: Callable[[str, dict[str, Any]], None] | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.config = config
        self.now = now or utcnow
        self.redeem_fn = redeem_fn or self._default_redeem
        self.credential_fn = credential_fn or self._default_credential
        self.budget_fn = budget_fn or self._default_budget
        self._lock = threading.RLock()
        Path(config.db_path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(config.db_path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self._init_schema()
        self.recover()

    def _init_schema(self) -> None:
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS sessions (
                id          TEXT PRIMARY KEY,
                token_hash  TEXT NOT NULL UNIQUE,
                credential  TEXT NOT NULL,
                client_ip   TEXT NOT NULL DEFAULT '',
                endpoint    TEXT NOT NULL DEFAULT '',
                method      TEXT NOT NULL DEFAULT '',
                allotment   INTEGER NOT NULL,
                metric      TEXT NOT NULL,
                state       TEXT NOT NULL,
                created_at  TEXT NOT NULL,
                expires_at  TEXT NOT NULL,
                reason      TEXT
            );
            CREATE INDEX IF NOT EXISTS sessions_state ON sessions(state);
            """
        )
        columns = {row["name"] for row in self.db.execute("PRAGMA table_info(sessions)")}
        for name in ("client_ip", "endpoint", "method"):
            if name not in columns:
                self.db.execute(
                    f"ALTER TABLE sessions ADD COLUMN {name} TEXT NOT NULL DEFAULT ''"
                )
        self.db.commit()

    def _default_redeem(self, token: str) -> dict[str, Any]:
        if not self.config.redeem_command:
            raise SessionError(HTTPStatus.SERVICE_UNAVAILABLE, "no redeem command configured")
        return _run_json_command(
            self.config.redeem_command, token, self.config.command_timeout
        )

    def _default_credential(self, action: str, session: dict[str, Any]) -> dict[str, Any] | None:
        return _run_credential_command(self.config.credential_command, action, session)

    def _default_budget(self, action: str, session: dict[str, Any]) -> None:
        _run_credential_command(self.config.budget_command, action, session)

    # --- durable state -----------------------------------------------------
    def _row(self, token_hash: str) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT * FROM sessions WHERE token_hash = ?", (token_hash,)
        ).fetchone()

    def _public(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "session_id": row["id"],
            "client_ip": row["client_ip"],
            "endpoint": row["endpoint"],
            "method": row["method"],
            "allotment": row["allotment"],
            "metric": row["metric"],
            "credential": row["credential"],
            "state": row["state"],
            "created_at": row["created_at"],
            "expires_at": row["expires_at"],
        }

    def _status(self, row: sqlite3.Row) -> dict[str, Any]:
        out = self._public(row)
        out.pop("credential", None)
        return out

    def redeem(self, token: str, client_ip: str = "") -> dict[str, Any]:
        token = token.strip()
        if not token:
            raise SessionError(HTTPStatus.BAD_REQUEST, "empty token")
        if len(token) > MAX_BODY:
            raise SessionError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "token too large")
        token_hash = hashlib.sha256(token.encode()).hexdigest()

        with self._lock:
            existing = self._row(token_hash)
            if existing is not None:
                if existing["state"] == "active":
                    expires = parse_iso(existing["expires_at"])
                    if expires > self.now():
                        return self._public(existing)
                    raise SessionError(HTTPStatus.CONFLICT, "token already used")
                if existing["state"] == "pending":
                    raise SessionError(HTTPStatus.CONFLICT, "session in progress")
                raise SessionError(HTTPStatus.CONFLICT, "token already used")

            session_id = "bond-" + secrets.token_hex(8)
            now = self.now()
            self.db.execute(
                "INSERT INTO sessions (id, token_hash, credential, client_ip, allotment, "
                "metric, state, created_at, expires_at) VALUES (?, ?, '', ?, 0, '', 'pending', ?, ?)",
                (session_id, token_hash, client_ip, iso(now),
                 iso(now + timedelta(seconds=self.config.ttl_seconds))),
            )
            self.db.commit()

        try:
            result = self.redeem_fn(token)
            allotment = int(result.get("allotment", 0))
            metric = str(result.get("metric", "bytes"))
            credential = str(result.get("credential", "") or "")
            endpoint = str(result.get("endpoint", "") or "")
            method = str(result.get("method", "") or "")
            if allotment <= 0:
                raise RuntimeError("redeem command returned no allotment")
            if not credential:
                credential = secrets.token_urlsafe(32)
            expires = self.now() + timedelta(seconds=self.config.ttl_seconds)
            if result.get("expires_at"):
                try:
                    expires = parse_iso(str(result["expires_at"]))
                except ValueError:
                    pass
            session = {
                "session_id": session_id,
                "client_ip": client_ip,
                "credential": credential,
                "endpoint": endpoint,
                "method": method,
                "allotment": allotment,
                "metric": metric,
                "expires_at": iso(expires),
            }
            extra = self.credential_fn("add", session) or {}
            if extra.get("credential"):
                credential = str(extra["credential"])
                session["credential"] = credential
            if extra.get("endpoint"):
                endpoint = str(extra["endpoint"])
                session["endpoint"] = endpoint
            if extra.get("method"):
                method = str(extra["method"])
                session["method"] = method
            try:
                self.budget_fn("add", session)
            except Exception:
                # The credential is useless without a budget; do not grant.
                try:
                    self.credential_fn("remove", session)
                except Exception:
                    pass
                raise
            with self._lock:
                self.db.execute(
                    "UPDATE sessions SET credential=?, client_ip=?, endpoint=?, method=?, "
                    "allotment=?, metric=?, state='active', expires_at=? WHERE id=?",
                    (credential, client_ip, endpoint, method, allotment, metric,
                     iso(expires), session_id),
                )
                self.db.commit()
                row = self.db.execute(
                    "SELECT * FROM sessions WHERE id=?", (session_id,)
                ).fetchone()
                return self._public(row)
        except SessionError:
            self._fail(session_id, "payment rejected")
            raise
        except Exception as exc:  # noqa: BLE001 - surfaced as a 502 to the client
            self._fail(session_id, str(exc)[:200])
            raise SessionError(HTTPStatus.BAD_GATEWAY, "session creation failed") from exc

    def _fail(self, session_id: str, reason: str) -> None:
        with self._lock:
            self.db.execute(
                "UPDATE sessions SET state='failed', reason=? WHERE id=?",
                (reason, session_id),
            )
            self.db.commit()

    def expire_once(self) -> int:
        now = self.now()
        expired = 0
        with self._lock:
            rows = self.db.execute(
                "SELECT * FROM sessions WHERE state='active' AND expires_at <= ?",
                (iso(now),),
            ).fetchall()
        for row in rows:
            session = {
                "session_id": row["id"],
                "client_ip": row["client_ip"],
                "credential": row["credential"],
                "endpoint": row["endpoint"],
                "method": row["method"],
                "allotment": row["allotment"],
                "metric": row["metric"],
                "expires_at": row["expires_at"],
            }
            try:
                self.credential_fn("remove", session)
            except Exception:  # noqa: BLE001 - retry next tick
                continue
            try:
                self.budget_fn("remove", session)
            except Exception:  # noqa: BLE001 - the credential is already gone
                pass
            with self._lock:
                self.db.execute(
                    "UPDATE sessions SET state='expired' WHERE id=?", (row["id"],)
                )
                self.db.commit()
                expired += 1
        return expired

    def recover(self) -> None:
        """Fail sessions abandoned in `pending` and expire live ones.

        An active row survives a restart; the expiry loop owns it. A pending row
        means the process died between the journal write and the redeem result,
        and the token may or may not have been spent. It is left for an operator
        to reconcile rather than blindly retried.
        """
        cutoff = iso(self.now() - timedelta(minutes=10))
        with self._lock:
            self.db.execute(
                "UPDATE sessions SET state='failed', reason='abandoned pending session' "
                "WHERE state='pending' AND created_at <= ?",
                (cutoff,),
            )
            self.db.commit()
        self.expire_once()

    def sessions(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.db.execute(
                "SELECT * FROM sessions ORDER BY created_at DESC"
            ).fetchall()
        return [self._status(row) for row in rows]

    def advert(self) -> bytes | None:
        path = self.config.advert_file
        if not path:
            return None
        try:
            return Path(path).read_bytes()
        except OSError:
            return None


class Handler(BaseHTTPRequestHandler):
    service: BondSessionService

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/health":
            self._send(HTTPStatus.OK, b'{"ok":true}', "application/json")
            return
        if self.path == "/sessions":
            body = json.dumps(self.service.sessions()).encode()
            self._send(HTTPStatus.OK, body, "application/json")
            return
        advert = self.service.advert()
        if advert is None:
            self._send(HTTPStatus.SERVICE_UNAVAILABLE, b'{"error":"no advert"}',
                       "application/json")
            return
        self._send(HTTPStatus.OK, advert, "application/json")

    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/":
            self._send(HTTPStatus.NOT_FOUND, b'{"error":"not found"}', "application/json")
            return
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0 or length > MAX_BODY:
            self._send(HTTPStatus.BAD_REQUEST, b'{"error":"empty or oversized token"}',
                       "application/json")
            return
        token = self.rfile.read(length).decode(errors="replace")
        try:
            session = self.service.redeem(token, client_ip=self.client_address[0])
        except SessionError as exc:
            body = json.dumps({"error": exc.message}).encode()
            self._send(exc.status, body, "application/json")
            return
        self._send(HTTPStatus.OK, json.dumps(session).encode(), "application/json")


def serve(config: Config) -> None:
    service = BondSessionService(config)
    handler = type("BoundHandler", (Handler,), {"service": service})
    server = ThreadingHTTPServer((config.listen_host, config.listen_port), handler)
    stop = threading.Event()

    def expiry_loop() -> None:
        while not stop.wait(10):
            try:
                service.expire_once()
            except Exception as exc:  # noqa: BLE001
                sys.stderr.write(f"expiry loop: {exc}\n")

    threading.Thread(target=expiry_loop, daemon=True).start()
    try:
        server.serve_forever()
    finally:
        stop.set()
        server.server_close()


def main() -> int:
    config = Config.from_env()
    serve(config)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
