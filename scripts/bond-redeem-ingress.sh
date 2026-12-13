#!/bin/sh
# bond-redeem-ingress.sh — BOND_SESSION_REDEEM_COMMAND through tollgate-ingress.
#
# Reads the token on stdin. It asks the control plane for a quote, commits it,
# creates the receipt, settles the receipt with the token, and only then returns
# the session JSON. All money decisions (mint, amount, spend) stay in the
# control plane; this adapter is a thin quote/commit/settle client.
#
# Requires curl and jq. The token is passed to jq/curl through the environment,
# not argv, so it does not appear in the process list.
set -eu

token="$(cat)"
url="${BOND_INGRESS_URL:?BOND_INGRESS_URL is required}"
bearer="${BOND_INGRESS_TOKEN:?BOND_INGRESS_TOKEN is required}"
service="${BOND_INGRESS_SERVICE_ID:?BOND_INGRESS_SERVICE_ID is required}"
payer="${BOND_INGRESS_PAYER_ID:-bond-server}"
price_msat="${BOND_INGRESS_PRICE_MSAT:-1000}"
bytes_per_sat="${BOND_INGRESS_BYTES_PER_SAT:-1048576}"
ttl="${BOND_INGRESS_TTL_SECONDS:-300}"
curl_bin="${BOND_INGRESS_CURL:-curl}"
jq_bin="${BOND_INGRESS_JQ:-jq}"

[ -n "$token" ] || { echo "empty token" >&2; exit 1; }
case "$price_msat" in ''|*[!0-9]*|0) echo "BOND_INGRESS_PRICE_MSAT must be positive" >&2; exit 1 ;; esac
case "$bytes_per_sat" in ''|*[!0-9]*|0) echo "BOND_INGRESS_BYTES_PER_SAT must be positive" >&2; exit 1 ;; esac

api() {
    # api METHOD PATH JSON
    method="$1"; path="$2"; body="$3"
    printf '%s' "$body" | "$curl_bin" -fsS -X "$method" \
        -H "Authorization: Bearer $bearer" \
        -H "Content-Type: application/json" \
        --data-binary @- "$url$path"
}

idempotency="$(printf '%s' "$token" | sha256sum | awk '{print $1}')"

quote_body="$(SERVICE="$service" PRICE="$price_msat" TTL="$ttl" \
    "$jq_bin" -cn '{service_id:env.SERVICE, price_msat:(env.PRICE|tonumber), ttl_seconds:(env.TTL|tonumber)}')"
quote="$(api POST /v1/quotes "$quote_body")" || { echo "quote failed" >&2; exit 1; }
quote_id="$(printf '%s' "$quote" | "$jq_bin" -r .id)"

commit_body="$(QID="$quote_id" PAYER="$payer" KEY="$idempotency" \
    "$jq_bin" -cn '{quote_id:env.QID, payer_id:env.PAYER, idempotency_key:env.KEY}')"
commit="$(api POST /v1/commits "$commit_body")" || { echo "commit failed" >&2; exit 1; }
commit_id="$(printf '%s' "$commit" | "$jq_bin" -r .commit.id)"
lease_id="$(printf '%s' "$commit" | "$jq_bin" -r '.leases[0].id')"
[ -n "$commit_id" ] && [ "$commit_id" != "null" ] || { echo "no commit" >&2; exit 1; }
[ -n "$lease_id" ] && [ "$lease_id" != "null" ] || { echo "no lease" >&2; exit 1; }

receipt_body="$(CID="$commit_id" LID="$lease_id" \
    "$jq_bin" -cn '{commit_id:env.CID, lease_id:env.LID}')"
receipt="$(api POST /v1/receipts "$receipt_body")" || { echo "receipt failed" >&2; exit 1; }
receipt_id="$(printf '%s' "$receipt" | "$jq_bin" -r .id)"
receipt_msat="$(printf '%s' "$receipt" | "$jq_bin" -r .msat)"

settle_body="$(TOKEN="$token" "$jq_bin" -cn '{token:env.TOKEN}')"
payment="$(api POST "/v1/receipts/$receipt_id/settle" "$settle_body")" \
    || { echo "settle failed" >&2; exit 1; }
state="$(printf '%s' "$payment" | "$jq_bin" -r .state)"
[ "$state" = "settled" ] || {
    echo "settlement not settled: $(printf '%s' "$payment" | "$jq_bin" -c '{state,detail}')" >&2
    exit 1
}

allotment=$(( receipt_msat * bytes_per_sat / 1000 ))
printf '{"allotment":%s,"metric":"bytes","credential":"","detail":"ingress %s settled %s msat"}\n' \
    "$allotment" "$commit_id" "$receipt_msat"
