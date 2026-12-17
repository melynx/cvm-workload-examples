#!/usr/bin/env bash
# Start with a proof already verified for 10.
set -euo pipefail
bin=${1:?verifier binary}
proof=${2:?proof for 10}
: "${TMPDIR:?set TMPDIR to a private directory}"
work=$(mktemp -d "$TMPDIR/sp1-negative.XXXXXXXX")
trap 'rm -f "$work/changed" "$work/failure"; rmdir "$work"' EXIT
python3 - "$proof" "$work/changed" <<'PY'
from pathlib import Path
import sys
buf = bytearray(Path(sys.argv[1]).read_bytes())
# Change the committed public values, preserving the encoding.
values = bytes.fromhex("0a0000003700000059000000")
pos = buf.rfind(values)
assert pos >= 0 and len(buf) - pos < 128
buf[pos+4] ^= 1
Path(sys.argv[2]).write_bytes(buf)
PY
reject() {
    if "$bin" verify "$1" "$2" >"$work/failure" 2>&1; then
        echo "Unexpected success" >&2
        exit 1
    fi
    cat "$work/failure"
    grep -q '^Error:' "$work/failure"
}
reject 10 "$work/changed"
reject 11 "$proof"
grep -q "unexpected public values" "$work/failure"
echo "Altered proof and wrong job rejected"
