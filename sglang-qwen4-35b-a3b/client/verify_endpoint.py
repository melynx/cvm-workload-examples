#!/usr/bin/env python3
"""Zero-trust client verifier for the ATAKIT SGLang Qwen4-35B-A3B-FP8 HTTPS endpoint.

Workflow:
  1. Verifies CVM + NVIDIA Blackwell GPU attestation outside the CVM using either:
       - a running atakit-verifierd (--verifierd http://127.0.0.1:19372), OR
       - a verified JSON report from `atakit cloud verify-session --require-gpu --report ...`
  2. Fetches /v1/attestation/tls-cert.pem and /v1/attestation/tls-binding.json from the gateway.
  3. Cryptographically verifies that:
       - server.crt DER SHA-256 and SPKI SHA-256 match the TLS binding payload
       - weights_manifest_sha256 matches the expected pinned Qwen/Qwen4-35B-A3B-FP8 manifest (if given)
       - the Portal secp256k1 signature over ATAKIT_SESSION_SIGN_V1 || canonical_payload
         verifies under the ATTESTED session_pubkey from step 1
  4. Saves the verified self-signed server.crt to --out (ready for OpenWebUI, dsh, curl, SDKs).
  5. Performs a live TLS handshake to https://<host>:8443/health pinned strictly to --out.
  6. Optionally (--prompt) sends a chat request over verified TLS and verifies the signed receipt.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import secrets
import ssl
import sys
import urllib.request

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils


ATAKIT_SESSION_SIGN_DOMAIN = b"ATAKIT_SESSION_SIGN_V1"
DEFAULT_PINNED_WEIGHTS_SHA256 = "0x8d752a9ff9c813e24abdfdb831cebbc2c81ea97e231e983c5eb9e8f72c1a1d57"


def canonical_json_bytes(obj: dict) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")


def normalize_hex_bytes(value) -> str:
    if isinstance(value, list):
        return "0x" + bytes(value).hex()
    if isinstance(value, str):
        return value.lower() if value.startswith("0x") else "0x" + value.lower()
    raise ValueError(f"unsupported hex field type: {type(value)}")


def verify_secp256k1_portal_sig(
    *,
    message_bytes: bytes,
    signature_hex: str,
    session_pubkey_hex: str,
    expected_message_hash_hex: str | None = None,
) -> str:
    digest = hashlib.sha256(ATAKIT_SESSION_SIGN_DOMAIN + message_bytes).digest()
    digest_hex = "0x" + digest.hex()
    if expected_message_hash_hex and expected_message_hash_hex.lower() != digest_hex:
        raise ValueError(f"message_hash mismatch: expected {digest_hex}, got {expected_message_hash_hex}")

    sig_bytes = bytes.fromhex(signature_hex.removeprefix("0x"))
    if len(sig_bytes) not in (64, 65):
        raise ValueError(f"unexpected secp256k1 signature length: {len(sig_bytes)}")
    r = int.from_bytes(sig_bytes[0:32], "big")
    s = int.from_bytes(sig_bytes[32:64], "big")
    der_sig = utils.encode_dss_signature(r, s)

    pub_bytes = bytes.fromhex(session_pubkey_hex.removeprefix("0x"))
    pub_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256K1(), pub_bytes)
    pub_key.verify(der_sig, digest, ec.ECDSA(utils.Prehashed(hashes.SHA256())))
    return digest_hex


def extract_attested_session(report: dict) -> dict:
    checks = report.get("checks") or []
    if not checks:
        raise ValueError("attestation report contains no checks")
    failed = [c["name"] for c in checks if not c.get("valid")]
    if failed:
        raise ValueError(f"attestation checks failed: {failed}")
    if "verified" in report and not report["verified"]:
        raise ValueError("attestation report verified=false")

    gpu = report.get("gpu") or {}
    if gpu.get("status") != "verified":
        raise ValueError(f"GPU attestation not verified (status={gpu.get('status')!r})")

    session_id = normalize_hex_bytes(report["session_id"])
    raw_pub = report["session_public_key"]
    if isinstance(raw_pub, dict):
        session_pubkey = normalize_hex_bytes(raw_pub["key"])
    else:
        session_pubkey = normalize_hex_bytes(raw_pub)

    return {
        "session_id": session_id,
        "session_pubkey": session_pubkey,
        "check_count": len(checks),
        "gpu": gpu,
    }


def fetch_verifierd_report(
    *,
    verifierd_url: str,
    host: str,
    portal_port: int,
    base_image: str,
    workload: str,
    trust: dict,
) -> dict:
    if not base_image or not workload:
        raise ValueError("expected base image and workload references are required")
    if not isinstance(trust, dict) or set(trust) not in ({"chain"}, {"trust_packs"}):
        raise ValueError("supply exactly one chain or trust_packs object")
    route = "chain" if "chain" in trust else "trust-packs"
    body = {
        **trust,
        "target_portal": {"host": host, "port": portal_port},
        "base_image": base_image,
        "workload": workload,
        "require_gpu": True,
    }
    req = urllib.request.Request(
        f"{verifierd_url.rstrip('/')}/v1/verify/portal/{route}",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=370) as resp:
        if resp.status != 200:
            raise RuntimeError(f"verifierd returned HTTP {resp.status}")
        return json.loads(resp.read().decode("utf-8"))


def verify_and_pin_tls(
    *,
    attested: dict,
    cert_pem: bytes,
    binding: dict,
    expected_weights_sha256: str | None,
) -> dict:
    cert = x509.load_pem_x509_certificate(cert_pem)
    cert_der = cert.public_bytes(serialization.Encoding.DER)
    spki_der = cert.public_key().public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    cert_sha256 = "0x" + hashlib.sha256(cert_der).hexdigest()
    spki_sha256 = "0x" + hashlib.sha256(spki_der).hexdigest()

    payload = binding["payload"]
    if payload.get("domain") != "atakit-workload-tls-v1":
        raise ValueError(f"unexpected TLS binding domain: {payload.get('domain')!r}")
    if payload.get("tls_cert_sha256", "").lower() != cert_sha256:
        raise ValueError(f"cert SHA-256 mismatch: {cert_sha256} vs {payload.get('tls_cert_sha256')}")
    if payload.get("tls_spki_sha256", "").lower() != spki_sha256:
        raise ValueError(f"SPKI SHA-256 mismatch: {spki_sha256} vs {payload.get('tls_spki_sha256')}")
    if expected_weights_sha256:
        actual_w = payload.get("weights_manifest_sha256", "").lower()
        if actual_w != expected_weights_sha256.lower():
            raise ValueError(
                f"weights_manifest_sha256 mismatch: expected {expected_weights_sha256}, got {actual_w}"
            )

    sig = binding["portal_signature"]
    if sig["session_id"].lower() != attested["session_id"]:
        raise ValueError(
            f"TLS binding session_id {sig['session_id']} != attested session_id {attested['session_id']}"
        )
    if sig["session_pubkey"]["key"].lower() != attested["session_pubkey"]:
        raise ValueError("TLS binding session_pubkey does not match attested session_pubkey")

    verify_secp256k1_portal_sig(
        message_bytes=canonical_json_bytes(payload),
        signature_hex=sig["signature"],
        session_pubkey_hex=attested["session_pubkey"],
        expected_message_hash_hex=sig.get("message_hash"),
    )
    return {
        "cert_sha256": cert_sha256,
        "spki_sha256": spki_sha256,
        "model_id": payload["model_id"],
        "hf_revision": payload["hf_revision"],
        "weights_manifest_sha256": payload["weights_manifest_sha256"],
        "https_port": payload["https_port"],
    }


def verify_inference_receipt(
    *,
    attested: dict,
    receipt: dict,
    request_bytes: bytes,
    response_bytes: bytes,
    expected_nonce: str,
    expected_weights_sha256: str,
) -> None:
    payload = receipt["payload"]
    if payload.get("domain") != "atakit-inference-receipt-v1":
        raise ValueError(f"unexpected receipt domain: {payload.get('domain')!r}")
    if payload.get("client_nonce") != expected_nonce:
        raise ValueError("receipt client_nonce mismatch")
    if payload.get("weights_manifest_sha256", "").lower() != expected_weights_sha256.lower():
        raise ValueError("receipt weights_manifest_sha256 mismatch")
    req_sha = "0x" + hashlib.sha256(request_bytes).hexdigest()
    resp_sha = "0x" + hashlib.sha256(response_bytes).hexdigest()
    if payload.get("request_sha256", "").lower() != req_sha:
        raise ValueError(f"receipt request_sha256 mismatch: {payload.get('request_sha256')} != {req_sha}")
    if payload.get("response_sha256", "").lower() != resp_sha:
        raise ValueError(f"receipt response_sha256 mismatch: {payload.get('response_sha256')} != {resp_sha}")

    sig = receipt["portal_signature"]
    if sig["session_id"].lower() != attested["session_id"]:
        raise ValueError("receipt session_id does not match attested session_id")
    verify_secp256k1_portal_sig(
        message_bytes=canonical_json_bytes(payload),
        signature_hex=sig["signature"],
        session_pubkey_hex=attested["session_pubkey"],
        expected_message_hash_hex=sig.get("message_hash"),
    )


def main() -> int:
    ap = argparse.ArgumentParser(description="Verify ATAKIT SGLang Qwen4-35B-A3B-FP8 CVM + GPU + TLS endpoint")
    ap.add_argument("--host", required=True, help="CVM IP address or hostname")
    ap.add_argument("--https-port", type=int, default=8443)
    ap.add_argument("--http-port", type=int, default=8000, help="Bootstrap HTTP port for fetching server.crt")
    ap.add_argument("--portal-port", type=int, default=2024)
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--verifierd", help="URL of your local atakit-verifierd (e.g. http://127.0.0.1:19372)")
    src.add_argument("--report", type=Path, help="JSON report produced by `atakit cloud verify-session --require-gpu --report ...`")
    ap.add_argument("--trust-file", type=Path, help="Local JSON file with one chain or trust_packs object")
    ap.add_argument("--base-image", help="Expected base image ref (used with --verifierd)")
    ap.add_argument("--workload", help="Expected workload ref (used with --verifierd)")
    ap.add_argument(
        "--expected-weights-sha256",
        default=DEFAULT_PINNED_WEIGHTS_SHA256,
        help="Expected canonical weights_manifest_sha256 (pass '' to skip)",
    )
    ap.add_argument("--out", type=Path, default=Path("server.crt"), help="Where to save verified server.crt")
    ap.add_argument("--prompt", help="Optional test prompt to run over verified HTTPS and verify its signed receipt")
    args = ap.parse_args()

    # 1. Establish attested session_id + session_pubkey outside the CVM.
    if args.verifierd:
        if not (args.trust_file and args.base_image and args.workload):
            ap.error("--verifierd requires --trust-file, --base-image and --workload")
        print(f"[1/4] Verifying CVM + GPU attestation via {args.verifierd} ...")
        report = fetch_verifierd_report(
            verifierd_url=args.verifierd,
            host=args.host,
            portal_port=args.portal_port,
            base_image=args.base_image,
            workload=args.workload,
            trust=json.loads(args.trust_file.read_text()),
        )
    else:
        print(f"[1/4] Loading verified session report from {args.report} ...")
        report = json.loads(args.report.read_text("utf-8"))

    attested = extract_attested_session(report)
    print(
        f"      PASS: {attested['check_count']}/{attested['check_count']} checks, "
        f"GPU={attested['gpu'].get('driver_reference')} / {attested['gpu'].get('vbios_reference')}, "
        f"session_id={attested['session_id']}"
    )

    # 2. Fetch self-signed TLS cert & Portal-signed binding from the bootstrap port.
    bootstrap_base = f"http://{args.host}:{args.http_port}"
    print(f"[2/4] Fetching self-signed cert and Portal TLS binding from {bootstrap_base} ...")
    cert_pem = urllib.request.urlopen(f"{bootstrap_base}/v1/attestation/tls-cert.pem", timeout=15).read()
    binding = json.loads(
        urllib.request.urlopen(f"{bootstrap_base}/v1/attestation/tls-binding.json", timeout=15).read().decode("utf-8")
    )

    # 3. Verify cryptographic binding of server.crt + pinned weights hash to attested session_pubkey.
    print("[3/4] Verifying secp256k1 TLS binding signature against attested session_pubkey ...")
    verified_tls = verify_and_pin_tls(
        attested=attested,
        cert_pem=cert_pem,
        binding=binding,
        expected_weights_sha256=args.expected_weights_sha256 or None,
    )
    args.out.write_bytes(cert_pem)
    print(
        f"      PASS: saved verified certificate to {args.out} "
        f"(cert_sha256={verified_tls['cert_sha256']}, model={verified_tls['model_id']})"
    )

    # 4. Perform live HTTPS handshake strictly pinned to the verified self-signed cert.
    ssl_ctx = ssl.create_default_context(cafile=str(args.out))
    https_base = f"https://{args.host}:{args.https_port}"
    print(f"[4/4] Testing live pinned HTTPS handshake to {https_base}/health ...")
    with urllib.request.urlopen(f"{https_base}/health", context=ssl_ctx, timeout=15) as resp:
        health = json.loads(resp.read().decode("utf-8"))
    print(f"      PASS: HTTPS verified! health={health}")

    if args.prompt:
        nonce = secrets.token_hex(16)
        req_bytes = json.dumps(
            {
                "model": verified_tls["model_id"],
                "messages": [{"role": "user", "content": args.prompt}],
                "max_tokens": 256,
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            f"{https_base}/v1/chat/completions",
            data=req_bytes,
            headers={"Content-Type": "application/json", "X-Atakit-Nonce": nonce},
            method="POST",
        )
        with urllib.request.urlopen(req, context=ssl_ctx, timeout=180) as resp:
            resp_bytes = resp.read()
            request_id = resp.headers["X-Atakit-Request-Id"]
        receipt = json.loads(
            urllib.request.urlopen(
                f"{https_base}/v1/attestation/receipt/{request_id}", context=ssl_ctx, timeout=15
            ).read().decode("utf-8")
        )
        verify_inference_receipt(
            attested=attested,
            receipt=receipt,
            request_bytes=req_bytes,
            response_bytes=resp_bytes,
            expected_nonce=nonce,
            expected_weights_sha256=verified_tls["weights_manifest_sha256"],
        )
        reply = json.loads(resp_bytes.decode("utf-8"))["choices"][0]["message"]["content"]
        print(f"\n[Verified Inference Receipt PASS] request_id={request_id}\n{reply}")

    print(
        f"\nReady for OpenWebUI / dsh / curl:\n"
        f"  export SSL_CERT_FILE='{args.out.resolve()}'\n"
        f"  export REQUESTS_CA_BUNDLE='{args.out.resolve()}'\n"
        f"  export NODE_EXTRA_CA_CERTS='{args.out.resolve()}'\n"
        f"  export OPENAI_BASE_URL='{https_base}/v1'\n"
        f"  export OPENAI_API_KEY='atakit-cvm'\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
