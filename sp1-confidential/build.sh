#!/usr/bin/env bash
# Build a private test archive. Only public files go into the container build contexts.
set -euo pipefail
umask 077
cd "$(dirname "$0")"
root=$PWD
mkdir -p .runtime
export TMPDIR="$root/.runtime"
export CARGO_TARGET_DIR="${CARGO_TARGET_DIR:-$TMPDIR/target}"
export FIB_ELF="$TMPDIR/fib.elf"

# Pin the RSP guest and two public mainnet execution witnesses together.
export RSP_DIR="$TMPDIR"
base=https://raw.githubusercontent.com/melynx/sp1/f782d4ed34e5876589ae53538bd4ad68e416f031/sp1-gpu/crates/perf/programs/rsp
for file in elf/rsp-client input/21740136.bin input/21000000.bin; do
    dest="$RSP_DIR/$(basename "$file")"
    if ! test -f "$dest"; then
        curl -fsSL --retry 3 "$base/$file" -o "$dest.part"
        mv "$dest.part" "$dest"
    fi
done
python3 client/blocks.py
(cd "$RSP_DIR" && sha256sum -c - <<'HASHES'
6077a757923815224135f8b6d7e312ceebe3dc4ce5fef57a9619a65a81ff2dd1  rsp-client
b52377988c8cf68246234790c7c4cde97d670fa94d86d5f65e8501998d458e25  21740136.bin
a2a7d4e4827cb70e945807a57ecf7cb5e43a9eadb704e216b3b1c60b7643cc8d  21000000.bin
bd3be3149bda7649ef9c53e4356d47f20ec8f3622ebfde7275bd0696c5231dc0  21740136.header
37c3a5d3ab8888b119682ffdbed38f2d389ecacbcc165df73ee2d3cd580375e0  21000000.header
HASHES
)

# Keep the portable proof backend and the default (non-arena) guest together.
rev=d2dfebff15a4ea101eab9110a2cf95570ad2b4a1
(
    cd "$TMPDIR"
    if ! test -f "rsp-$rev.tar.gz"; then
        curl -fsSL --retry 3 "https://codeload.github.com/succinctlabs/rsp/tar.gz/$rev" -o "rsp-$rev.tar.gz.part"
        mv "rsp-$rev.tar.gz.part" "rsp-$rev.tar.gz"
    fi
    echo "712f53eb305bd3a9c4235e4e3066b113e7733c63679377706bd1509b466943f3  rsp-$rev.tar.gz" | sha256sum -c -
    src=$(mktemp -d)
    tar -xzf "rsp-$rev.tar.gz" --strip-components=1 -C "$src"
    cd "$src"
    cargo build --locked --release -p rsp
    install -m 755 "$CARGO_TARGET_DIR/release/rsp" "$TMPDIR/rsp"
    install -m 644 "$CARGO_TARGET_DIR/elf-compilation/riscv64im-succinct-zkvm-elf/release/rsp-client" "$TMPDIR/rsp-live"
    cd "$TMPDIR"
    python3 -c 'import shutil,sys; shutil.rmtree(sys.argv[1])' "$src"
)
# cargo prove builds the guest for a different target than the host.
(cd guest && unset CARGO_TARGET_DIR && cargo prove build --locked --output-directory "$TMPDIR" --elf-name fib.elf)
cargo build --manifest-path host/Cargo.toml --locked --release
install -m 755 "$CARGO_TARGET_DIR/release/sp1-fib" worker/sp1-fib

(
    cd "$TMPDIR"
    asset=sp1_gpu_server_v6.10.0_x86_64.tar.gz
    if ! test -f "$asset"; then
        curl -fLsS --retry 3 "https://github.com/succinctlabs/sp1/releases/download/v6.10.0/$asset" -o "$asset"
    fi
    echo "20ee4b96fa6e5a2ce8a9da523ee42b75c698658ae1d4366e57b52bdd642f1bdb  $asset" | sha256sum -c -
    tar -xOf "$asset" sp1-gpu-server > "$root/worker/sp1-gpu-server"
    chmod 755 "$root/worker/sp1-gpu-server"
    python3 -m pip download --only-binary=:all: --no-deps nvidia-cuda-runtime-cu12==12.9.79 -d .
    wheel=nvidia_cuda_runtime_cu12-12.9.79-py3-none-manylinux2014_x86_64.manylinux_2_17_x86_64.whl
    echo "25bba2dfb01d48a9b59ca474a1ac43c6ebf7011f1b0b8cc44f54eb6ac48a96c3  $wheel" | sha256sum -c -
    python3 - "$wheel" "$root/worker/libcudart.so.12" <<'PY'
from pathlib import Path
import sys, zipfile
with zipfile.ZipFile(sys.argv[1]) as z:
    Path(sys.argv[2]).write_bytes(z.read("nvidia/cuda_runtime/lib/libcudart.so.12"))
PY
)
if [[ ! -f .runtime/caller.key && ! -f gateway/caller.pub ]]; then
    openssl req -new -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes \
        -keyout .runtime/caller.key -out gateway/caller.pub -days 7 -subj /CN=sp1-test-client \
        -addext extendedKeyUsage=clientAuth -addext basicConstraints=critical,CA:FALSE
fi
openssl x509 -in gateway/caller.pub -noout -checkend 600
cmp <(openssl pkey -in .runtime/caller.key -pubout) <(openssl x509 -in gateway/caller.pub -pubkey -noout)
atakit workload build -d . --engine podman --signing-key publisher --no-store -o .runtime
