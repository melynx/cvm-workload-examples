# Confidential SGLang · `Qwen/Qwen3.8-27B` (BF16) on GCP G4

Format-18 ATAKIT confidential GPU workload serving full **BF16 `Qwen/Qwen3.8-27B`** (~51.8 GiB) with **SGLang v1.0.0 (`cu130`)** on a single GCP `g4-standard-48` (AMD SEV + 1× NVIDIA RTX PRO 6000 Blackwell 96 GB).

## Highlights

- **Privilege-separated two-container design:**
  - `gateway` (`gpu = false`, `atakit-portal = true`, `ip-env = true`): generates an ephemeral ECDSA P-256 self-signed CA-capable TLS certificate (with `ATAKIT_PUBLIC_IP` SAN), binds its DER & SPKI SHA-256 hashes to the CVM's attested Portal session key via `POST /sign-message`, serves the HTTPS OpenAI-compatible API + Dashboard on `:8443`, and exposes a read-only HTTP bootstrap dashboard on `:8000` (plaintext inference on `:8000` is rejected with HTTP `426`).
  - `sglang` (`gpu = true`, `atakit-portal = false`, internal-only): downloads pinned `Qwen/Qwen3.8-27B` commit `37561816e66b5b9153b1b64c10968c18c1e6f4a0` to an unencrypted persistent `128GB` disk (`/models`), verifies **all 28 files** by exact byte size and full streaming SHA-256 against the measured `model-manifest.json` (`0x6c53dcbdf1b25f5d5e09922d4d3aedc298f5c03ae72945600158b149273c432e`) on **every boot** (removing any unexpected files), and launches SGLang strictly in offline mode (`HF_HUB_OFFLINE=1`).
- **Attested self-signed TLS + Dashboard:**
  - Dashboard (`http://<VM_IP>:8000` or `https://<VM_IP>:8443`) displays the served model, real-time weight download/SHA-256 verification status, live CVM + NVIDIA Blackwell SPDM 1.1 attestation evidence, one-click `server.crt` download, and copy-paste snippets for **OpenWebUI**, **`dsh` / `curl`**, and **Python OpenAI SDK**.
  - Every `POST /v1/chat/completions` (streaming or non-streaming) produces an in-memory **Portal-signed inference receipt** (`GET /v1/attestation/receipt/{request_id}`).

## Build `.atawl`

```bash
# From the root of this checkout
cd sglang-qwen38-27b
atakit workload build -d . -o .
```

> Note: Targets Automata Linux v0.4.2 **Option A** storage (Podman's `graphroot` lives directly on `/atakit-portal/`, scaling with `--boot-disk-size` with no 8 GiB loopback cap). The SHA-256 hash-locked `sglang/requirements.lock` (`sglang==1.0.0`, `torch==2.14.1+cu130`, `sglang-kernel==0.4.11`, `flashinfer-python==0.7.4`, `transformers==5.19.0`) is baked directly into `/opt/venv` inside the measured `sglang` container image (zero first-boot `pip install`). Only a small **TPM-encrypted `10GB` `[disks.cache]` disk** (`access = ["read", "write", "execute"]`) is needed for Triton/FlashInfer JIT caches, alongside the **unencrypted `128GB` `[disks.models]` disk** (`access = ["read", "write"]`, reusable via `--attach-disk`).

## Deploy on `g4-standard-48`

```bash
atakit cloud deploy ./sglang-qwen38-27b-v0.2.0.atawl \
  --name qwen38-27b \
  --image automata-linux:v0.4.2 \
  --target <your-g4-target> \
  --boot-disk-size 60GB \
  --disk-setup cache=create \
  --disk-setup models=create \
  --collateral-trust-pack ./collateral.atatp --collateral-publisher-key "$PUBKEY" \
  --workload-trust-pack ./workload.atatp --workload-publisher-key "$PUBKEY" \
  --init-upload-timeout 1800
```

To reuse an existing populated models disk (skipping the 51.8 GiB HuggingFace download), replace `--disk-setup models=create` with `--attach-disk models=<existing-disk-name>`.

## Verify Attestation & Connect OpenWebUI / `dsh`

### 1. Independently verify CVM + Blackwell GPU attestation & pin `server.crt`

Using `atakit cloud verify-session`:

```bash
atakit cloud verify-session qwen38-27b --host <VM_IP> --require-gpu \
  --workload-trust-pack ./workload.atatp --workload-publisher-key "$PUBKEY" \
  --collateral-trust-pack ./collateral.atatp --collateral-publisher-key "$PUBKEY" \
  --report ./verify-report.json

python3 client/verify_endpoint.py \
  --host <VM_IP> \
  --report ./verify-report.json \
  --out ./server.crt \
  --prompt "Hello, confirm your model."
```

Alternatively, [start verifierd and prepare your trust file](#verify-with-a-local-verifierd), then run the client.

```bash
python3 client/verify_endpoint.py \
  --host <VM_IP> \
  --verifierd http://127.0.0.1:19372 --trust-file trust.json \
  --base-image "$BASE_IMAGE_REF" --workload "$WORKLOAD_REF" \
  --out ./server.crt
```

### 2. Connect OpenWebUI with the verified `server.crt`

```bash
docker run -d -p 3000:8080 \
  -v "$PWD/server.crt:/etc/ssl/certs/atakit-cvm.crt:ro" \
  -e OPENAI_API_BASE_URL="https://<VM_IP>:8443/v1" \
  -e OPENAI_API_KEY="atakit-cvm" \
  -e SSL_CERT_FILE="/etc/ssl/certs/atakit-cvm.crt" \
  -e REQUESTS_CA_BUNDLE="/etc/ssl/certs/atakit-cvm.crt" \
  -e NODE_EXTRA_CA_CERTS="/etc/ssl/certs/atakit-cvm.crt" \
  ghcr.io/open-webui/open-webui:main
```

### 3. Connect `dsh` / `curl` / Python OpenAI SDK

```bash
export SSL_CERT_FILE="$PWD/server.crt"
export REQUESTS_CA_BUNDLE="$PWD/server.crt"
export OPENAI_BASE_URL="https://<VM_IP>:8443/v1"
export OPENAI_API_KEY="atakit-cvm"

curl --cacert ./server.crt "https://<VM_IP>:8443/v1/chat/completions" \
  -H "Content-Type: application/json" \
  -d '{"model":"Qwen/Qwen3.8-27B","messages":[{"role":"user","content":"Hello!"}],"max_tokens":128}'
```

## Local Unit Tests

```bash
python3 -m unittest discover -s tests -v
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
