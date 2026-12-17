"""Loopback UI with optional trusted private network access. Only the local Python process can access TLS keys or start Atakit."""
import asyncio
import ipaddress
import json
import socket
from pathlib import Path
import secrets
import subprocess
import time

from aiohttp import web
from cryptography.exceptions import InvalidSignature

if __package__:
    from . import blocks, prove
else:
    import blocks, prove

STATIC = Path(__file__).with_name("static")
PORT = 8741
ORIGIN = f"127.0.0.1:{PORT}"
PRIVATE = tuple(map(ipaddress.IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))
HOSTS = web.AppKey("hosts", set)


def lan_ip(value):
    address = ipaddress.IPv4Address(value)
    if not any(address in network for network in PRIVATE):
        raise ValueError("Expected an RFC 1918 address")
    return str(address)
FILES = {"report.json", "binding.json", "receipt.json", "proof.bin", "header.json", "run.json"}


@web.middleware
async def local(request, handler):
    host = request.headers.get("Host", "").lower()
    peer = ipaddress.ip_address(request.remote)
    if host not in request.app[HOSTS] or not (peer.is_loopback or any(peer in net for net in PRIVATE)):
        raise web.HTTPForbidden()
    if not peer.is_loopback and host in {ORIGIN, f"localhost:{PORT}"}:
        raise web.HTTPForbidden()
    if request.method == "POST" and (request.headers.get("Origin") != "http://" + host
                                     or request.content_type != "application/json"):
        raise web.HTTPForbidden()
    response = await handler(request)
    response.headers.update({"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                             "Referrer-Policy": "no-referrer",
                             "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                             "frame-ancestors 'none'; base-uri 'none'; form-action 'none'"})
    return response


def application(args):
    app = web.Application(middlewares=[local], client_max_size=256)
    app[HOSTS] = {ORIGIN, f"localhost:{PORT}"}
    if getattr(args, "lan_ip", None):
        app[HOSTS].update({f"{lan_ip(args.lan_ip)}:{PORT}", f"{socket.gethostname().lower()}:{PORT}"})
    state = {"status": "idle", "events": [], "block": "latest"}
    catalog = [blocks.load(n) for n in blocks.BLOCKS]
    for block in catalog:
        blocks.header(block)
    args.out.mkdir(parents=True, exist_ok=True, mode=0o700)
    def records():
        for saved in sorted(args.out.glob("*/run.json"), key=lambda p: p.stat().st_mtime, reverse=True):
            record = json.loads(saved.read_text())
            if record["instance"] == args.instance and record["host"] == args.host:
                yield record

    async def history(request):
        return web.json_response([{k: item[k] for k in ("id", "block", "started", "elapsed")}
                                  for item in records()])

    state.update(next(records(), {}))
    task = None
    start = 0

    async def current(request):
        elapsed = time.monotonic() - start if state["status"] == "running" else state.get("elapsed", 0)
        return web.json_response(dict(state, blocks=catalog, elapsed=elapsed,
                                      instance=args.instance, host=args.host))

    async def execute(height, folder):
        loop = asyncio.get_running_loop()

        def emit(name, data):
            if name == "progress":
                loop.call_soon_threadsafe(state.update, {"progress": data})
                return
            if name == "pin":
                loop.call_soon_threadsafe(state.update, {"block": int(data["number"], 16)})
            if name == "fetch":
                loop.call_soon_threadsafe(state.pop, "progress", None)
            event = {"name": name, "at": time.monotonic() - start, "data": data}
            loop.call_soon_threadsafe(state["events"].append, event)
            print(name, round(event["at"], 3), flush=True)

        try:
            await asyncio.to_thread(prove.run, args, height, folder, emit)
            state.update(status="verified", elapsed=time.monotonic() - start)
            (folder / "run.json").write_text(json.dumps(state, indent=2))
        except Exception as exc:
            if isinstance(exc, subprocess.CalledProcessError):
                message = "Atakit rejected the session or could not connect." if exc.cmd[0] == "atakit" else "SP1 verification failed."
            elif isinstance(exc, InvalidSignature):
                message = "Signature verification failed."
            else:
                message = str(exc) or type(exc).__name__
            print("Request failed", message, flush=True)
            state.update(status="failed", elapsed=time.monotonic() - start, error=message[:400])

    async def submit(request):
        nonlocal start, task
        try:
            payload = await request.json()
        except (ValueError, UnicodeError):
            raise web.HTTPBadRequest()
        if not isinstance(payload, dict) or set(payload) != {"block"}:
            raise web.HTTPBadRequest()
        height = payload["block"]
        if height != 'latest' and (type(height) is not int or height not in blocks.BLOCKS):
            raise web.HTTPBadRequest()
        if task and not task.done():
            raise web.HTTPConflict()
        start = time.monotonic()
        state.clear()
        state.update(status="running", id=secrets.token_hex(12), started=time.time(),
                     block=height, latest=height == 'latest', events=[], instance=args.instance, host=args.host)
        task = asyncio.create_task(execute(height, args.out / state["id"]))
        return await current(request)

    async def download(request):
        name, job = request.match_info["name"], request.match_info["job"]
        folder = args.out / job
        if name not in FILES or not (folder / "run.json").is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(folder / name, headers={
            "Content-Disposition": f'attachment; filename="sp1-{job[:8]}-{name}"'})

    async def asset(request):
        return web.FileResponse(STATIC / (request.path[1:] or "index.html"))

    app.router.add_get("/api/history", history)
    app.router.add_get("/api/state", current)
    app.router.add_post("/api/prove", submit)
    app.router.add_get(r"/runs/{job:[0-9a-f]{24}}/{name}", download)
    for path in ("/", "/style.css", "/app.js", "/crystal.js"):
        app.router.add_get(path, asset)
    return app


if __name__ == "__main__":
    parser = prove.parser()
    parser.add_argument("--lan-ip", type=lan_ip, help="Also serve a trusted private IPv4 network")
    args = parser.parse_args()
    addresses = ["127.0.0.1"]
    if args.lan_ip:
        addresses.append(args.lan_ip)
    web.run_app(application(args), host=addresses, port=PORT, access_log=None)
