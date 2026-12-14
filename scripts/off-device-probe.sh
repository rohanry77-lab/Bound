#!/bin/sh
# Off-device network exposure probe. RUN THIS FROM A DIFFERENT NETWORK/HOST than the node.
# It only connects (TCP) and reports; it changes nothing.
#
# Usage:
#   scripts/off-device-probe.sh <host> [mainnet|testnet]
#   PROBE_MODE=loopback-check scripts/off-device-probe.sh 127.0.0.1   # local format check only
#
# Expected for a production MAINNET host: 7333 open (P2P). Testnet (second arg "testnet"): 18333 open.
# Expected closed everywhere: 8765 (wallet UI), 8766 (Control Center), 7332 (mainnet RPC),
# 18332 (testnet RPC), 18544/18545 (regtest P2P/RPC). Save the full output as evidence.
set -u
host=${1:?usage: off-device-probe.sh <host> [mainnet|testnet]}
network=${2:-mainnet}
mode=${PROBE_MODE:-mainnet}
python3 - "$host" "$network" "$mode" <<'PY'
import socket, sys
host, network, mode = sys.argv[1], sys.argv[2], sys.argv[3]
if mode == "loopback-check":
    expected_open = set()
elif network == "testnet":
    expected_open = {18333}
else:
    expected_open = {7333}
ports = [7333, 18333, 8765, 8766, 7332, 18332, 18544, 18545]
print(f"host={host} network={network} mode={mode}")
bad = 0
for port in ports:
    s = socket.socket(); s.settimeout(3)
    rc = s.connect_ex((host, port)); s.close()
    is_open = (rc == 0)
    want = port in expected_open
    ok = (is_open == want)
    bad += 0 if ok else 1
    print(f"port {port}: {'OPEN' if is_open else 'closed'} (expected {'OPEN' if want else 'closed'}) {'OK' if ok else 'MISMATCH'}")
print("RESULT:", "PASS" if bad == 0 else f"FAIL ({bad} mismatches)")
sys.exit(1 if bad else 0)
PY
