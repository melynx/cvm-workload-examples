"""Local TLS integration. The Portal and worker here are test doubles."""
import asyncio
import hashlib
import json
from pathlib import Path
import ssl
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer
from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils

from gateway import server
from client import prove


class Trust(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.key = ec.generate_private_key(ec.SECP256K1())
        self.report = dict(session_id=[42]*32, session_public_key=list(self.key.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)),
            checks=[{"valid": True}], gpu={"status": "verified"}, attestation_mode="hardware")
        self.identity = prove.session(self.report)
        self.calls = 0
        self.expected = 10
        self.bad = None

    async def test_untrusted_reports(self):
        for changes in [dict(gpu={"status": "not_checked"}), dict(gpu={"status": "failed"}),
                        dict(checks=[{"valid": False}]), dict(checks=[]), dict(attestation_mode="mock")]:
            with self.assertRaises(ValueError):
                prove.session(self.report | changes)

    async def test_failed_cli_cannot_submit(self):
        with patch("sys.argv", ["prove.py","--instance","test/fib","--host","127.0.0.1","--publisher","x","--trust",".",
                                "--cert","a","--key","b","--verifier","c","--out","d"]), \
             patch("client.prove.subprocess.run", side_effect=subprocess.CalledProcessError(1, "atakit")), \
             patch("client.prove.request") as send:
            with self.assertRaises(subprocess.CalledProcessError):
                prove.main()
            send.assert_not_called()

    async def sign(self, portal, payload, sid):
        self.assertEqual(sid, self.identity[0])
        if self.bad == payload["domain"]:
            payload["invalid"] = True
        data = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        sig = self.key.sign(b"ATAKIT_SESSION_SIGN_V1" + data, ec.ECDSA(hashes.SHA256()))
        return "0x" + "".join(f"{v:064x}" for v in utils.decode_dss_signature(sig))

    async def worker(self, req):
        self.calls += 1
        self.assertEqual(await req.read(), self.expected if isinstance(self.expected, bytes) else self.expected.to_bytes(4, "big"))
        return web.Response(body=b"fixture")

    async def local(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        for name in ["caller", "other"]:
            subprocess.run(["openssl","req","-x509","-newkey","ec","-pkeyopt","ec_paramgen_curve:P-256",
                            "-nodes","-keyout",name+".key","-out",name+".pub","-days","1","-subj","/CN="+name,
                            "-addext","extendedKeyUsage=clientAuth","-addext","basicConstraints=critical,CA:FALSE"],
                           cwd=root, check=True, stderr=subprocess.DEVNULL)
        ctx, cert = server.tls("127.0.0.1", root/"caller.pub")
        client_cert = x509.load_pem_x509_certificate((root/"caller.pub").read_bytes())
        work = web.Application()
        work.router.add_post("/prove", self.worker)
        work.router.add_post("/prove/ethereum", self.worker)
        backend = TestServer(work)
        await backend.start_server()
        self.addAsyncCleanup(backend.close)
        client = ClientSession()
        self.addAsyncCleanup(client.close)
        apps = server.applications(cert, client_cert.public_bytes(serialization.Encoding.DER), None,
                                   client, str(backend.make_url("")).rstrip("/"))
        ports = []
        for app, context in zip(apps, [None, ctx]):
            srv = TestServer(app)
            await srv.start_server(ssl=context)
            self.addAsyncCleanup(srv.close)
            ports.append(srv.port)

        async def submit(name="caller", n=10, **kwargs):
            with patch("gateway.server.sign", self.sign):
                return await asyncio.to_thread(prove.request, "127.0.0.1", self.identity,
                                               root/(name+".pub"), root/(name+".key"), n, *ports, **kwargs)
        return submit

    async def test_signed_reply(self):
        submit = await self.local()
        proof, receipt = await submit()
        self.assertEqual(receipt["payload"]["proof"], hashlib.sha256(proof).hexdigest())
        self.assertEqual(self.calls, 1)

    async def test_wrong_caller_certificate(self):
        submit = await self.local()
        with self.assertRaises(OSError):
            await submit("other")
        self.assertEqual(self.calls, 0)

    async def test_wrong_binding(self):
        submit = await self.local()
        self.bad = "sp1-tls-v1"
        with self.assertRaises(InvalidSignature):
            await submit()
        self.assertEqual(self.calls, 0)

    async def test_changed_receipt(self):
        submit = await self.local()
        self.bad = "sp1-fib-core-v1"
        with self.assertRaises(InvalidSignature):
            await submit()
        self.assertEqual(self.calls, 1)

    async def test_input_bounds(self):
        submit = await self.local()
        with self.assertRaisesRegex(ValueError, "400"):
            await submit(n=1001)
        self.assertEqual(self.calls, 0)

    async def test_block_receipt(self):
        submit = await self.local()
        self.expected = 21740136
        _, receipt = await submit(n=self.expected)
        self.assertEqual(receipt["payload"]["domain"], "sp1-rsp-compressed-v1")
        self.assertEqual(receipt["payload"]["n"], self.expected)
        self.bad = "sp1-rsp-compressed-v1"
        with self.assertRaises(InvalidSignature):
            await submit(n=self.expected)

    async def test_live_receipt(self):
        submit = await self.local()
        self.expected = b"public-witness"
        args = dict(n=26000000, block_hash="0x" + "fa" * 32, witness=self.expected)
        _, receipt = await submit(**args)
        expected = {"domain": "sp1-rsp-mainnet-v1", "n": args["n"], "blockHash": args["block_hash"],
                    "witness": hashlib.sha256(self.expected).hexdigest()}
        for name, value in expected.items():
            self.assertEqual(receipt["payload"][name], value)
        self.bad = expected["domain"]
        with self.assertRaises(InvalidSignature):
            await submit(**args)
        with self.assertRaisesRegex(ValueError, "400"):
            await submit(**(args | dict(witness=b"")))
        self.assertEqual(self.calls, 2)
