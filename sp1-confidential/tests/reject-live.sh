#!/usr/bin/env bash
# Check that the local verifier rejects a changed public header and an incorrect expected hash.
set -euo pipefail
bin=${1:?path to verifier}
run=${2:?verified latest run directory}
: "${TMPDIR:?set TMPDIR to a private directory}"
python3 - "$bin" "$run" <<'PY'
import json
from pathlib import Path
import subprocess
import sys
import tempfile

binary, folder = sys.argv[1], Path(sys.argv[2])
proof = folder / "proof.bin"
block = json.loads((folder / "header.json").read_bytes())
state = bytes.fromhex(block["stateRoot"][2:])
data = bytearray(proof.read_bytes())
assert data.count(state) == 1
data[data.index(state)] ^= 1

def reject(expected, path):
    result = subprocess.run([binary, "verify-live", expected, str(path)],
                            capture_output=True, text=True, timeout=300)
    assert result.returncode == 1 and "Error:" in result.stderr, result
    print(result.stderr.splitlines()[0])
    return result.stderr

with tempfile.TemporaryDirectory() as tmp:
    changed = Path(tmp) / "altered.bin"
    changed.write_bytes(data)
    reject(block["hash"], changed)
    assert "unexpected Ethereum block hash" in reject(block["parentHash"], proof)
print("Rejected a changed state root and a proof for the wrong block")
PY
