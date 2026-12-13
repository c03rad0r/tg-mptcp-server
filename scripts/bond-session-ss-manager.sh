#!/bin/sh
# bond-session-ss-manager.sh — reference BOND_SESSION_CREDENTIAL_COMMAND.
#
# Adds/removes one per-session Shadowsocks port through ss-manager and prints
# the endpoint the client should use. The service merges that JSON into the
# session response. Requires ss-manager (UNIX datagram socket by default) and a
# public host reachable by the client.
set -eu

action="${BOND_SESSION_ACTION:-add}"
socket_path="${BOND_SS_MANAGER_SOCKET:-/run/ss-manager-lab/manager.sock}"
manager="${BOND_SS_MANAGER_ADDR:-127.0.0.1:8839}"
public_host="${BOND_SS_PUBLIC_HOST:?BOND_SS_PUBLIC_HOST is required}"
port_min="${BOND_SS_PORT_MIN:-20000}"
port_max="${BOND_SS_PORT_MAX:-29999}"

BOND_SESSION_PAYLOAD="$(cat)"
export BOND_SESSION_PAYLOAD

exec python3 -c '
import hashlib, json, os, socket, sys

action, public_host = sys.argv[1:3]
port_min, port_max = int(sys.argv[3]), int(sys.argv[4])
socket_path, manager = sys.argv[5], sys.argv[6]
session = json.loads(os.environ["BOND_SESSION_PAYLOAD"])
session_id = session.get("session_id", "")
digest = int(hashlib.sha256(session_id.encode()).hexdigest(), 16)
port = port_min + digest % (port_max - port_min + 1)

if action == "add":
    credential = session.get("credential", "")
    if not credential:
        raise SystemExit("missing credential")
    command = "add: " + json.dumps({"server_port": port, "password": credential,
                                    "method": "chacha20-ietf-poly1305"})
elif action == "remove":
    command = "remove: " + json.dumps({"server_port": port})
else:
    raise SystemExit(f"unknown action: {action}")

if socket_path:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    target = socket_path
else:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    host, port_s = manager.rsplit(":", 1)
    target = (host, int(port_s))
try:
    sock.sendto(command.encode(), target)
finally:
    sock.close()

if action == "add":
    print(json.dumps({"endpoint": f"{public_host}:{port}",
                      "method": "chacha20-ietf-poly1305"}))
else:
    print("{}")
' "$action" "$public_host" "$port_min" "$port_max" "$socket_path" "$manager"
