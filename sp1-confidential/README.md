# Confidential SP1 prover and Proof Studio

Run the local [Proof Studio](client/dashboard.py) dashboard to request a compressed
Ethereum execution proof from a GPU worker. The worker runs SP1 6.10.0 inside
a confidential VM on Automata Linux v0.4.2. One enrolled client can submit
one job at a time. The CLI also supports the original Fibonacci demo.

## Prove the latest Ethereum block

Choose **Prove latest block** in [Proof Studio](http://127.0.0.1:8741/) or pass
`--n latest` to the CLI below. Set `RPC_1` on the local workstation to an
Ethereum mainnet JSON-RPC endpoint that supports `eth_getProof`,
`eth_getBlockByNumber`, `eth_chainId`, `eth_getCode` and `eth_getStorageAt`.
Both clients read this environment variable. Never put an RPC key in the browser.
The provider sees the public state queries. The VM receives the assembled
execution input, also called a witness.

1. The client reads `latest` once per submission, checks chain ID 1, and computes
   the header hash locally. It pins the height and hash while the chain advances.
2. The client runs [upstream Succinct RSP](https://github.com/succinctlabs/rsp/tree/d2dfebff15a4ea101eab9110a2cf95570ad2b4a1)
   with its default state proof backend. RSP reads the block and state, rebuilds
   the state root and executes its Ethereum program in the local SP1 virtual
   machine. The client checks the execution hash, height, gas and transaction count.
   A fresh directory holds the input until the local replay finishes.
3. Atakit verifies the VM, workload and GPU. The client authenticates the
   gateway and uploads the witness over mutual TLS. The worker accepts one
   compiled RSP program for live requests. The caller cannot upload code.
4. The gateway signs a receipt for the request and compressed proof. The client
   checks the signature, then verifies the proof with the key derived from the
   same locally compiled RSP program. It decodes the committed header with
   Alloy and checks its Ethereum hash against the pinned value.
5. The client asks the node for that exact height again. If the chain has
   reorganized and the hash changed, the run fails. A new submission fetches a
   new head. The node supplies the chain view. This example does not establish
   consensus or finality. RSP accepts chain parameters as input. Keep the local
   mainnet input builder and the configured node in your trust model.

State preparation may require thousands of node requests. It has a one-hour
limit. Provider limits and the available state history can prevent a run from
finishing. Use a nearby node with enough state history for larger blocks.
Check both historical storage and historical account proofs before using an
archive endpoint. For example, [Geth's archive configuration](https://geth.ethereum.org/docs/fundamentals/archive)
describes the extra history needed for historical `eth_getProof`. To change
providers, set `RPC_1` in the dashboard process environment and restart it.
Keep provider credentials out of source files, command arguments and browser URLs.
The GPU worker has a separate 20-minute limit. A failed live request never
falls back to a historical fixture.

### Live request format

`POST /prove/ethereum` carries an eight-byte big-endian height, a 32-byte
block hash and up to 64 MiB of witness bytes. RSP's default non-arena build
writes one binary input. The worker feeds those bytes to `SP1Stdin.write_vec`.
The `sp1-rsp-mainnet-v1` receipt covers the session, nonce, height, block hash,
and SHA-256 digests of the witness and proof. The gateway signs the submitted
metadata. The local verifier checks the actual committed header independently.

## Historical fixtures

Choose Ethereum mainnet block 21,740,136 (88 transactions) or 21,000,000
(181 transactions). The service accepts a four-byte height and selects its
own fixed public input. The historical path needs no Ethereum node.

For those two fixtures only, the [build](build.sh) verifies SHA-256 digests of the precompiled
[RSP program and execution inputs](https://github.com/melynx/sp1/tree/f782d4ed34e5876589ae53538bd4ad68e416f031/sp1-gpu/crates/perf/programs/rsp)
from the melynx/sp1 fork. The GPU server is the official Succinct binary.
The proof establishes execution of that specific program. Review the program
before relying on its Ethereum semantics. This example does not independently
establish consensus, finality or the latest chain head.

The reference headers in `client/` come from Ethereum mainnet
`eth_getBlockByNumber` responses from ethereum-rpc.publicnode.com.
[blocks.py](client/blocks.py) rebuilds the Ethereum header, hashes its RLP encoding
with Keccak-256 and reproduces the program's binary header format. The local
Rust verifier compares the complete committed header with that expected output.
The displayed transaction count comes from the reference transaction list.
Attestation checks the environment. The signed receipt binds the request and proof
to its session. Neither identifies which individual instructions ran on the GPU.

**Use public test data only.** The block fixtures are public. The Fibonacci
guest commits both its input and its results. SP1 Core proofs can expose execution data. This
example demonstrates proving inside a confidential VM. It makes no
zero-knowledge guarantee. GCP plain SEV relies on Google's platform
assurance and supplies no CPU-signed guest report. Check that trust model
before considering this platform for private data.

## What runs where

| Component | Role |
| --- | --- |
| [Guest](guest/src/main.rs) | Compute Fibonacci values modulo 7919 for a public integer from 0 to 1000. |
| [Rust host](host/src/main.rs) | Derive a verification key from the local guest and check the SP1 proof and public values. Ethereum uses Compressed proofs and Fibonacci uses Core proofs. |
| [Worker](worker/worker.py) | Run only the CUDA command, one job at a time, with a 1,200 second timeout. Use a fresh directory on the encrypted runner disk for SP1 executable extraction and a memory-backed directory for the proof. |
| [Gateway](gateway/server.py) | Sign the server certificate binding and proof receipt through the Portal socket. Require mutual TLS on port 8443. Serve only the signed certificate binding on port 8000. |
| [Client](client/prove.py) | Check a fresh local Atakit report, certificate, caller identity, receipt and proof. Save results only after verification. |

The [manifest](atakit-workload.toml) gives only the private worker GPU
access and 8 GiB of private shared memory for execution. Only the gateway can request Portal signatures. The Rust host starts
the SP1 6.10.0 GPU server from `/opt/sp1/.sp1/bin` and uses the matching
`sp1-cuda` request types. It waits up to 90 seconds for the local socket. The worker packages that
server and `libcudart.so.12`. Automata Linux supplies the NVIDIA driver.
The base image mounts the container's temporary directories without
execution permission, so the SP1 runner uses a separate 10 GB encrypted
disk. This short example has no queue or results database. If interrupted,
verify the new session and submit again.

## Build locally

Use Linux x86-64, recent Rust and Cargo, an installed SP1 guest toolchain
(`cargo prove`), a C compiler, m4, make, protobuf compiler, OpenSSL, curl, Podman,
Python 3.12 or newer and
[Atakit v0.8.2](https://github.com/automata-network/atakit/releases/tag/v0.8.2).
The test used Rust 1.97.1, cargo-prove 6.3.1, the
[Succinct 1.96.0 v3 compiler](https://github.com/succinctlabs/rust/releases/tag/succinct-1.96.0-64bit-v3)
for the RSP guest, and SP1 SDK and GPU server 6.10.0. Check
`rustup run succinct rustc -V` before building. The older 1.94 guest compiler
cannot build this RSP revision. The separate Fibonacci guest still pins
`sp1-zkvm` 6.2.2. A host binary built against a newer C library than the
worker image supports will fail the container build.

Run these commands in this directory. Use a private Atakit config with a
provisioned ES256K key named `publisher`. Keep its private key outside
this checkout. The script creates a seven-day test client certificate and
keeps its private key under `.runtime/`. It pins the two downloaded GPU
artifacts by SHA-256. The base container tags and Python dependency ranges
can change. Review the resulting build and create new trust packs for each
archive. Check vendor licensing before redistributing any binaries.

```bash
mkdir -p .runtime
export TMPDIR="$PWD/.runtime"
python3 -m venv .runtime/venv
source .runtime/venv/bin/activate
python -m pip install 'aiohttp>=3.10,<4' 'cryptography>=43,<47' 'pycryptodome>=3.20,<5'
export RUSTUP_TOOLCHAIN=stable
bash build.sh
python -m unittest discover -s tests -v
worker/sp1-fib cpu 10 .runtime/cpu.bin
worker/sp1-fib verify 10 .runtime/cpu.bin
bash tests/reject.sh worker/sp1-fib .runtime/cpu.bin
```

Expected values are `[10, 55, 89]`. The last command should reject a proof
with changed public values and a valid proof for the wrong input.
The Python tests use a simulated signing service and worker with real TLS.

## Prepare an independent trust policy

Download the GCP non-debug image, GCP measurement pack JSON and accompanying
`.sig` and `.pubkey` from [Automata Linux v0.4.2](https://github.com/automata-network/automata-linux/releases/tag/v0.4.2)
into `.runtime/`. Verify the image digest and measurement publisher key
independently. Use your own signed packs. Set an appropriate validity
period for the test.

```bash
atakit image import .runtime/automata-linux-v0.4.2-gcp.atabi
atakit trust-pack fetch-roots --platform gcp-sev --out-dir .runtime/roots --write-collateral-config
atakit keys show publisher
```

Check the Google certificate fingerprint against an independently approved
copy before signing. Set `PUB` to the public key from the last command.
This example uses one publisher for both packs.

```bash
PUB='<approved public key hex>'
W=.runtime/sp1-confidential-v0.1.0.atawl
atakit trust-pack build workload "$W" \
  --measurement-pack .runtime/automata-linux-v0.4.2-gcp.measurement-pack.json \
  --issuer 'SP1 test' --signing-key publisher --valid-for 1d --out .runtime/workload.atatp
atakit trust-pack build collateral --config .runtime/roots/collateral.toml \
  --issuer 'SP1 test' --signing-key publisher --valid-for 1d --out .runtime/collateral.atatp
```

## Deploy and prove

Use a GCP project with quota, a provisioned owner key and a target named
`g4-spot`. The tested target uses `vmtype = "g4-standard-48"`, `spot = true`,
`registration = "off"`, `owner_key = "owner"` and `boot_disk_size = "60GB"`.
Check that your zone offers G4. Restrict network access to the trusted
operator and client IPs. Deployment creates paid resources.

```bash
TRUST=(--no-chain
  --workload-trust-pack .runtime/workload.atatp --workload-publisher-key "$PUB"
  --collateral-trust-pack .runtime/collateral.atatp --collateral-publisher-key "$PUB")
DEPLOY=(atakit cloud deploy "$W" --target g4-spot --name sp1-fib
  --image automata-linux:v0.4.2 --disk-setup runner=create
  --init-upload-timeout 900 "${TRUST[@]}")
"${DEPLOY[@]}" --check-only
"${DEPLOY[@]}"
atakit cloud status sp1-fib --target g4-spot --live
```

Wait for the deploy command to complete successfully. If it loses the
initialization response, inspect `atakit cloud status sp1-fib --target g4-spot --live`.
Use `atakit cloud resume sp1-fib --target g4-spot` to check a recorded
operation on a running instance. Spot capacity is not guaranteed.

Run on the deployment workstation. The saved Atakit target and instance
supply the publisher-qualified image and workload references and the
expected GCP instance identity. Use the VM's external IPv4 address for `HOST`. The client needs access to
Portal on 2024, certificate discovery on 8000 and HTTPS on 8443. The
client checks the signature on the certificate before sending a job over
mutual TLS. On the public test input it checks the session, nonce, input
and proof digest against the signature in the `X-Receipt` response header.
A receipt is a statement by the service. The SP1 verifier checks the
mathematical result separately.

```bash
HOST='<VM IPv4>'
python client/prove.py --instance g4-spot/sp1-fib --host "$HOST" --publisher "$PUB" --trust .runtime \
  --cert gateway/caller.pub --key .runtime/caller.key --verifier worker/sp1-fib \
  --out .runtime/first --n 10
```

## Launch the local dashboard

Use the same credentials, trust packs, instance and local binary as the CLI.
Choose a private output directory. This saves timing information for replay
and the verified files for each completed run. Local history assumes the
contents of that directory are trusted. Each new request runs Atakit again.

For a public test, set the provider before launching the dashboard.
This example uses a shared service that can limit requests.

```bash
export RPC_1=https://ethereum-rpc.publicnode.com
python client/dashboard.py --instance g4-spot/sp1-fib --host "$HOST" \
  --publisher "$PUB" --trust .runtime --cert gateway/caller.pub \
  --key .runtime/caller.key --verifier worker/sp1-fib --out .runtime/runs
```

Open [Proof Studio](http://127.0.0.1:8741/). The default listener accepts
only loopback connections. To use the dashboard over a trusted private network,
append `--lan-ip <private IPv4 of dashboard host>` to the dashboard command.
Open port 8741 using that IP or the host's short name. Use WireGuard or another
trusted encrypted path. Dashboard HTTP has no login. Any user on a private
network with a route to that port can request a proof and read saved evidence.
Keep this port private. The dashboard process retains the client keys and
connects to the GPU service over mutual TLS.
Start a live proof, or select a historical block and choose **Prove block**. Click any step for details.
**Run history** opens earlier verified proofs. **Replay** condenses the timeline
and shows original timings without making a new request. **Prove again** submits
a new job with a fresh nonce. The timer for proof generation includes the
network round trip and GPU server startup.

Inspect the attestation report, certificate binding, signed receipt, proof
and public header in the completed run directory. To check the first
block's downloaded proof again or test rejection locally, run from this directory
with the same local verifier and an actual proof path.

```bash
worker/sp1-fib verify 21740136 "$PROOF"
bash tests/reject-block.sh worker/sp1-fib "$PROOF"
```

For a single block from the CLI, use `--n latest`, `--n 21740136` or `--n 21000000`
in the earlier client command. Use a new output directory each time.

To recheck a live proof offline, set `HASH` to the independently expected
block hash including `0x` and `PROOF` to the proof path.

```bash
worker/sp1-fib verify-live "$HASH" "$PROOF"
```

On restart, obtain the current IP again and repeat the client command
with a fresh output directory. Never reuse the previous session report
or certificate. On HTTP 502, inspect the bounded worker error in the authenticated client.
This feature is appropriate only for this public fixture. Remove raw errors
before adapting the example for private data. Non-debug images may show
only firmware messages on the serial console. Check driver support,
executable scratch storage and shared memory. Recheck the guest and
artifact hashes if another machine builds the client.

## Cleanup

```bash
atakit cloud destroy sp1-fib --target g4-spot
atakit cloud ls
```

Use `--clean-image` only when the deployment owns the imported image.
Compare VM, disk, image, bucket and firewall lists with the pre-test
inventory. Keep private material out of version control.

## Live test on 17 December 2026

On G4 Spot with Automata Linux v0.4.2 and SP1 6.10.0, Proof Studio pinned
block 26,649,096 as the latest mainnet block. It contained 56 transactions.
The client observed 172 account reads and 453 storage reads. The local RSP
replay took 134,028,426 cycles. All 63 Atakit checks passed, including seven
GPU checks. The client verified the receipt, 1,273,359-byte compressed proof
and committed header. The mainnet node still returned the same block hash.

| Step | Seconds |
| --- | ---: |
| Resolve the head | 0.56 |
| Fetch state and prepare the witness | 302.24 |
| Replay in SP1 | 5.70 |
| Attest, establish mutual TLS and upload | 5.97 |
| Wait for GPU service and receive proof | 37.87 |
| Verify receipt, proof and mainnet hash | 17.59 |
| Full request | 369.92 |

This single measurement used a lighter block and a public provider. Busy blocks
may take much longer. A separate attempt to prepare block 26,649,051
(412 transactions) on the same provider stopped after about 20 minutes.
The provider returned HTTP 403 because the state had aged into its archive.
No GPU job was submitted for that block. To test rejection with a verified live run, use
`bash tests/reject-live.sh worker/sp1-fib "$RUN_DIRECTORY"`.

## Historical block tests with SP1 6.2.2 on 17 December 2026

On G4 Spot, both requests passed 63 Atakit checks including seven NVIDIA
checks, mutual TLS, signed receipt verification, local SP1 verification
and the complete Ethereum header comparison. These are individual runs.

| Mainnet block | End-to-end time | Proof bytes | Header bytes |
| --- | ---: | ---: | ---: |
| 21,740,136 | 136.72 s | 1,273,317 | 748 |
| 21,000,000 | 94.97 s | 1,273,322 | 753 |

The verifier rejected a modified public header. It also rejected a valid
proof for block 21,740,136 when asked to verify 21,000,000.

## Fibonacci tests on 15 December 2026

We built the guest twice from separate source directories. Both copies
had SHA-256 `55c0842da48ad936f2b0ec010cecce45d85689142c90311e025e7fc6b8df468e`.
On one GCP `g4-standard-48` Spot VM with AMD SEV and an NVIDIA RTX PRO
6000, each successful client run passed 63 Atakit checks including GPU
verification. Both requests used mutual TLS and returned signed receipts.

| Input | Verified public values | Proof bytes |
| --- | --- | --- |
| 10 | `[10, 55, 89]` | 2,777,219 |
| 11 | `[11, 89, 144]` | 2,777,219 |

The clean build verified both GPU proofs. It rejected changed public values
and the proof for 10 when asked to verify 11. The gateway closed the TLS
connection from a separate client certificate. These tests used one boot
and public inputs. They do not test private witness handling, other SP1
proof modes, arbitrary guest programs or live reboot recovery.
