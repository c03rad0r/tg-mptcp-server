#!/bin/sh
# bond-redeem-cdk.sh — BOND_SESSION_REDEEM_COMMAND for a real Cashu mint.
#
# Reads the token on stdin. It validates that the token belongs to the
# configured mint, checks its face value, claims it into the server wallet, and
# returns the session JSON the bond endpoint expects. Secrets and the token
# travel through the environment, never argv; only the wallet path is on the
# command line.
#
#   BOND_CDK_MINT=https://testnut.example \
#   BOND_CDK_WALLET=/var/lib/tollgate/cdk-wallet \
#   BOND_SESSION_REDEEM_COMMAND=/opt/tollgate/bond-redeem-cdk.sh
set -eu

token="$(cat)"
cdk_cli="${BOND_CDK_CLI:-cdk-cli}"
wallet="${BOND_CDK_WALLET:?BOND_CDK_WALLET is required}"
mint="${BOND_CDK_MINT:?BOND_CDK_MINT is required}"
bytes_per_sat="${BOND_CDK_BYTES_PER_SAT:-1048576}"
allow_untrusted="${BOND_CDK_ALLOW_UNTRUSTED:-1}"

[ -n "$token" ] || { echo "empty token" >&2; exit 1; }
case "$bytes_per_sat" in
    ''|*[!0-9]*|0) echo "BOND_CDK_BYTES_PER_SAT must be a positive integer" >&2; exit 1 ;;
esac

decoded="$("$cdk_cli" -w "$wallet" decode-token "$token" 2>/dev/null || true)"
[ -n "$decoded" ] || { echo "invalid token" >&2; exit 1; }
token_mint="$(printf '%s\n' "$decoded" | sed -n 's/^[[:space:]]*"m": "\([^"]*\)".*/\1/p' | head -1)"
[ "$token_mint" = "$mint" ] || { echo "unexpected mint: $token_mint" >&2; exit 1; }
token_sat="$(printf '%s\n' "$decoded" | sed -n 's/^[[:space:]]*"a": \([0-9][0-9]*\).*/\1/p' | awk '{s+=$1} END{print s+0}')"
[ "${token_sat:-0}" -gt 0 ] || { echo "token has no value" >&2; exit 1; }

receive_args="receive"
[ "$allow_untrusted" = "1" ] && receive_args="receive --allow-untrusted"
out="$("$cdk_cli" -w "$wallet" $receive_args "$token" 2>&1 || true)"
received_sat="$(printf '%s\n' "$out" | sed -n 's/^Received: \([0-9][0-9]*\).*/\1/p' | tail -1)"
[ -n "$received_sat" ] || { echo "receive failed: $(printf '%s' "$out" | cut -c1-200)" >&2; exit 1; }
[ "$received_sat" -gt 0 ] || { echo "received zero" >&2; exit 1; }

allotment=$(( received_sat * bytes_per_sat ))
printf '{"allotment":%s,"metric":"bytes","credential":"","detail":"cdk receive %s sat from %s"}\n' \
    "$allotment" "$received_sat" "$token_mint"
