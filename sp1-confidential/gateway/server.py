"""Authenticated SP1 example. The signing socket stays in this container."""
import asyncio
import base64
import datetime as dt
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import ssl
import tempfile

from aiohttp import ClientSession, ClientTimeout, UnixConnector, web
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization as ser
from cryptography.hazmat.primitives.asymmetric import ec


def tls(host, caller):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "SP1 gateway")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=5)).not_valid_after(now + dt.timedelta(days=7))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(host))]), False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), True)
            .sign(key, hashes.SHA256()))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.load_verify_locations(cafile=str(caller))
    ctx.verify_mode = ssl.CERT_REQUIRED
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "endpoint.pem"
        path.write_bytes(key.private_bytes(ser.Encoding.PEM, ser.PrivateFormat.PKCS8, ser.NoEncryption())
                         + cert.public_bytes(ser.Encoding.PEM))
        ctx.load_cert_chain(path)
    return ctx, cert.public_bytes(ser.Encoding.DER)


async def sign(portal, payload, sid):
    message = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    body = {"message": "0x" + message.hex(), "hash_fn": "sha256", "expected_session_id": sid}
    async with portal.post("http://portal/sign-message", json=body) as r:
        if r.status != 200:
            raise web.HTTPServiceUnavailable()
        result = await r.json(content_type=None)
        if result["session_id"].lower() != sid:
            raise web.HTTPServiceUnavailable()
        return result["signature"]


def applications(cert, caller_der, portal, worker, worker_url):
    bootstrap = web.Application()
    service = web.Application(client_max_size=(64 << 20) + 41)
    lock = asyncio.Lock()

    async def binding(request):
        sid = request.query.get("session", "")
        if not re.fullmatch(r"0x[0-9a-f]{64}", sid):
            raise web.HTTPBadRequest()
        payload = {"domain": "sp1-tls-v1", "session": sid, "cert": hashlib.sha256(cert).hexdigest()}
        return web.json_response({"der": base64.b64encode(cert).decode(),
                                  "signature": await sign(portal, payload, sid)})

    async def prove(request):
        if request.transport.get_extra_info("ssl_object").getpeercert(True) != caller_der:
            raise web.HTTPForbidden()
        sid = request.headers.get("X-Session", "")
        nonce = request.headers.get("X-Nonce", "")
        if not re.fullmatch(r"0x[0-9a-f]{64}", sid) or not re.fullmatch(r"[a-f0-9]{64}", nonce):
            raise web.HTTPBadRequest()
        live = request.path == "/prove/ethereum"
        length = request.content_length or 0
        if (not live and length != 4) or (live and not 40 < length <= (64 << 20) + 40):
            raise web.HTTPBadRequest()
        if request.headers.get("Content-Encoding") or request.headers.get("Transfer-Encoding"):
            raise web.HTTPBadRequest()
        if lock.locked():
            raise web.HTTPServiceUnavailable()
        async with lock:
            data = await asyncio.wait_for(request.read(), timeout=120)
            if len(data) != length:
                raise web.HTTPBadRequest()
            n = int.from_bytes(data[:8], "big")
            if not live and n > 1000 and n not in (21740136, 21000000):
                raise web.HTTPBadRequest()
            async with worker.post(worker_url + request.path, data=data[40:] if live else data, allow_redirects=False) as r:
                if r.status == 502:
                    return web.Response(status=502, body=await r.content.read(4096), content_type="text/plain")
                if r.status != 200 or not r.content_length or r.content_length > 64 << 20:
                    raise web.HTTPBadGateway()
                proof = await r.read()
            receipt = {"domain": "sp1-rsp-compressed-v1" if n > 1000 else "sp1-fib-core-v1", "session": sid, "nonce": nonce, "n": n,
                       "proof": hashlib.sha256(proof).hexdigest()}
            if live:
                receipt.update(domain="sp1-rsp-mainnet-v1", blockHash="0x" + data[8:40].hex(),
                               witness=hashlib.sha256(data[40:]).hexdigest())
            signature = await sign(portal, receipt, sid)
            return web.Response(body=proof, headers={"X-Receipt": signature})

    bootstrap.router.add_get("/binding", binding)
    service.router.add_post("/prove", prove)
    service.router.add_post("/prove/ethereum", prove)
    return bootstrap, service


async def main():
    caller = Path("caller.pub")
    ctx, cert = tls(os.environ["ATAKIT_PUBLIC_IP"], caller)
    caller_der = x509.load_pem_x509_certificate(caller.read_bytes()).public_bytes(ser.Encoding.DER)
    async with ClientSession(connector=UnixConnector(path="/run/atakit-portal.sock"),
                             timeout=ClientTimeout(total=20)) as portal, ClientSession(
                             timeout=ClientTimeout(total=1230), auto_decompress=False) as worker:
        apps = applications(cert, caller_der, portal, worker, "http://worker:8080")
        for app, port, context in zip(apps, [8000, 8443], [None, ctx]):
            runner = web.AppRunner(app, access_log=None, auto_decompress=False)
            await runner.setup()
            await web.TCPSite(runner, "0.0.0.0", port, ssl_context=context).start()
        print("SP1 gateway ready")
        await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main())
