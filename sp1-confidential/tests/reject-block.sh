#!/usr/bin/env bash
set -euo pipefail
bin=${1:?path to verifier}
proof=${2:?proof for 21740136}
: "${TMPDIR:?set TMPDIR to a private directory}"
dir=$(mktemp -d "$TMPDIR/negative.XXXXXXXX")
trap 'rm -f "$dir/altered" "$dir/result"; rmdir "$dir"' EXIT
python3 - "$proof" "$dir/altered" <<'PY'
import sys
from pathlib import Path
from client.blocks import header, load

data = bytearray(Path(sys.argv[1]).read_bytes())
committed = header(load(21740136))
assert data.count(committed) == 1
data[data.index(committed) + 126] ^= 1
Path(sys.argv[2]).write_bytes(data)
PY

reject() {
    if "$bin" verify "$1" "$2" > "$dir/result" 2>&1; then
        echo 'Unexpected verification success' >&2
        exit 1
    fi
    grep '^Error:' "$dir/result"
}
reject 21740136 "$dir/altered"
reject 21000000 "$proof"
grep -q 'unexpected Ethereum header' "$dir/result"
echo 'Altered header and valid proof for a different block both rejected'
