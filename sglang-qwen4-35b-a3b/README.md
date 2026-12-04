# Confidential SGLang · `Qwen/Qwen4-35B-A3B-FP8` on GCP G4

Format-17 ATAKIT confidential GPU workload serving native **FP8 `Qwen/Qwen4-35B-A3B-FP8`** (~56.04 GiB, 35B total / 3B active + 20B FP8 Per-Layer N-gram Embeddings, hybrid Gated DeltaNet + Qwen Sparse Attention, native 1M context) with **SGLang (PR #55182 Qwen4 support, `cu130`)** on a single GCP `g4-standard-48` (AMD SEV + 1× NVIDIA RTX PRO 6000 Blackwell 96 GB).

## Highlights

- **Option-A measured container image (no first-boot `pip install`):**
  - Built for Automata Linux v0.4.0 **Option A** storage (Podman's `graphroot` lives directly on `/atakit-portal/`, scaling with `--boot-disk-size` with no 8 GiB loopback cap).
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

## Build `.atawl`

```bash
cd /home/czl/work/cvm-workload-examples/sglang-qwen4-35b-a3b
atakit workload build -d . -o .
```

## Deploy on `g4-standard-48`

```bash
atakit cloud deploy ./sglang-qwen4-35b-a3b-v0.1.0.atawl \
  --name qwen4-35b-a3b \
  --image automata-linux:v0.4.0 \
  --target <your-g4-target> \
  --boot-disk-size 60GB \
  --disk-setup cache=create \
  --disk-setup models=create \
  --collateral-trust-pack ./collateral.atatp --collateral-publisher-key "$PUBKEY" \
  --workload-trust-pack ./workload.atatp --workload-publisher-key "$PUBKEY" \
  --init-upload-timeout 1800
```

To reuse an existing populated models disk across VM rebuilds, replace `--disk-setup models=create` with `--attach-disk models=<existing-disk-name>`.

## Verify Attestation & Query

```bash
export SSL_CERT_FILE="$PWD/server.crt"
export OPENAI_BASE_URL="https://<VM_IP>:8443/v1"
export OPENAI_API_KEY="atakit-cvm"

curl --cacert ./server.crt "https://<VM_IP>:8443/v1/chat/completions" \
  -H "Content-Type: application/json" \
  -d '{"model":"Qwen/Qwen4-35B-A3B-FP8","messages":[{"role":"user","content":"Hello!"}],"max_tokens":128}'
```

Qwen4 supports `reasoning_effort` (`"xhigh"`, `"high"`, `"low"`, `"off"`) and `enable_thinking` via `chat_template_kwargs`.

## Local Unit Tests

```bash
python3 -m unittest discover -s tests -v
```
