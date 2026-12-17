# Confidential SGLang · `Qwen/Qwen4-35B-A3B-FP8` on GCP G4

Format-18 ATAKIT confidential GPU workload serving native **FP8 `Qwen/Qwen4-35B-A3B-FP8`** (~56.04 GiB, 35B total / 3B active + 20B FP8 Per-Layer N-gram Embeddings, hybrid Gated DeltaNet + Qwen Sparse Attention, native 1M context) with **SGLang (PR #55182 Qwen4 support, `cu130`)** on a single GCP `g4-standard-48` (AMD SEV + 1× NVIDIA RTX PRO 6000 Blackwell 96 GB).

**Source release v0.1.0** includes the workload definition, both container
builds, [dashboard](gateway/static/index.html) and [verification client](client/verify_endpoint.py).
Build the `.atawl` locally. This release has no prebuilt archive or Hoodi registration.

The earlier format 17 test used [Atakit v0.8.1](https://github.com/automata-network/atakit/releases/tag/v0.8.1)
with [Automata Linux v0.4.1](https://github.com/automata-network/automata-linux/releases/tag/v0.4.1)
(non-debug) on GCP G4 Spot. The test covered GPU attestation, HTTPS, regular
and streaming inference, and signed receipts.

## Dashboard

Open `http://<VM_IP>:8000/#overview` for a read-only view of GPU memory,
model loading and file verification. **Attestation** lets you download the
evidence. **Connect** shows client examples. To send a prompt and inspect its
receipt, use **Playground** over HTTPS on port 8443 after verifying the
certificate [below](#verify-the-gpu-https-and-a-signed-receipt).

The gateway has no user authentication. Restrict network access to trusted
clients. Anyone who can reach port 8443 can run inference. Treat the HTTP
page as informational. Use the verification client to check signatures.

## Highlights

- **Option-A measured container image (no first-boot `pip install`):**
  - Tested with Automata Linux v0.4.1 **Option A** storage (Podman's `graphroot` lives directly on `/atakit-portal/`, scaling with `--boot-disk-size` with no 8 GiB loopback cap).
  - Bakes the SHA-256 hash-locked PyTorch `cu130` + FlashInfer + TileLang + Transformers + `tiktoken` stack plus pinned SGLang PR #55182 (`b69214f35e86050e9e7663fefb0836c2b630b323`, tarball SHA-256 verified at build time) directly into `/opt/venv` inside the measured container image.
  - Only a small **TPM-encrypted `10GB` `[disks.cache]` disk** (`access = ["read", "write", "execute"]`) is needed for Triton/FlashInfer/TileLang/Torch JIT caches.
- **Privilege-separated two-container design:**
  - `gateway` (`gpu = false`, `atakit-portal = true`, `ip-env = true`): generates an ephemeral ECDSA P-256 self-signed CA-capable TLS certificate (with `ATAKIT_PUBLIC_IP` SAN), binds its DER & SPKI SHA-256 hashes to the CVM's attested Portal session key via `POST /sign-message`, serves the HTTPS OpenAI-compatible API + Dashboard on `:8443`, and exposes a read-only HTTP bootstrap dashboard on `:8000` (plaintext inference on `:8000` is rejected with HTTP `426`).
  - `sglang` (`gpu = true`, `atakit-portal = false`, internal-only): downloads pinned `Qwen/Qwen4-35B-A3B-FP8` commit `4d35041fcd017a5608bd83bb65388757919d029c` to an unencrypted persistent `128GB` disk (`/models`), verifies **all 46 files** by exact byte size and full streaming SHA-256 against the measured `model-manifest.json` (`0x8d752a9ff9c813e24abdfdb831cebbc2c81ea97e231e983c5eb9e8f72c1a1d57`) on **every boot** (removing any unexpected files), and launches SGLang strictly in offline mode (`HF_HUB_OFFLINE=1`) with all FP8 experts + FP8 PLE table resident on the 96 GB Blackwell GPU (`--no-ple-offload-embedding`, `--qsa-indexer-dtype fp8_e4m3`, FlashInfer GDN, Blackwell `fp4_e4m3_block16` KV cache).
- **Attested self-signed TLS + Signed Inference Receipts:**
  - Every `POST /v1/chat/completions` (streaming or non-streaming) produces an in-memory **Portal-signed inference receipt** (`GET /v1/attestation/receipt/{request_id}`).
- **MTP speculative decoding enabled by default (`SGLANG_ENABLE_MTP=1`):**
  - Launches SGLang with `--speculative-algorithm NEXTN --speculative-num-steps 3 --speculative-eagle-topk 1 --speculative-num-draft-tokens 4` (set `SGLANG_ENABLE_MTP=0` to disable).

## Benchmarks (`g4-standard-48`, AMD SEV + 1× RTX PRO 6000 Blackwell 96 GB)

Measured live over HTTPS with `llama-benchy 0.4.0` (`--no-cache`, `pp=2048`, `tg=128`, Blackwell FP4 KV pool `1.78M` tokens, `max_model_len=1,048,576`):

| Workload | Baseline (No MTP) | MTP Enabled (`NEXTN`, default) |
| :--- | ---: | ---: |
| Single-stream `tg128` (`d=0 → 262K`) | 144.5 – 152.3 t/s | **170.3 – 190.8 t/s** (+18% to +29%) |
| 1024-tok Python coding (server decode) | ~148 t/s | **218 – 224.5 t/s** (`accept len 2.55–2.62`) |
| Single-stream 500K prefill / decode (`d=500K`) | 21,607 t/s (22.8s) / 138.8 t/s | — |
| Concurrent `tg128` (`c=4` / `c=8`, `d=0`) | 464.2 / 664.5 t/s | **487.8 / 688.2 t/s** (peak **838 t/s** @ `c=8`) |
| Concurrent deep prefill (`4 × 264K = 1.06M` KV) | 23,785 t/s total | — |

## Build from source

Use Linux x86-64, Podman and Atakit v0.8.2. The commands assume you configured
a signing key named `publisher` in Atakit. Keep private keys outside the
checkout. The test build produced a 3.70 GiB archive. Allow extra space for
container images and build files. The worker downloads the 56.04 GiB of model
files on first boot.

Start at the root of this checkout. Use the current format 18 source and
its verification client together. The original `sglang-qwen4-35b-a3b/v0.1.0`
Git tag predates the four verifierd routes.

```bash
cd sglang-qwen4-35b-a3b
mkdir -p .runtime
atakit workload build -d . --engine podman --signing-key publisher -o .runtime
```

## Prepare trust packs

A trust pack is a signed file that tells Atakit what to accept during
verification. Create one for your build and one for Google's platform
certificate. Download the GCP measurement pack for Automata Linux v0.4.2
and its matching `.sig` and `.pubkey` files from the
[image release](https://github.com/automata-network/automata-linux/releases/tag/v0.4.2)
into `.runtime/`. Keep the original filenames.

```bash
atakit trust-pack fetch-roots --platform gcp-sev --out-dir .runtime/roots \
  --write-collateral-config
atakit keys show publisher
```

Check the Google root fingerprint and the image publisher's public key
against independent trusted copies before signing. Set `PUBKEY` to the
**public key** printed by `atakit keys show publisher`. Use the same Bash
session for the commands below.

```bash
PUBKEY='<publisher-public-key-hex>'
ARCHIVE=.runtime/sglang-qwen4-35b-a3b-v0.1.0.atawl
atakit trust-pack build workload "$ARCHIVE" \
  --measurement-pack .runtime/automata-linux-v0.4.2-gcp.measurement-pack.json \
  --signing-key publisher --valid-for 7d --out .runtime/workload.atatp
atakit trust-pack build collateral --config .runtime/roots/collateral.toml \
  --signing-key publisher --valid-for 7d --out .runtime/collateral.atatp
```

## Deploy on G4 Spot

Download and verify `automata-linux-v0.4.2-gcp.atabi` from the same image
release. Run `atakit image import .runtime/automata-linux-v0.4.2-gcp.atabi`
if your Atakit image store does not already contain the GCP image.
Configure a GCP target named `g4-spot` with `vmtype = "g4-standard-48"`,
`spot = true`, `registration = "off"` and your owner key. Choose a zone with
G4 capacity. Limit access to the gateway and Portal before sending requests.

```bash
TRUST=(
  --no-chain
  --collateral-trust-pack .runtime/collateral.atatp --collateral-publisher-key "$PUBKEY"
  --workload-trust-pack .runtime/workload.atatp --workload-publisher-key "$PUBKEY"
)
atakit cloud deploy "$ARCHIVE" --name qwen4-35b-a3b \
  --image automata-linux:v0.4.2 --target g4-spot --boot-disk-size 60GB \
  --disk-setup cache=create --disk-setup models=create \
  --init-upload-timeout 1800 "${TRUST[@]}"
atakit cloud status qwen4-35b-a3b --target g4-spot --live
```

To reuse a populated models disk, replace `--disk-setup models=create`
with `--attach-disk models=<existing-disk-name>`.

## Verify the GPU, HTTPS and a signed receipt

Set `VM_IP` to the address from `cloud status`. Wait for the worker to
finish checking the model files and start serving requests. The client uses
the verified session report to check the gateway certificate, then sends a
test prompt over HTTPS and verifies the receipt. Repeat after a restart.

```bash
VM_IP='<VM_IP>'
python3 -m venv .runtime/venv
.runtime/venv/bin/python -m pip install 'cryptography>=43,<47' 'aiohttp>=3.10,<4'
atakit cloud verify-session qwen4-35b-a3b --target g4-spot --host "$VM_IP" \
  --require-gpu --report .runtime/report.json "${TRUST[@]}" &&
.runtime/venv/bin/python client/verify_endpoint.py --host "$VM_IP" \
  --report .runtime/report.json --out .runtime/server.crt --prompt 'What is 17 + 25?'
```

For the browser Playground, check the browser's certificate SHA-256
fingerprint against the client's verified `cert_sha256` before sending
prompts to `https://<VM_IP>:8443/#playground`. For API calls, use the
verified certificate directly.

```bash
curl --cacert .runtime/server.crt "https://$VM_IP:8443/v1/chat/completions" \
  -H "Content-Type: application/json" \
  -d '{"model":"Qwen/Qwen4-35B-A3B-FP8","messages":[{"role":"user","content":"Hello!"}],"max_tokens":128}'
```

## Local unit tests

Use the Python environment created above. These tests run without a GPU.

```bash
.runtime/venv/bin/python -m unittest discover -s tests -v
```

## Verify with a local verifierd

[Start the pinned public verifierd image](../README.md#verifierd-v010)
on the client machine. The client sends `target_portal` to
`/v1/verify/portal/chain` or `/v1/verify/portal/trust-packs` according to
the trust file you select.

Use `--verifierd http://127.0.0.1:19372 --trust-file trust.json` with
`--base-image` and `--workload` set to the expected publisher-qualified references.
Supply a trusted local JSON file containing exactly one authority. For example,
replace these illustrative coordinates with the registry you trust.

```json
{"chain":{"rpc_url":"https://rpc.example","chain_id":560048,"session_registry":"0x1111111111111111111111111111111111111111"}}
```

For signed packs, supply `trust_packs` with one `workload` and an array called
`collateral`. Each entry contains `publisher_pubkey` and the full archive as
unpadded base64url in `data`. The client uses the corresponding live Portal route
and requires GPU verification. Never accept this file from the inference server.

The optional gateway preview uses `VERIFIERD_URL`, `EXPECTED_BASE_IMAGE_REF`,
`EXPECTED_WORKLOAD_REF` and `CHAIN_AUTHORITY_RPC_URL`, `CHAIN_AUTHORITY_CHAIN_ID`
and `CHAIN_AUTHORITY_SESSION_REGISTRY`. It is informational. Run the client independently.
