#!/bin/sh
# Second-machine wallet restore drill TEMPLATE — prepare/run on the INDEPENDENT machine only.
# Safety guards are deliberate: this script refuses to run against any production datadir,
# refuses non-test confirmations, and never prints or logs the seed or passphrase.
# It is NOT executed as part of local preparation; the owner runs it on machine 2.
set -eu

: "${BOUND_RESTORE_DATADIR:?set BOUND_RESTORE_DATADIR to a NEW empty dir on the second machine}"
: "${BOUND_BIN:?set BOUND_BIN to the bound-cli path on the second machine}"

case "$BOUND_RESTORE_DATADIR" in
    *wallet2*) echo "REFUSING: datadir name looks like the production wallet2" >&2; exit 1 ;;
esac
case "$(cd "$(dirname "$BOUND_RESTORE_DATADIR")" 2>/dev/null && pwd)" in
    "") echo "REFUSING: parent of BOUND_RESTORE_DATADIR not found" >&2; exit 1 ;;
esac
if [ -e "$BOUND_RESTORE_DATADIR" ] && [ -n "$(ls -A "$BOUND_RESTORE_DATADIR" 2>/dev/null)" ]; then
    echo "REFUSING: BOUND_RESTORE_DATADIR exists and is not empty: $BOUND_RESTORE_DATADIR" >&2; exit 1
fi
[ "${BOUND_RESTORE_CONFIRM:-}" = "YES-TEST-ONLY" ] || {
    echo "REFUSING: set BOUND_RESTORE_CONFIRM=YES-TEST-ONLY after confirming this is a throwaway drill datadir" >&2; exit 1; }

echo "Restore rehearsal plan (operator performs each step; seed is entered only on machine 2):"
echo " 1. Start a FRESH regtest node on its own new datadir (never wallet2):"
echo "      \$BOUND_BIN_DIR/boundd --regtest --datadir \$BOUND_RESTORE_DATADIR node --nolisten --rpcport <free-local-port>"
python3 - <<'PY'
import getpass, json, urllib.request, base64
from pathlib import Path
dd = Path(__import__("os").environ["BOUND_RESTORE_DATADIR"])
cred = (dd / ".cookie").read_text().strip()  # never printed
auth = "Basic " + base64.b64encode(cred.encode()).decode()
def rpc(method, params):
    body = json.dumps({"jsonrpc": "2.0", "id": "drill", "method": method, "params": params}).encode()
    req = urllib.request.Request("http://127.0.0.1:18543/", data=body,  # adjust to the drill node's RPC port
                                 headers={"Authorization": auth, "Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)
# getpass: no echo. The seed/passphrase exist only in this process memory and are never printed/stored/logged.
words = getpass.getpass("Paste the 24-word TEST seed on this machine (hidden): ")
passphrase = getpass.getpass("New wallet passphrase (hidden): ")
res = rpc("restorewallet", [words, passphrase])
print("restorewallet result (counts only): txcount =", res.get("result", {}).get("transactions"))
addr = rpc("getnewaddress", [])["result"]
print("wallet works; next address (record/compare with source wallet FIRST address separately):", addr)
PY
echo " 2. Compare: first receiving address and balance MUST match the source test wallet at equal height."
echo " 3. Stop the drill node gracefully, then WIPE \$BOUND_RESTORE_DATADIR (rm -rf) after recording results."
echo "NOTE: this template was syntax-checked only during central preparation; it was not run."
