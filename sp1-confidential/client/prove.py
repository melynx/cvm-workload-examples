"""Verify one fresh Atakit session, the service TLS key, receipt and SP1 proof."""
import argparse
import base64
import hashlib
import http.client as http_module
import ipaddress
import json
from pathlib import Path
import secrets
import ssl
import subprocess
import tempfile

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, utils


if __package__:
    from . import live
    from .blocks import BLOCKS, load, header
else:
    import live
    from blocks import BLOCKS, load, header


def quiet(stage, data):
    pass


def verify_signature(key, payload, signature):
    data = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    raw = bytes.fromhex(signature.removeprefix("0x"))
    if len(raw) not in (64, 65):
        raise ValueError("wrong signature length")
    der = utils.encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:64], "big"))
    key.verify(der, b"ATAKIT_SESSION_SIGN_V1" + data, ec.ECDSA(hashes.SHA256()))


def session(report):
    checks = report["checks"]
    if (not checks or any(c["valid"] is not True for c in checks)
            or report.get("verified", True) is not True or report["gpu"]["status"] != "verified"
            or report["attestation_mode"] != "hardware"):
        raise ValueError("VM, workload or GPU verification failed")
    sid = bytes(report["session_id"])
    if len(sid) != 32:
        raise ValueError("bad session ID")
    key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256K1(), bytes(report["session_public_key"]))
    return "0x" + sid.hex(), key


def attest(args):
    # Always run the local verifier, never load a report supplied by the endpoint.
    with tempfile.TemporaryDirectory() as root:
        output = Path(root) / "report.json"
        subprocess.run([
            "atakit", "cloud", "verify-session", args.instance, "--host", args.host,
            "--no-chain", "--require-gpu", "--report", str(output),
            "--workload-trust-pack", str(args.trust / "workload.atatp"),
            "--workload-publisher-key", args.publisher,
            "--collateral-trust-pack", str(args.trust / "collateral.atatp"),
            "--collateral-publisher-key", args.publisher,
        ], check=True, timeout=180)
        report = json.loads(output.read_bytes())
        return session(report), report


def request(host, identity, caller_cert, caller_key, n, http=8000, https=8443, emit=quiet, witness=None, block_hash=None):
    sid, key = identity
    bootstrap = http_module.HTTPConnection(host, http, timeout=30)
    try:
        bootstrap.request("GET", "/binding?session=" + sid)
        response = bootstrap.getresponse()
        if response.status != 200:
            raise ValueError(f"certificate bootstrap failed: HTTP {response.status}")
        binding = json.loads(response.read(16384))
    finally:
        bootstrap.close()
    der = base64.b64decode(binding["der"], validate=True)
    verify_signature(key, {"domain": "sp1-tls-v1", "session": sid, "cert": hashlib.sha256(der).hexdigest()},
                     binding["signature"])
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.load_verify_locations(cadata=ssl.DER_cert_to_PEM_cert(der))
    ctx.load_cert_chain(caller_cert, caller_key)
    conn = http_module.HTTPSConnection(host, https, context=ctx, timeout=1260)
    nonce = secrets.token_hex(32)
    try:
        conn.connect()
        if conn.sock.getpeercert(True) != der:
            raise ValueError("certificate mismatch")
        path, payload = "/prove", n.to_bytes(4, "big")
        if witness is not None:
            path = "/prove/ethereum"
            payload = n.to_bytes(8, "big") + bytes.fromhex(block_hash[2:]) + witness
        conn.request("POST", path, payload,
                     {"X-Nonce": nonce, "X-Session": sid})
        emit("tls", {"certificate": hashlib.sha256(der).hexdigest(), "session": sid,
                     "signature": binding["signature"], "protocol": conn.sock.version(),
                     "cipher": conn.sock.cipher()[0], "nonce": nonce, "binding": binding})
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError(f"proving failed: HTTP {response.status}, {response.read(4096)!r}")
        proof = response.read((64 << 20) + 1)
        if not 0 < len(proof) <= 64 << 20:
            raise ValueError("unexpected proof size")
        emit("prove", {"bytes": len(proof), "block": n, "nonce": nonce})
        domain = "sp1-rsp-compressed-v1" if n in BLOCKS else "sp1-fib-core-v1"
        receipt = {"domain": domain, "session": sid, "nonce": nonce, "n": n,
                   "proof": hashlib.sha256(proof).hexdigest()}
        if witness is not None:
            receipt.update(domain="sp1-rsp-mainnet-v1", blockHash=block_hash,
                           witness=hashlib.sha256(witness).hexdigest())
        signature = response.getheader("X-Receipt")
        if not signature:
            raise ValueError("missing receipt signature")
        verify_signature(key, receipt, signature)
        return proof, {"payload": receipt, "signature": signature}
    finally:
        conn.close()


def parser():
    p = argparse.ArgumentParser()
    p.add_argument("--host", required=True, type=lambda s: str(ipaddress.IPv4Address(s)))
    p.add_argument("--instance", required=True, help="saved Atakit target/instance")
    p.add_argument("--publisher", required=True)
    p.add_argument("--trust", required=True, type=Path)
    p.add_argument("--cert", required=True)
    p.add_argument("--key", required=True)
    p.add_argument("--verifier", required=True, type=Path)
    p.add_argument("--out", required=True, type=Path)
    return p


def run(args, n, out, emit=quiet):
    if n != "latest" and n not in BLOCKS and not 0 <= n <= 1000:
        raise ValueError("unsupported input")
    if out.exists():
        raise FileExistsError(out)
    witness = block_hash = None
    if n == "latest":
        block = live.read_block("latest")
        n = int(block["number"], 16)
        block_hash = block["hash"]
        emit("pin", {k: block[k] for k in ("number", "hash", "transactionCount", "gasUsed", "timestamp", "parentHash")})
        witness = live.execute(block, emit)
    identity, report = attest(args)
    emit("attest", {"session": identity[0], "checks": report["checks"], "gpu": report["gpu"],
                    "mode": report["attestation_mode"], "instance": args.instance, "host": args.host})
    binding = {}

    def step(stage, details):
        if stage == "tls":
            binding.update(details.pop("binding"))
        emit(stage, details)

    proof, receipt = request(args.host, identity, args.cert, args.key, n, emit=step, witness=witness, block_hash=block_hash)
    emit("receipt", receipt)
    with tempfile.TemporaryDirectory() as root:
        path = Path(root) / "proof.bin"
        path.write_bytes(proof)
        check = ["verify-live", block_hash] if witness else ["verify", str(n)]
        result = subprocess.run([str(args.verifier.resolve()), *check, str(path)],
                                stdout=subprocess.PIPE, text=True, timeout=300, check=True)
    info = {"output": result.stdout.strip()}
    if witness or n in BLOCKS:
        keys = [line.split()[-1] for line in result.stdout.splitlines()
                if line.startswith("Verified SP1 compressed proof with key ")]
        if len(keys) != 1 or f"Verified block {n} header" not in result.stdout:
            raise ValueError("missing SP1 verifier output")
        info["key"] = keys[0]
    emit("verify", info)
    artifacts = {"report.json": report, "binding.json": binding, "receipt.json": receipt}
    if witness:
        live.recheck(block)
        artifacts["header.json"] = block
        emit("header", {k: block[k] for k in ("hash", "stateRoot", "transactionsRoot", "receiptsRoot")})
    elif n in BLOCKS:
        block = load(n)
        encoded = header(block)
        # Same byte commitments checked in build.sh and compiled into the verifier.
        pinned = {21740136: "bd3be3149bda7649ef9c53e4356d47f20ec8f3622ebfde7275bd0696c5231dc0",
                  21000000: "37c3a5d3ab8888b119682ffdbed38f2d389ecacbcc165df73ee2d3cd580375e0"}
        if hashlib.sha256(encoded).hexdigest() != pinned[n]:
            raise ValueError("header differs from the local verifier fixture")
        artifacts["header.json"] = block
        emit("header", {"hash": block["hash"], "stateRoot": block["stateRoot"],
                        "transactionsRoot": block["transactionsRoot"], "receiptsRoot": block["receiptsRoot"],
                        "length": len(encoded)})
    out.mkdir(parents=True, exist_ok=False, mode=0o700)
    (out / "proof.bin").write_bytes(proof)
    for filename, data in artifacts.items():
        (out / filename).write_text(json.dumps(data, indent=2) + "\n")


def main():
    p = parser()
    p.add_argument("--n", type=lambda x: x if x == "latest" else int(x), default=10, help="latest, Fibonacci input or supported block height")
    args = p.parse_args()
    def display(stage, data):
        if stage == "progress":
            print(data["phase"], data["accounts"], "accounts,", data["slots"], "storage reads", flush=True)
        elif stage == "pin":
            print("Pinned mainnet block", int(data["number"], 16), data["hash"], flush=True)
        elif stage == "execute":
            print("RSP replay passed", data["cycles"], "cycles,", data["bytes"], "input bytes", flush=True)
        else:
            print(stage, data.get("output", "passed"), flush=True)

    run(args, args.n, args.out, display)
    print("Saved verified proof to", args.out)


if __name__ == "__main__":
    main()
