"""End-to-end unit tests for the sglang-qwen4-35b-a3b confidential GPU workload."""

from __future__ import annotations

import asyncio
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import secrets
import ssl
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils


ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "sglang"))
sys.path.insert(0, str(ROOT / "gateway"))
sys.path.insert(0, str(ROOT / "client"))

import entrypoint as sglang_ep  # noqa: E402
import tls_attest  # noqa: E402
import app as gateway_app  # noqa: E402
import verify_endpoint  # noqa: E402


class VerifierdRequestTests(unittest.TestCase):
    def test_live_authorities(self):
        import verify_endpoint
        from unittest.mock import patch

        for field, route in (("chain", "chain"), ("trust_packs", "trust-packs")):
            with patch("urllib.request.urlopen") as send:
                reply = send.return_value.__enter__.return_value
                reply.status = 200
                reply.read.return_value = b'{"verified":true}'
                verify_endpoint.fetch_verifierd_report(
                    verifierd_url="http://localhost:9100", host="vm.example",
                    portal_port=2024, base_image="base", workload="model", trust={field: {}}
                )
                request = send.call_args.args[0]
                self.assertEqual(request.full_url, "http://localhost:9100/v1/verify/portal/" + route)
                self.assertEqual(json.loads(request.data), {
                    "target_portal": {"host": "vm.example", "port": 2024},
                    "base_image": "base", "workload": "model", "require_gpu": True, field: {},
                })

    def test_reject_mixed_authorities(self):
        import verify_endpoint

        with self.assertRaises(ValueError):
            verify_endpoint.fetch_verifierd_report(
                verifierd_url="http://localhost:9100", host="vm.example",
                portal_port=2024, base_image="base", workload="model",
                trust={"chain": {}, "trust_packs": {}},
            )


class ManifestTests(unittest.TestCase):
    def test_manifest_consistency_and_pinned_digest(self) -> None:
        sglang_m = json.loads((ROOT / "sglang/model-manifest.json").read_text("utf-8"))
        gw_m = json.loads((ROOT / "gateway/model-manifest.json").read_text("utf-8"))
        self.assertEqual(sglang_m, gw_m)
        self.assertEqual(sglang_m["model_id"], "Qwen/Qwen4-35B-A3B-FP8")
        self.assertEqual(sglang_m["precision"], "fp8")
        self.assertEqual(sglang_m["file_count"], len(sglang_m["files"]))
        self.assertEqual(sglang_m["file_count"], 46)
        shards = [f for f in sglang_m["files"] if f["path"].endswith(".safetensors")]
        self.assertEqual(len(shards), 33)
        for entry in sglang_m["files"]:
            self.assertEqual(len(entry["sha256"]), 64)
            bytes.fromhex(entry["sha256"])
            self.assertGreater(entry["size"], 0)
        digest = tls_attest.canonical_manifest_sha256(sglang_m)
        self.assertEqual(digest, sglang_ep.canonical_manifest_sha256(sglang_m))
        self.assertEqual(digest, verify_endpoint.DEFAULT_PINNED_WEIGHTS_SHA256)

    def test_qwen4_launch_flags_for_blackwell(self) -> None:
        sglang_m = json.loads((ROOT / "sglang/model-manifest.json").read_text("utf-8"))
        cmd = sglang_ep.build_sglang_cmd(Path("/opt/venv/bin/python"), sglang_m, Path("/models/m"), 30000)
        self.assertIn("--no-ple-offload-embedding", cmd)
        self.assertIn("--qsa-indexer-dtype", cmd)
        self.assertIn("fp8_e4m3", cmd)
        self.assertIn("--linear-attn-prefill-backend", cmd)
        self.assertIn("flashinfer", cmd)
        self.assertIn("--reasoning-parser", cmd)
        self.assertIn("qwen4", cmd)
        self.assertIn("--tool-call-parser", cmd)
        self.assertIn("--trust-remote-code", cmd)
        # MTP speculative decoding (NEXTN) is enabled by default for Qwen4 Blackwell.
        self.assertIn("--speculative-algorithm", cmd)
        self.assertIn("NEXTN", cmd)
        self.assertIn("--speculative-num-steps", cmd)
        self.assertIn("--speculative-num-draft-tokens", cmd)


class WeightVerificationTests(unittest.TestCase):
    def test_download_verify_reuse_and_tamper_detection(self) -> None:
        f1 = b"fake-config-json-content"
        f2 = b"0123456789abcdef" * 1024
        manifest = {
            "format": 1,
            "model_id": "Qwen/Qwen4-35B-A3B-FP8",
            "served_model_name": "Qwen/Qwen4-35B-A3B-FP8",
            "precision": "fp8",
            "hf_revision": "deadbeef",
            "total_bytes": len(f1) + len(f2),
            "file_count": 2,
            "files": [
                {"path": "config.json", "size": len(f1), "sha256": hashlib.sha256(f1).hexdigest()},
                {"path": "weights.safetensors", "size": len(f2), "sha256": hashlib.sha256(f2).hexdigest()},
            ],
        }
        served = {
            "/Qwen/Qwen4-35B-A3B-FP8/resolve/deadbeef/config.json": f1,
            "/Qwen/Qwen4-35B-A3B-FP8/resolve/deadbeef/weights.safetensors": f2,
        }
        hits = {"count": 0}

        class MockHF(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_GET(self):
                if self.path not in served:
                    self.send_error(404)
                    return
                hits["count"] += 1
                data = served[self.path]
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        server = ThreadingHTTPServer(("127.0.0.1", 0), MockHF)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as td:
                model_dir = Path(td) / "model"
                state = sglang_ep.RuntimeState(manifest, sglang_ep.canonical_manifest_sha256(manifest))
                import os

                old_ep = os.environ.get("HF_ENDPOINT")
                os.environ["HF_ENDPOINT"] = f"http://127.0.0.1:{server.server_port}"
                try:
                    # 1. First boot downloads & verifies.
                    sglang_ep.prepare_weights(manifest, model_dir, state)
                    self.assertEqual(hits["count"], 2)
                    self.assertEqual(state.snapshot()["verified_files"], 2)

                    # 2. Inject unexpected file on unencrypted disk -> strict verifier cleans it.
                    (model_dir / "evil.bin").write_bytes(b"tamper")
                    sglang_ep.prepare_weights(manifest, model_dir, state)
                    self.assertEqual(hits["count"], 2)  # Reused verified cache without re-download
                    self.assertFalse((model_dir / "evil.bin").exists())

                    # 3. Tamper 1 byte in weights -> strict verifier fails closed.
                    bad = bytearray(f2)
                    bad[0] ^= 0xFF
                    (model_dir / "weights.safetensors").write_bytes(bytes(bad))
                    with self.assertRaises(RuntimeError):
                        sglang_ep.verify_directory_strict(manifest, model_dir, state)
                finally:
                    if old_ep is None:
                        os.environ.pop("HF_ENDPOINT", None)
                    else:
                        os.environ["HF_ENDPOINT"] = old_ep
        finally:
            server.shutdown()
            server.server_close()


class GatewayAndClientVerifierTests(unittest.IsolatedAsyncioTestCase):
    async def test_full_tls_binding_receipts_and_rotation(self) -> None:
        from aiohttp import web

        def make_session():
            priv = ec.generate_private_key(ec.SECP256K1())
            pub_bytes = priv.public_key().public_bytes(
                serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
            )
            pub_hex = "0x" + pub_bytes.hex()
            sid = "0x" + secrets.token_hex(32)
            fp = "0x" + hashlib.sha256(pub_bytes).hexdigest()
            return {"priv": priv, "pub_hex": pub_hex, "sid": sid, "fp": fp}

        current_sess = make_session()

        # Mock Portal Unix socket server implementing exact v0.4.0 workload routes.
        portal_app = web.Application()

        async def portal_status(_req):
            return web.json_response(
                {
                    "state": "Running",
                    "session": {
                        "session_id": current_sess["sid"],
                        "session_pubkey": current_sess["pub_hex"],
                    },
                }
            )

        async def portal_evidence(req):
            import base64

            chal_b64 = req.query.get("challenge", "")
            raw = base64.urlsafe_b64decode(chal_b64 + "=" * (-len(chal_b64) % 4))
            assert len(raw) == 32, f"expected 32-byte base64url challenge, got {len(raw)}"
            return web.json_response(
                {
                    "evidence_bundle": {
                        "format": 3,
                        "attestation_mode": "hardware",
                        "session_id": current_sess["sid"],
                        "workload_id": "0x" + "11" * 32,
                        "base_image_id": "0x" + "22" * 32,
                        "binding_mode": "local",
                        "challenge": chal_b64,
                        "gpu_attestation": {
                            "kind": "nvidia-spdm-1.1",
                            "report": "AAAA",
                            "certificate_chain": "BBBB",
                            "auxiliary": None,
                        },
                    },
                    "signature": "0x" + "aa" * 65,
                }
            )

        async def portal_sign(req):
            body = await req.json()
            if "expected_session_id" in body and body["expected_session_id"] != current_sess["sid"]:
                return web.json_response({"error": "session_id_mismatch"}, status=409)
            msg = bytes.fromhex(body["message"].removeprefix("0x"))
            digest = hashlib.sha256(tls_attest.ATAKIT_SESSION_SIGN_DOMAIN + msg).digest()
            der_sig = current_sess["priv"].sign(digest, ec.ECDSA(utils.Prehashed(hashes.SHA256())))
            r, s = utils.decode_dss_signature(der_sig)
            sig65 = r.to_bytes(32, "big") + s.to_bytes(32, "big") + b"\x1b"
            return web.json_response(
                {
                    "hash_fn": "sha256",
                    "message_hash": "0x" + digest.hex(),
                    "signature": "0x" + sig65.hex(),
                    "session_id": current_sess["sid"],
                    "session_pubkey": {
                        "type_id": 3,
                        "key": current_sess["pub_hex"],
                        "fingerprint": current_sess["fp"],
                    },
                }
            )

        portal_app.router.add_get("/portal-external-api/status", portal_status)
        portal_app.router.add_get("/portal-external-api/session/evidence-bundle", portal_evidence)
        portal_app.router.add_post("/sign-message", portal_sign)

        # Mock SGLang backend (non-streaming + streaming SSE + status).
        sglang_app = web.Application()

        async def sglang_chat(req):
            data = await req.json()
            if data.get("stream"):
                resp = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
                await resp.prepare(req)
                await resp.write(b'data: {"choices":[{"delta":{"content":"Hi"}}]}\n\n')
                await resp.write(b"data: [DONE]\n\n")
                await resp.write_eof()
                return resp
            return web.json_response(
                {
                    "id": "chatcmpl-test",
                    "model": "Qwen/Qwen4-35B-A3B-FP8",
                    "choices": [{"message": {"role": "assistant", "content": "Qwen4-35B-A3B online."}}],
                }
            )

        async def sglang_status(_req):
            return web.json_response({"phase": "ready", "sglang_ready": True, "verified_files": 28})

        sglang_app.router.add_post("/v1/chat/completions", sglang_chat)
        sglang_app.router.add_get("/status", sglang_status)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            sock_path = str(td_path / "portal.sock")

            portal_runner = web.AppRunner(portal_app)
            await portal_runner.setup()
            await web.UnixSite(portal_runner, sock_path).start()

            sglang_runner = web.AppRunner(sglang_app)
            await sglang_runner.setup()
            sglang_site = web.TCPSite(sglang_runner, "127.0.0.1", 0)
            await sglang_site.start()
            sglang_port = sglang_site._server.sockets[0].getsockname()[1]

            manifest = json.loads((ROOT / "gateway/model-manifest.json").read_text("utf-8"))
            tls = tls_attest.generate_self_signed_tls(ips=["127.0.0.1"], dns_names=["localhost"])
            cert_path, key_path = tls.write_ephemeral(td_path / "tls")
            ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ssl_ctx.load_cert_chain(str(cert_path), str(key_path))

            gw_state = gateway_app.GatewayState(
                manifest=manifest,
                tls=tls,
                portal=gateway_app.PortalSocketClient(sock_path),
                sglang_url=f"http://127.0.0.1:{sglang_port}",
                sglang_status_url=f"http://127.0.0.1:{sglang_port}/status",
                https_port=8443,
                http_port=8000,
                portal_port=2024,
                workload_name="sglang-qwen4-35b-a3b",
                public_ip="127.0.0.1",
                internal_ip="127.0.0.1",
                verifierd_url=None,
            )

            https_runner = web.AppRunner(gateway_app.build_app(gw_state, allow_inference=True))
            await https_runner.setup()
            https_site = web.TCPSite(https_runner, "127.0.0.1", 0, ssl_context=ssl_ctx)
            await https_site.start()
            https_port = https_site._server.sockets[0].getsockname()[1]
            gw_state.https_port = https_port

            http_runner = web.AppRunner(gateway_app.build_app(gw_state, allow_inference=False))
            await http_runner.setup()
            http_site = web.TCPSite(http_runner, "127.0.0.1", 0)
            await http_site.start()
            http_port = http_site._server.sockets[0].getsockname()[1]

            try:
                # 1. Plaintext HTTP serves dashboard & cert, but blocks inference with 426.
                def http_get(path: str) -> bytes:
                    return urllib.request.urlopen(f"http://127.0.0.1:{http_port}{path}", timeout=5).read()

                dash_html = await asyncio.to_thread(http_get, "/")
                self.assertIn(b"Qwen4-35B-A3B", dash_html)

                def http_post_chat():
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{http_port}/v1/chat/completions",
                        data=b"{}",
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    urllib.request.urlopen(req, timeout=5)

                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    await asyncio.to_thread(http_post_chat)
                self.assertEqual(ctx.exception.code, 426)

                # 2. Fetch cert + binding and verify with client/verify_endpoint.py against attested report.
                pem = await asyncio.to_thread(http_get, "/v1/attestation/tls-cert.pem")
                binding = json.loads((await asyncio.to_thread(http_get, "/v1/attestation/tls-binding.json")).decode())
                mock_report = {
                    "verified": True,
                    "session_id": current_sess["sid"],
                    "session_public_key": {"type_id": 3, "key": current_sess["pub_hex"]},
                    "gpu": {
                        "status": "verified",
                        "driver_reference": "NV_GPU_CC_DRIVER_GB202_580.196.07",
                        "vbios_reference": "NV_GPU_VBIOS_G153_0210_895_9802C40002",
                    },
                    "checks": [{"name": "gpu-ocsp", "valid": True}],
                }
                attested = verify_endpoint.extract_attested_session(mock_report)
                pinned = verify_endpoint.verify_and_pin_tls(
                    attested=attested,
                    cert_pem=pem,
                    binding=binding,
                    expected_weights_sha256=verify_endpoint.DEFAULT_PINNED_WEIGHTS_SHA256,
                )
                self.assertEqual(pinned["cert_sha256"], tls.cert_sha256)

                # Reject wrong weights hash.
                with self.assertRaises(ValueError):
                    verify_endpoint.verify_and_pin_tls(
                        attested=attested,
                        cert_pem=pem,
                        binding=binding,
                        expected_weights_sha256="0x" + "00" * 32,
                    )

                # 3. Live HTTPS chat (non-streaming + streaming) strictly pinned to downloaded server.crt.
                pinned_crt = td_path / "pinned.crt"
                pinned_crt.write_bytes(pem)
                client_ssl = ssl.create_default_context(cafile=str(pinned_crt))

                def call_chat(stream: bool):
                    nonce = secrets.token_hex(16)
                    req_bytes = json.dumps(
                        {
                            "model": "Qwen/Qwen4-35B-A3B-FP8",
                            "messages": [{"role": "user", "content": "hi"}],
                            "stream": stream,
                        }
                    ).encode()
                    req = urllib.request.Request(
                        f"https://127.0.0.1:{https_port}/v1/chat/completions",
                        data=req_bytes,
                        headers={"Content-Type": "application/json", "X-Atakit-Nonce": nonce},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, context=client_ssl, timeout=10) as r:
                        resp_bytes = r.read()
                        req_id = r.headers["X-Atakit-Request-Id"]
                    receipt = json.loads(
                        urllib.request.urlopen(
                            f"https://127.0.0.1:{https_port}/v1/attestation/receipt/{req_id}",
                            context=client_ssl,
                            timeout=5,
                        ).read().decode()
                    )
                    return nonce, req_bytes, resp_bytes, receipt

                for stream_mode in (False, True):
                    nonce, req_b, resp_b, receipt = await asyncio.to_thread(call_chat, stream_mode)
                    verify_endpoint.verify_inference_receipt(
                        attested=attested,
                        receipt=receipt,
                        request_bytes=req_b,
                        response_bytes=resp_b,
                        expected_nonce=nonce,
                        expected_weights_sha256=verify_endpoint.DEFAULT_PINNED_WEIGHTS_SHA256,
                    )
                    # Tampered response must fail receipt verification.
                    with self.assertRaises(ValueError):
                        verify_endpoint.verify_inference_receipt(
                            attested=attested,
                            receipt=receipt,
                            request_bytes=req_b,
                            response_bytes=resp_b + b"!",
                            expected_nonce=nonce,
                            expected_weights_sha256=verify_endpoint.DEFAULT_PINNED_WEIGHTS_SHA256,
                        )

                # 4. Evidence endpoint proxies Format-3 GPU bundle with caller challenge.
                chal = secrets.token_hex(32)
                ev = json.loads(
                    (await asyncio.to_thread(http_get, f"/v1/attestation/evidence?challenge={chal}")).decode()
                )
                self.assertEqual(ev["challenge"], chal)
                self.assertEqual(ev["summary"]["gpu_attestation"]["kind"], "nvidia-spdm-1.1")

                # 5. Session rotation causes gateway to re-sign TLS binding under new session_id.
                current_sess = make_session()
                binding2 = json.loads((await asyncio.to_thread(http_get, "/v1/attestation/tls-binding.json")).decode())
                self.assertEqual(binding2["portal_signature"]["session_id"], current_sess["sid"])
                self.assertEqual(binding2["portal_signature"]["session_pubkey"]["key"], current_sess["pub_hex"])
            finally:
                await https_runner.cleanup()
                await http_runner.cleanup()
                await gw_state.close()
                await sglang_runner.cleanup()
                await portal_runner.cleanup()


if __name__ == "__main__":
    unittest.main()
