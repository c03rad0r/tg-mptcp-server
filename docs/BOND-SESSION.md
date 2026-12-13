# Bond session endpoint (`:2121`)

The client-facing half of the paid bond server. It accepts a Cashu token, hands
it to a settlement adapter, and returns the session allotment plus an ephemeral
transport credential. It owns the durable session journal and expiry; it does
**not** embed a wallet. A third adapter arms the per-client nft budget.

Status: **service + role implemented and unit-tested; the redeem and transport
adapters are deployment-specific.**

## Flow

```text
client ── POST :2121/ (Cashu token) ──► bond_session
                                          │ 1. write pending row (token hash)
                                          │ 2. run redeem adapter
                                          │ 3. run credential adapter (add)
                                          │ 4. mark active, return JSON
                                          ▼
                                      SQLite journal
                                          │ expiry loop
                                          ▼
                                      credential adapter (remove)
```

`GET /` serves the signed kind-10021 advert file (or `503` when none is
published). The role can generate/sign/publish it (see “Signed advert”). `GET /sessions` is the provider/meter view and never includes a
credential. `GET /health` is a liveness probe.

## Response

```json
{
  "session_id": "bond-…",
  "allotment": 1048576,
  "metric": "bytes",
  "credential": "<ephemeral-ss-password>",
  "endpoint": "203.0.113.9:20001",
  "method": "chacha20-ietf-poly1305",
  "state": "active",
  "created_at": "2026-12-12T12:00:00+00:00",
  "expires_at": "2026-12-12T13:00:00+00:00"
}
```

The client caches this credential until 60 s before `expires_at` and never
writes it to disk.

## Adapters

Both adapters are shell commands. This keeps the role free of a wallet and of
a specific transport.

### `BOND_SESSION_REDEEM_COMMAND`

Reads the Cashu token on stdin and prints the session JSON:

```json
{"allotment": 1048576, "metric": "bytes", "credential": "optional"}
```

Use the TollGate ingress control plane or a wallet CLI here. The token is the
only input; the command is responsible for redemption and for returning a
positive allotment. If `credential` is omitted, the service generates one.

Two reference adapters cover the two settlement paths:

- **`scripts/bond-redeem-cdk.sh`** — direct mint. It asks `cdk-cli` to decode
  the token, rejects a mint other than `BOND_CDK_MINT`, requires a positive
  face value, claims the token into the server wallet (`receive`), and returns
  `allotment = received_sat * BOND_CDK_BYTES_PER_SAT`.
- **`scripts/bond-redeem-ingress.sh`** — control plane. It creates a quote,
  commits it, creates the receipt, and settles it with the token
  (`BOND_INGRESS_URL`, `BOND_INGRESS_TOKEN`, `BOND_INGRESS_SERVICE_ID`). The
  token is passed through the environment and the commit idempotency key is its
  SHA-256, so it never appears in argv. It returns
  `allotment = receipt_msat * BOND_INGRESS_BYTES_PER_SAT / 1000`.

Both print the session JSON on stdout; failures exit nonzero so the service
does not grant a session.

```sh
# Direct testnet mint
BOND_CDK_MINT=https://testnut.example \
BOND_CDK_WALLET=/var/lib/tollgate/cdk-wallet \
BOND_SESSION_REDEEM_COMMAND=/opt/tollgate/bond-redeem-cdk.sh \
  bond_session.py

# Control plane
BOND_INGRESS_URL=https://ingress.example \
BOND_INGRESS_TOKEN=... \
BOND_INGRESS_SERVICE_ID=bond-lab \
BOND_SESSION_REDEEM_COMMAND=/opt/tollgate/bond-redeem-ingress.sh \
  bond_session.py
```

### `BOND_SESSION_CREDENTIAL_COMMAND`

Receives `BOND_SESSION_ACTION=add|remove` and the session JSON on stdin. Install
or remove the generated credential in the data plane (`ss-manager`, a
per-session Shadowsocks config, or a WireGuard peer). The command may print a
JSON object to override the session fields:

```json
{"endpoint": "203.0.113.9:20001", "method": "chacha20-ietf-poly1305"}
```

`scripts/bond-session-ss-manager.sh` is the reference: it derives a stable port
from the session id, sends `add: {...}` / `remove: {...}` to `ss-manager` over
its UNIX datagram socket (UDP fallback via `BOND_SS_MANAGER_ADDR`), and returns
the public endpoint. If the command fails, the session is marked failed; expiry
retries a failed remove on the next tick.

### `BOND_SESSION_BUDGET_COMMAND`

Receives `BOND_SESSION_ACTION=add|remove` and the session JSON (including the
client IP from the request and the allotment) on stdin. `scripts/bond-session-budget.sh`
is the reference adapter: `add` calls `tg_meter.py --client <ip> --budget <bytes>`,
`remove` calls `--reset`. A budget failure removes the credential and fails the
session; a paid customer is never granted a session the meter cannot police.

A live deployment must supply all three. The unit tests use fakes.

## Signed advert

`scripts/bond-advert.py` builds the kind-10021 event with the bonding extension,
signs it with `nak`, writes the file `GET /` serves, and optionally publishes it
to relays:

```sh
bond-advert.py --endpoint 203.0.113.9:65101 --mint https://mint.example \
  --price-per-step 1 --step-size 1048576 --min-steps 1 \
  --sec-file /etc/tollgate/bond-advert.nsec \
  --out /etc/tollgate/bond-advert.json \
  --relay wss://relay.example
```

The key is read from `--sec-file` (or `NOSTR_SECRET_KEY`) and passed to `nak`
through the environment, never argv or stdout. The emitted event carries
`capability=bonding`, `bonding=mptcp`, `endpoint`, `accounting=tunnel-bytes`,
`metric`, `step_size`, and `price_per_step`.

Ansible:

```yaml
bond_session_advert_publish: true
bond_session_advert_secret_file: /etc/tollgate/bond-advert.nsec
bond_session_advert_relays: [wss://relay.example]
bond_session_advert_mint: "https://mint.example"
bond_session_advert_endpoint: "203.0.113.9:65101"
bond_session_advert_price_per_step: 1
bond_session_advert_step_size: 1048576
```

The key file is operator-provisioned (openbao/sops or a manual 0600 file); the
role never writes the secret. With no relays the file is still served for direct
`advert_urls` discovery.

## Durability and fund safety

- The **pending row is committed before** the redeem adapter runs. A crash or a
  lost response leaves a pending row, not a silent grant.
- The token is stored only as a SHA-256 hash; the raw token is never logged or
  persisted.
- A duplicate token returns the active session (idempotent retry) and never
  redeems twice.
- A pending row older than 10 minutes is marked failed on restart for operator
  reconciliation; it is not blindly retried.
- An expired token cannot be reused (`409`).
- Expiry removes the credential first, then marks the row expired. A failed
  remove leaves it active and retries.
- `PRAGMA synchronous=FULL` and WAL keep the journal durable.

## Configuration

`/etc/tollgate/bond-session.env`:

| Variable | Meaning |
|---|---|
| `BOND_SESSION_DB` | SQLite path (default `/var/lib/tg-meter/bond-sessions.db`) |
| `BOND_SESSION_LISTEN_HOST` / `PORT` | default `0.0.0.0:2121` |
| `BOND_SESSION_ADVERT_FILE` | signed kind-10021 JSON served at `GET /` |
| `BOND_SESSION_REDEEM_COMMAND` | Cashu settlement adapter (required to grant) |
| `BOND_SESSION_CREDENTIAL_COMMAND` | transport credential adapter |
| `BOND_SESSION_BUDGET_COMMAND` | per-client nft budget adapter |
| `BOND_CDK_CLI` / `BOND_CDK_MINT` / `BOND_CDK_WALLET` | direct mint adapter inputs |
| `BOND_CDK_BYTES_PER_SAT` | bytes granted per received sat (default 1048576) |
| `BOND_INGRESS_URL` / `BOND_INGRESS_TOKEN` | control-plane base URL and bearer token |
| `BOND_INGRESS_SERVICE_ID` / `BOND_INGRESS_PAYER_ID` | quote service and commit payer |
| `BOND_INGRESS_PRICE_MSAT` / `BOND_INGRESS_BYTES_PER_SAT` | session price and grant |
| `BOND_SS_MANAGER_SOCKET` | reference adapter: ss-manager UNIX datagram socket |
| `BOND_SS_MANAGER_ADDR` | reference adapter: UDP fallback address |
| `BOND_SS_PUBLIC_HOST` | reference adapter: public host returned to the client |
| `BOND_SS_PORT_MIN` / `MAX` | reference adapter: per-session port range |
| `BOND_SESSION_TTL_SECONDS` | session lifetime (default 3600) |
| `BOND_SESSION_COMMAND_TIMEOUT` | redeem timeout (default 30 s) |

Ansible: set `bond_session_enabled: true` plus the two commands. The role is
disabled by default and the play only runs when enabled.

## Metering and firewall

- The `meter` role already opens `:2121` in its never-block allow-list; this
  role does not touch nftables directly. The budget adapter calls `tg_meter.py`,
  which is the single writer for `tgmeter`.
- The session journal is the grant record; the existing `tgmeter` counters and
  the `tollgate_provider` agent remain the usage/billing path.
- The redeem/credential adapters must not block DNS or the payment port.

## Tests

```sh
python3 -m unittest discover -s tests -v
ansible-playbook -i inventory playbook.yml --syntax-check
```

`tests/test_bond_session.py` covers success/idempotency, rejection (402),
backend failure (502), budget failure (credential removed, 502),
per-session endpoint override, expiry/removal, duplicate-after-expiry, HTTP
POST/GET, advert 503, restart recovery, and the reference budget and
`ss-manager` adapters (including the UNIX-socket add/remove command and derived
port).
`tests/test_bond_advert.py` signs a real advert with `nak` (skipped if absent),
verifies the signature, checks the exact bonding tags, and confirms relays are
passed without touching the network.
`tests/test_bond_redeem_adapters.py` drives both redeem adapters against a fake
`cdk-cli` and an in-process ingress API: mint/amount checks, the full
quote/commit/receipt/settle sequence, bearer enforcement, a failed settlement,
and token-free commit payloads. Neither test touches the network.

## What is not included

- A real Nostr key/relay and a real advert publication schedule. The generator
  and role are provided; the key and relays are deployment inputs.
- A built-in Cashu wallet. Settlement stays in the ingress control plane (or a
  wallet CLI) behind the redeem command.
- A running `ss-manager`/transport. The reference adapter is provided; the
  host must run the manager and expose the per-session port range.
