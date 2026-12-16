#!/usr/bin/env python3
"""Attested HTTPS OpenAI-compatible gateway + dashboard for SGLang Qwen4-35B-A3B-FP8.

- Serves the attested self-signed HTTPS endpoint on :8443 (OpenAI API + Dashboard + Attestation).
- Serves a read-only HTTP bootstrap/dashboard listener on :8000 so users can inspect
  attestation and download server.crt before trusting it; plaintext inference requests
  on :8000 are rejected with HTTP 426 Upgrade Required.
- Uses Portal's /run/atakit-portal.sock exclusively (gpu = false, atakit-portal = true).
"""

from __future__ import annotations

import asyncio
import base64
from collections import OrderedDict
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import signal
import ssl
import time
import uuid

import aiohttp
from aiohttp import web

from tls_attest import (
    RECEIPT_DOMAIN,
    SelfSignedTlsMaterial,
    build_tls_binding_payload,
    canonical_json_bytes,
    canonical_manifest_sha256,
    generate_self_signed_tls,
    verify_portal_secp256k1_signature,
)


CHALLENGE_RE = re.compile(r"^(?:0x)?[0-9a-fA-F]{64}$")
MAX_RECEIPTS = 1000
RECEIPT_TTL_SECS = 600


class ReceiptStore:
    """In-memory bounded LRU store for Portal-signed inference receipts (never persisted to disk)."""

    def __init__(self, max_items: int = MAX_RECEIPTS, ttl_secs: int = RECEIPT_TTL_SECS) -> None:
        self._max_items = max_items
        self._ttl_secs = ttl_secs
        self._items: OrderedDict[str, tuple[float, dict]] = OrderedDict()

    def put(self, request_id: str, receipt: dict) -> None:
        now = time.time()
        self._prune(now)
        self._items[request_id] = (now, receipt)
        self._items.move_to_end(request_id)
        while len(self._items) > self._max_items:
            self._items.popitem(last=False)

    def get(self, request_id: str) -> dict | None:
        now = time.time()
        self._prune(now)
        entry = self._items.get(request_id)
        if not entry:
            return None
        self._items.move_to_end(request_id)
        return entry[1]

    def _prune(self, now: float) -> None:
        cutoff = now - self._ttl_secs
        while self._items:
            oldest_key, (ts, _) = next(iter(self._items.items()))
            if ts < cutoff:
                self._items.pop(oldest_key, None)
            else:
                break


class PortalSocketClient:
    """Async HTTP client over Portal's workload Unix domain socket (/run/atakit-portal.sock)."""

    def __init__(self, socket_path: str) -> None:
        self.socket_path = socket_path
        self._session: aiohttp.ClientSession | None = None

    def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            connector = aiohttp.UnixConnector(path=self.socket_path)
            timeout = aiohttp.ClientTimeout(total=45)
            self._session = aiohttp.ClientSession(connector=connector, timeout=timeout)
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    async def get_status(self) -> dict:
        sess = self._ensure_session()
        async with sess.get("http://portal/portal-external-api/status") as resp:
            body = await resp.text()
            if resp.status != 200:
                raise RuntimeError(f"portal status HTTP {resp.status}: {body[:300]}")
            return json.loads(body)

    async def get_evidence_bundle(self, challenge_hex: str) -> dict:
        sess = self._ensure_session()
        clean = challenge_hex.removeprefix("0x").lower()
        # Portal /session/evidence-bundle expects unpadded base64url of the 32-byte challenge.
        b64url_challenge = base64.urlsafe_b64encode(bytes.fromhex(clean)).rstrip(b"=").decode("ascii")
        async with sess.get(
            "http://portal/portal-external-api/session/evidence-bundle",
            params={"challenge": b64url_challenge},
        ) as resp:
            body = await resp.text()
            if resp.status != 200:
                raise RuntimeError(f"portal evidence-bundle HTTP {resp.status}: {body[:300]}")
            return json.loads(body)

    async def sign_message(self, payload: dict, expected_session_id: str | None = None) -> dict:
        sess = self._ensure_session()
        msg_bytes = canonical_json_bytes(payload)
        req_body: dict = {
            "message": "0x" + msg_bytes.hex(),
            "hash_fn": "sha256",
        }
        if expected_session_id:
            req_body["expected_session_id"] = expected_session_id
        async with sess.post("http://portal/sign-message", json=req_body) as resp:
            body = await resp.text()
            if resp.status != 200:
                raise RuntimeError(f"portal sign-message HTTP {resp.status}: {body[:300]}")
            return json.loads(body)


class GatewayState:
    def __init__(
        self,
        *,
        manifest: dict,
        tls: SelfSignedTlsMaterial,
        portal: PortalSocketClient,
        sglang_url: str,
        sglang_status_url: str,
        https_port: int,
        http_port: int,
        portal_port: int,
        workload_name: str,
        public_ip: str | None,
        internal_ip: str | None,
        verifierd_url: str | None,
    ) -> None:
        self.manifest = manifest
        self.manifest_sha256 = canonical_manifest_sha256(manifest)
        self.tls = tls
        self.portal = portal
        self.sglang_url = sglang_url.rstrip("/")
        self.sglang_status_url = sglang_status_url
        self.https_port = https_port
        self.http_port = http_port
        self.portal_port = portal_port
        self.workload_name = workload_name
        self.public_ip = public_ip
        self.internal_ip = internal_ip
        self.verifierd_url = verifierd_url.rstrip("/") if verifierd_url else None
        self.receipts = ReceiptStore()
        self._binding_lock = asyncio.Lock()
        self._cached_tls_binding: dict | None = None
        self._http_client: aiohttp.ClientSession | None = None

    def http(self) -> aiohttp.ClientSession:
        if self._http_client is None or self._http_client.closed:
            timeout = aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=300)
            self._http_client = aiohttp.ClientSession(timeout=timeout)
        return self._http_client

    async def close(self) -> None:
        await self.portal.close()
        if self._http_client and not self._http_client.closed:
            await self._http_client.close()

    async def get_sglang_status(self) -> dict:
        try:
            async with self.http().get(self.sglang_status_url, timeout=aiohttp.ClientTimeout(total=5)) as resp:
                if resp.status == 200:
                    return await resp.json()
                return {"phase": "unreachable", "sglang_ready": False, "error": f"HTTP {resp.status}"}
        except Exception as exc:
            return {"phase": "starting", "sglang_ready": False, "error": str(exc)}

    async def get_portal_status_safe(self) -> tuple[dict | None, str | None]:
        try:
            return await self.portal.get_status(), None
        except Exception as exc:
            return None, str(exc)

    async def get_tls_binding(self) -> dict:
        """Sign (or return cached) TLS certificate binding under the current Portal session key."""
        async with self._binding_lock:
            portal_status, status_err = await self.get_portal_status_safe()
            current_sid = None
            if portal_status:
                current_sid = (
                    (portal_status.get("session") or {}).get("session_id")
                    or portal_status.get("session_id")
                )

            if self._cached_tls_binding is not None:
                cached_sid = self._cached_tls_binding["portal_signature"]["session_id"]
                if not current_sid or cached_sid == current_sid:
                    return self._cached_tls_binding

            payload = build_tls_binding_payload(
                tls=self.tls,
                workload_name=self.workload_name,
                model_id=self.manifest["model_id"],
                hf_revision=self.manifest["hf_revision"],
                weights_manifest_sha256=self.manifest_sha256,
                https_port=self.https_port,
            )
            sig_resp = await self.portal.sign_message(payload, expected_session_id=current_sid)
            # Self-check our own signature so we never emit a broken binding.
            verify_portal_secp256k1_signature(
                message_bytes=canonical_json_bytes(payload),
                signature_hex=sig_resp["signature"],
                session_pubkey_hex=sig_resp["session_pubkey"]["key"],
                expected_message_hash_hex=sig_resp["message_hash"],
            )
            binding = {
                "payload": payload,
                "canonical_payload_json": canonical_json_bytes(payload).decode("utf-8"),
                "portal_signature": sig_resp,
                "tls_cert_pem": self.tls.cert_pem.decode("utf-8"),
                "portal_status_error": status_err,
            }
            self._cached_tls_binding = binding
            return binding

    async def sign_inference_receipt(
        self,
        *,
        request_id: str,
        client_nonce: str | None,
        request_bytes: bytes,
        response_bytes: bytes,
        streamed: bool,
    ) -> dict | None:
        try:
            payload = {
                "domain": RECEIPT_DOMAIN,
                "format": 1,
                "request_id": request_id,
                "client_nonce": client_nonce or "",
                "model_id": self.manifest["model_id"],
                "hf_revision": self.manifest["hf_revision"],
                "weights_manifest_sha256": self.manifest_sha256,
                "streamed": streamed,
                "request_sha256": "0x" + hashlib.sha256(request_bytes).hexdigest(),
                "response_sha256": "0x" + hashlib.sha256(response_bytes).hexdigest(),
                "timestamp_unix": int(time.time()),
            }
            sig_resp = await self.portal.sign_message(payload)
            receipt = {
                "payload": payload,
                "canonical_payload_json": canonical_json_bytes(payload).decode("utf-8"),
                "portal_signature": sig_resp,
            }
            self.receipts.put(request_id, receipt)
            return receipt
        except Exception as exc:
            print(f"[gateway] receipt signing skipped for {request_id}: {exc}", flush=True)
            return None


def summarize_evidence_bundle(bundle: dict) -> dict:
    """Extract human-friendly attestation highlights from a Format-3 Portal evidence bundle."""
    inner = bundle.get("evidence_bundle") if isinstance(bundle.get("evidence_bundle"), dict) else bundle
    req_bind = bundle.get("request_binding") if isinstance(bundle.get("request_binding"), dict) else {}
    gpu = inner.get("gpu_attestation") if isinstance(inner, dict) else None
    policy = inner.get("policy") if isinstance(inner, dict) and isinstance(inner.get("policy"), dict) else {}
    binding = inner.get("binding") if isinstance(inner, dict) and isinstance(inner.get("binding"), dict) else {}
    tee = inner.get("tee_evidence") if isinstance(inner, dict) and isinstance(inner.get("tee_evidence"), dict) else {}
    summary: dict = {
        "bundle_format": inner.get("format") if isinstance(inner, dict) else None,
        "platform": inner.get("platform") if isinstance(inner, dict) else None,
        "attestation_mode": inner.get("attestation_mode") or ("hardware" if tee else None),
        "session_id": inner.get("session_id") if isinstance(inner, dict) else None,
        "workload_id": inner.get("workload_id") or policy.get("workload_id"),
        "base_image_id": inner.get("base_image_id") or policy.get("base_image_id"),
        "binding_mode": inner.get("binding_mode") or binding.get("mode"),
        "has_request_signature": bool(
            req_bind.get("signature") or bundle.get("signature") or inner.get("request_signature")
        ),
        "gpu_attestation": None,
    }
    if isinstance(gpu, dict):
        summary["gpu_attestation"] = {
            "kind": gpu.get("kind"),
            "report_b64_len": len(gpu.get("report") or ""),
            "certificate_chain_b64_len": len(gpu.get("certificate_chain") or ""),
            "auxiliary": gpu.get("auxiliary"),
        }
    return summary


def build_app(state: GatewayState, *, allow_inference: bool) -> web.Application:
    app = web.Application(client_max_size=32 * 1024 * 1024)
    static_dir = Path(__file__).parent / "static"

    async def handle_index(_req: web.Request) -> web.StreamResponse:
        return web.FileResponse(static_dir / "index.html")

    async def handle_health(_req: web.Request) -> web.Response:
        sglang = await state.get_sglang_status()
        return web.json_response(
            {
                "gateway": "ok",
                "tls_mode": "https" if allow_inference else "http-bootstrap-only",
                "sglang_ready": bool(sglang.get("sglang_ready")),
                "phase": sglang.get("phase"),
            }
        )

    async def handle_attestation_info(req: web.Request) -> web.Response:
        sglang = await state.get_sglang_status()
        portal_status, portal_err = await state.get_portal_status_safe()

        tls_binding = None
        binding_err = None
        try:
            tls_binding = await state.get_tls_binding()
        except Exception as exc:
            binding_err = str(exc)

        host_hint = state.public_ip or req.host.split(":")[0] or "127.0.0.1"
        https_base = f"https://{host_hint}:{state.https_port}"

        return web.json_response(
            {
                "workload": state.workload_name,
                "endpoint": {
                    "public_ip": state.public_ip,
                    "internal_ip": state.internal_ip,
                    "https_base_url": https_base,
                    "openai_base_url": f"{https_base}/v1",
                    "portal_url": f"https://{host_hint}:{state.portal_port}",
                    "https_port": state.https_port,
                    "http_bootstrap_port": state.http_port,
                    "portal_port": state.portal_port,
                },
                "model": {
                    "id": state.manifest["model_id"],
                    "served_model_name": state.manifest["served_model_name"],
                    "precision": state.manifest["precision"],
                    "hf_revision": state.manifest["hf_revision"],
                    "file_count": state.manifest["file_count"],
                    "total_bytes": state.manifest["total_bytes"],
                    "weights_manifest_sha256": state.manifest_sha256,
                    "runtime": sglang,
                },
                "tls": {
                    "common_name": state.tls.common_name,
                    "cert_sha256": state.tls.cert_sha256,
                    "spki_sha256": state.tls.spki_sha256,
                    "san_ips": list(state.tls.san_ips),
                    "san_dns": list(state.tls.san_dns),
                    "not_before": state.tls.not_before_iso,
                    "not_after": state.tls.not_after_iso,
                    "serial_hex": state.tls.serial_hex,
                    "cert_download_path": "/v1/attestation/tls-cert.pem",
                    "binding_path": "/v1/attestation/tls-binding.json",
                    "bound_to_session": tls_binding is not None,
                    "binding_signature": tls_binding["portal_signature"] if tls_binding else None,
                    "binding_error": binding_err,
                },
                "portal": {
                    "reachable": portal_status is not None,
                    "error": portal_err,
                    "status": portal_status,
                },
                "verifierd_preview_configured": state.verifierd_url is not None,
            }
        )

    async def handle_tls_cert(_req: web.Request) -> web.Response:
        return web.Response(
            body=state.tls.cert_pem,
            content_type="application/x-pem-file",
            headers={
                "Content-Disposition": 'attachment; filename="sglang-qwen4-35b-a3b-cvm.crt"',
                "X-Atakit-Tls-Cert-Sha256": state.tls.cert_sha256,
                "X-Atakit-Tls-Spki-Sha256": state.tls.spki_sha256,
            },
        )

    async def handle_tls_binding(_req: web.Request) -> web.Response:
        try:
            binding = await state.get_tls_binding()
        except Exception as exc:
            return web.json_response({"error": f"portal TLS binding unavailable: {exc}"}, status=503)
        return web.json_response(binding)

    async def handle_evidence(req: web.Request) -> web.Response:
        challenge = req.query.get("challenge") or secrets.token_hex(32)
        if not CHALLENGE_RE.match(challenge):
            return web.json_response(
                {"error": "challenge must be 32 bytes (64 hex characters)"}, status=400
            )
        clean_challenge = challenge.removeprefix("0x").lower()
        try:
            bundle = await state.portal.get_evidence_bundle(clean_challenge)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=503)

        verifierd_preview = None
        if state.verifierd_url and req.query.get("preview", "1") != "0":
            try:
                host_target = state.public_ip or state.internal_ip or "host.containers.internal"
                vbody = {
                    "target_portal": {"host": host_target, "port": state.portal_port},
                    "base_image": os.environ["EXPECTED_BASE_IMAGE_REF"],
                    "workload": os.environ["EXPECTED_WORKLOAD_REF"],
                    "chain": {
                        "rpc_url": os.environ["CHAIN_AUTHORITY_RPC_URL"],
                        "chain_id": int(os.environ["CHAIN_AUTHORITY_CHAIN_ID"]),
                        "session_registry": os.environ["CHAIN_AUTHORITY_SESSION_REGISTRY"].lower(),
                    },
                    "require_gpu": True,
                }
                async with state.http().post(
                    f"{state.verifierd_url}/v1/verify/portal/chain",
                    json=vbody,
                    timeout=aiohttp.ClientTimeout(total=60),
                ) as vresp:
                    verifierd_preview = {
                        "http_status": vresp.status,
                        "note": "In-CVM preview only; always run client-side verification outside the CVM.",
                        "result": await vresp.json(content_type=None),
                    }
            except Exception as exc:
                verifierd_preview = {"error": str(exc)}

        return web.json_response(
            {
                "challenge": clean_challenge,
                "collected_at_unix": int(time.time()),
                "summary": summarize_evidence_bundle(bundle),
                "evidence_bundle": bundle,
                "verifierd_preview": verifierd_preview,
            }
        )

    async def handle_receipt(req: web.Request) -> web.Response:
        request_id = req.match_info["request_id"]
        receipt = state.receipts.get(request_id)
        if not receipt:
            return web.json_response({"error": "receipt not found or expired"}, status=404)
        return web.json_response(receipt)

    async def handle_models(_req: web.Request) -> web.Response:
        try:
            async with state.http().get(
                f"{state.sglang_url}/v1/models", timeout=aiohttp.ClientTimeout(total=10)
            ) as upstream:
                body = await upstream.read()
                return web.Response(
                    body=body,
                    status=upstream.status,
                    content_type=upstream.content_type or "application/json",
                )
        except Exception:
            # Expose pinned model metadata with ready=false status while SGLang is loading.
            return web.json_response(
                {
                    "object": "list",
                    "data": [
                        {
                            "id": state.manifest["served_model_name"],
                            "object": "model",
                            "owned_by": "atakit-cvm",
                            "ready": False,
                        }
                    ],
                }
            )

    async def handle_openai_proxy(req: web.Request) -> web.StreamResponse:
        if not allow_inference:
            host_hint = state.public_ip or req.host.split(":")[0] or "127.0.0.1"
            return web.json_response(
                {
                    "error": "Plaintext HTTP inference is disabled. Use the attested HTTPS endpoint.",
                    "https_endpoint": f"https://{host_hint}:{state.https_port}{req.path}",
                    "tls_cert_url": f"http://{host_hint}:{state.http_port}/v1/attestation/tls-cert.pem",
                },
                status=426,
            )

        req_bytes = await req.read()
        request_id = str(uuid.uuid4())
        client_nonce = req.headers.get("X-Atakit-Nonce")
        is_stream = False
        try:
            parsed = json.loads(req_bytes) if req_bytes else {}
            is_stream = bool(parsed.get("stream", False))
        except Exception:
            pass

        upstream_headers = {}
        for k in ("Content-Type", "Authorization", "Accept"):
            if k in req.headers:
                upstream_headers[k] = req.headers[k]

        upstream_url = f"{state.sglang_url}{req.path_qs}"
        try:
            upstream_cm = state.http().post(upstream_url, data=req_bytes, headers=upstream_headers)
            upstream = await upstream_cm.__aenter__()
        except Exception as exc:
            return web.json_response(
                {"error": f"SGLang backend unavailable (still loading weights or starting): {exc}"},
                status=503,
            )

        try:
            session_id = ""
            if state._cached_tls_binding:
                session_id = state._cached_tls_binding["portal_signature"].get("session_id", "")

            if is_stream and upstream.status == 200:
                resp = web.StreamResponse(
                    status=upstream.status,
                    headers={
                        "Content-Type": upstream.headers.get("Content-Type", "text/event-stream"),
                        "Cache-Control": "no-cache",
                        "X-Atakit-Request-Id": request_id,
                        "X-Atakit-Session-Id": session_id,
                        "X-Atakit-Receipt-Path": f"/v1/attestation/receipt/{request_id}",
                        "X-Atakit-Weights-Manifest-Sha256": state.manifest_sha256,
                    },
                )
                await resp.prepare(req)
                collected = bytearray()
                async for chunk in upstream.content.iter_any():
                    if chunk:
                        collected.extend(chunk)
                        await resp.write(chunk)
                await state.sign_inference_receipt(
                    request_id=request_id,
                    client_nonce=client_nonce,
                    request_bytes=req_bytes,
                    response_bytes=bytes(collected),
                    streamed=True,
                )
                await resp.write_eof()
                return resp

            resp_bytes = await upstream.read()
            receipt = None
            if upstream.status == 200:
                receipt = await state.sign_inference_receipt(
                    request_id=request_id,
                    client_nonce=client_nonce,
                    request_bytes=req_bytes,
                    response_bytes=resp_bytes,
                    streamed=False,
                )
            headers = {
                "X-Atakit-Request-Id": request_id,
                "X-Atakit-Session-Id": (
                    receipt["portal_signature"]["session_id"] if receipt else session_id
                ),
                "X-Atakit-Receipt-Path": f"/v1/attestation/receipt/{request_id}",
                "X-Atakit-Weights-Manifest-Sha256": state.manifest_sha256,
            }
            if receipt:
                headers["X-Atakit-Receipt-Signature"] = receipt["portal_signature"]["signature"]
            return web.Response(
                body=resp_bytes,
                status=upstream.status,
                content_type=upstream.content_type or "application/json",
                headers=headers,
            )
        finally:
            await upstream_cm.__aexit__(None, None, None)

    app.router.add_get("/", handle_index)
    app.router.add_get("/health", handle_health)
    app.router.add_get("/v1/models", handle_models)
    app.router.add_post("/v1/chat/completions", handle_openai_proxy)
    app.router.add_post("/v1/completions", handle_openai_proxy)
    app.router.add_get("/v1/attestation/info", handle_attestation_info)
    app.router.add_get("/v1/attestation/tls-cert.pem", handle_tls_cert)
    app.router.add_get("/v1/attestation/tls-binding.json", handle_tls_binding)
    app.router.add_get("/v1/attestation/evidence", handle_evidence)
    app.router.add_get("/v1/attestation/receipt/{request_id}", handle_receipt)
    return app


async def serve_forever() -> None:
    manifest_path = Path(os.environ.get("MODEL_MANIFEST_PATH", "/opt/gateway/model-manifest.json"))
    manifest = json.loads(manifest_path.read_text("utf-8"))

    public_ip = os.environ.get("ATAKIT_PUBLIC_IP") or None
    internal_ip = os.environ.get("ATAKIT_INTERNAL_IP") or None
    extra_ips = [s.strip() for s in os.environ.get("TLS_EXTRA_IPS", "").split(",") if s.strip()]
    extra_dns = [s.strip() for s in os.environ.get("TLS_EXTRA_DNS", "").split(",") if s.strip()]
    https_port = int(os.environ.get("GATEWAY_HTTPS_PORT", "8443"))
    http_port = int(os.environ.get("GATEWAY_HTTP_PORT", "8000"))
    portal_port = int(os.environ.get("PORTAL_HTTPS_PORT", "2024"))

    tls = generate_self_signed_tls(
        ips=[ip for ip in (public_ip, internal_ip, *extra_ips) if ip],
        dns_names=extra_dns,
    )
    cert_path, key_path = tls.write_ephemeral(Path("/tmp/atakit-gateway-tls"))
    print(
        f"[gateway] generated ephemeral self-signed TLS cert: "
        f"cert_sha256={tls.cert_sha256} spki_sha256={tls.spki_sha256} "
        f"SAN_IPs={tls.san_ips} SAN_DNS={tls.san_dns}",
        flush=True,
    )

    ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ssl_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ssl_ctx.load_cert_chain(str(cert_path), str(key_path))

    portal = PortalSocketClient(os.environ.get("PORTAL_SOCKET", "/run/atakit-portal.sock"))
    state = GatewayState(
        manifest=manifest,
        tls=tls,
        portal=portal,
        sglang_url=os.environ.get("SGLANG_URL", "http://sglang:30000"),
        sglang_status_url=os.environ.get("SGLANG_STATUS_URL", "http://sglang:30001/status"),
        https_port=https_port,
        http_port=http_port,
        portal_port=portal_port,
        workload_name=os.environ.get("WORKLOAD_NAME", "sglang-qwen4-35b-a3b"),
        public_ip=public_ip,
        internal_ip=internal_ip,
        verifierd_url=os.environ.get("VERIFIERD_URL") or None,
    )

    # Attempt initial TLS binding eagerly (retries lazily on request if Portal session is still initializing).
    try:
        binding = await state.get_tls_binding()
        print(
            f"[gateway] bound TLS cert to Portal session {binding['portal_signature']['session_id']}",
            flush=True,
        )
    except Exception as exc:
        print(f"[gateway] deferring initial TLS binding until Portal session commits: {exc}", flush=True)

    https_runner = web.AppRunner(build_app(state, allow_inference=True))
    await https_runner.setup()
    https_site = web.TCPSite(https_runner, "0.0.0.0", https_port, ssl_context=ssl_ctx)
    await https_site.start()
    print(f"[gateway] HTTPS inference + dashboard listening on 0.0.0.0:{https_port}", flush=True)

    http_runner = None
    if http_port > 0:
        http_runner = web.AppRunner(build_app(state, allow_inference=False))
        await http_runner.setup()
        http_site = web.TCPSite(http_runner, "0.0.0.0", http_port)
        await http_site.start()
        print(f"[gateway] HTTP read-only dashboard + cert bootstrap listening on 0.0.0.0:{http_port}", flush=True)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop_event.set)

    await stop_event.wait()
    await https_runner.cleanup()
    if http_runner:
        await http_runner.cleanup()
    await state.close()


if __name__ == "__main__":
    asyncio.run(serve_forever())
