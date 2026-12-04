"""Self-signed TLS certificate generation and Portal session-key attestation binding.

Generates an ephemeral ECDSA P-256 self-signed CA-capable X.509 certificate for the
HTTPS inference endpoint (compatible with OpenWebUI, dsh, curl --cacert, Node.js
NODE_EXTRA_CA_CERTS, and Python SSL_CERT_FILE), and binds its exact DER & SPKI
SHA-256 digests to the CVM's attested Portal session key via POST /sign-message.
"""

from __future__ import annotations

from dataclasses import dataclass
import datetime as dt
import hashlib
import ipaddress
import json
from pathlib import Path
from typing import Iterable

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


ATAKIT_SESSION_SIGN_DOMAIN = b"ATAKIT_SESSION_SIGN_V1"
TLS_BINDING_DOMAIN = "atakit-workload-tls-v1"
RECEIPT_DOMAIN = "atakit-inference-receipt-v1"


@dataclass(frozen=True)
class SelfSignedTlsMaterial:
    cert_pem: bytes
    key_pem: bytes
    cert_der: bytes
    spki_der: bytes
    cert_sha256: str
    spki_sha256: str
    common_name: str
    san_ips: tuple[str, ...]
    san_dns: tuple[str, ...]
    not_before_iso: str
    not_after_iso: str
    serial_hex: str

    def write_ephemeral(self, directory: Path) -> tuple[Path, Path]:
        directory.mkdir(parents=True, exist_ok=True)
        directory.chmod(0o700)
        cert_path = directory / "server.crt"
        key_path = directory / "server.key"
        cert_path.write_bytes(self.cert_pem)
        cert_path.chmod(0o644)
        key_path.write_bytes(self.key_pem)
        key_path.chmod(0o600)
        return cert_path, key_path


def canonical_json_bytes(obj: dict) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")


def canonical_manifest_sha256(manifest: dict) -> str:
    return "0x" + hashlib.sha256(canonical_json_bytes(manifest)).hexdigest()


def generate_self_signed_tls(
    *,
    ips: Iterable[str] = (),
    dns_names: Iterable[str] = (),
    common_name: str | None = None,
    valid_days: int = 30,
) -> SelfSignedTlsMaterial:
    """Generate an ephemeral ECDSA P-256 self-signed cert suitable as a pinned CA/server cert."""
    private_key = ec.generate_private_key(ec.SECP256R1())
    public_key = private_key.public_key()

    san_ips_list: list[str] = []
    san_entries: list[x509.GeneralName] = []
    seen_ips: set[str] = set()
    for raw_ip in list(ips) + ["127.0.0.1"]:
        cleaned = (raw_ip or "").strip()
        if not cleaned or cleaned in seen_ips:
            continue
        try:
            addr = ipaddress.ip_address(cleaned)
        except ValueError:
            continue
        seen_ips.add(str(addr))
        san_ips_list.append(str(addr))
        san_entries.append(x509.IPAddress(addr))

    san_dns_list: list[str] = []
    seen_dns: set[str] = set()
    for raw_dns in ["localhost"] + list(dns_names):
        cleaned = (raw_dns or "").strip().lower()
        if not cleaned or cleaned in seen_dns:
            continue
        seen_dns.add(cleaned)
        san_dns_list.append(cleaned)
        san_entries.append(x509.DNSName(cleaned))

    cn = common_name or (san_ips_list[0] if san_ips_list else "sglang-qwen4-35b-a3b.cvm.local")
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    not_before = now - dt.timedelta(minutes=5)
    not_after = now + dt.timedelta(days=valid_days)

    subject = x509.Name(
        [
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Automata ATAKIT Confidential Inference"),
            x509.NameAttribute(NameOID.COMMON_NAME, cn),
        ]
    )

    builder = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(public_key)
        .serial_number(x509.random_serial_number())
        .not_valid_before(not_before)
        .not_valid_after(not_after)
        # CA:TRUE with pathlen:0 allows clients (OpenSSL 3, Node.js, Python, curl --cacert)
        # to pin this exact self-signed server certificate directly as a trust root.
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(public_key), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(public_key), critical=False)
        .add_extension(x509.SubjectAlternativeName(san_entries), critical=False)
    )

    cert = builder.sign(private_key=private_key, algorithm=hashes.SHA256())
    cert_der = cert.public_bytes(serialization.Encoding.DER)
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)
    key_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    spki_der = public_key.public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )

    return SelfSignedTlsMaterial(
        cert_pem=cert_pem,
        key_pem=key_pem,
        cert_der=cert_der,
        spki_der=spki_der,
        cert_sha256="0x" + hashlib.sha256(cert_der).hexdigest(),
        spki_sha256="0x" + hashlib.sha256(spki_der).hexdigest(),
        common_name=cn,
        san_ips=tuple(san_ips_list),
        san_dns=tuple(san_dns_list),
        not_before_iso=not_before.isoformat().replace("+00:00", "Z"),
        not_after_iso=not_after.isoformat().replace("+00:00", "Z"),
        serial_hex=format(cert.serial_number, "x"),
    )


def build_tls_binding_payload(
    *,
    tls: SelfSignedTlsMaterial,
    workload_name: str,
    model_id: str,
    hf_revision: str,
    weights_manifest_sha256: str,
    https_port: int,
) -> dict:
    return {
        "domain": TLS_BINDING_DOMAIN,
        "format": 1,
        "workload": workload_name,
        "model_id": model_id,
        "hf_revision": hf_revision,
        "weights_manifest_sha256": weights_manifest_sha256,
        "https_port": https_port,
        "tls_cert_sha256": tls.cert_sha256,
        "tls_spki_sha256": tls.spki_sha256,
        "tls_san_ips": list(tls.san_ips),
        "tls_san_dns": list(tls.san_dns),
        "tls_not_before": tls.not_before_iso,
        "tls_not_after": tls.not_after_iso,
    }


def verify_portal_secp256k1_signature(
    *,
    message_bytes: bytes,
    signature_hex: str,
    session_pubkey_hex: str,
    expected_message_hash_hex: str | None = None,
) -> str:
    """Verify a Portal POST /sign-message (hash_fn='sha256') secp256k1 signature.

    Returns the recomputed 0x-prefixed SHA-256 message hash on success, or raises ValueError.
    """
    digest = hashlib.sha256(ATAKIT_SESSION_SIGN_DOMAIN + message_bytes).digest()
    digest_hex = "0x" + digest.hex()
    if expected_message_hash_hex and expected_message_hash_hex.lower() != digest_hex:
        raise ValueError(f"message_hash mismatch: expected {digest_hex}, got {expected_message_hash_hex}")

    sig_bytes = bytes.fromhex(signature_hex.removeprefix("0x"))
    if len(sig_bytes) not in (64, 65):
        raise ValueError(f"unexpected signature length: {len(sig_bytes)}")
    r = int.from_bytes(sig_bytes[0:32], "big")
    s = int.from_bytes(sig_bytes[32:64], "big")
    der_sig = utils.encode_dss_signature(r, s)

    pub_bytes = bytes.fromhex(session_pubkey_hex.removeprefix("0x"))
    pub_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256K1(), pub_bytes)
    try:
        pub_key.verify(der_sig, digest, ec.ECDSA(utils.Prehashed(hashes.SHA256())))
    except Exception as exc:
        raise ValueError(f"secp256k1 signature verification failed: {exc}") from exc
    return digest_hex
