#!/bin/sh
# bond-session-budget.sh — reference BOND_SESSION_BUDGET_COMMAND adapter.
#
# The session JSON arrives on stdin; BOND_SESSION_ACTION is add or remove.
# `add` arms the per-client nft quota with the session allotment; `remove`
# resets the usage. The meter journal is the billing source, not this script.
set -eu

action="${BOND_SESSION_ACTION:-add}"
payload="$(cat)"
ip="$(printf '%s' "$payload" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("client_ip",""))')"
bytes="$(printf '%s' "$payload" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("allotment",0))')"

[ -n "$ip" ] || exit 0
meter="${TG_METER:-/usr/local/lib/tollgate/tg_meter.py}"

case "$action" in
  add)
    [ "$bytes" -gt 0 ] 2>/dev/null || exit 1
    exec python3 "$meter" --client "$ip" --budget "$bytes" --state present
    ;;
  remove)
    exec python3 "$meter" --reset --client "$ip"
    ;;
  *)
    echo "unknown action: $action" >&2
    exit 2
    ;;
esac
