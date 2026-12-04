import errno
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys

from benchmarks import MIB, fio, storage

DATA = Path("/data")
PERSIST = DATA / "persistence.bin"
INPUT = Path("/atakit-portal/unmeasured-data/payload.bin")
CPU = Path("/sys/devices/system/cpu")


def read(path):
    try:
        return path.read_text().strip()
    except (FileNotFoundError, PermissionError):
        return None


def write_access(path):
    # Opening without O_TRUNC tests write access without changing the live policy or data.
    try:
        fd = os.open(path, os.O_WRONLY)
    except OSError as exc:
        return {"denied": exc.errno in (errno.EROFS, errno.EACCES, errno.EPERM),
                "errno": errno.errorcode.get(exc.errno, str(exc.errno)), "path": str(path)}
    os.close(fd)
    return {"denied": False, "errno": None, "path": str(path)}


def telemetry():
    idle = CPU / "cpuidle"
    states = {}
    for path in sorted(CPU.glob("cpu[0-9]*/cpuidle/state[0-9]*")):
        states[str(path.relative_to(CPU))] = {k: read(path/k) for k in ("name", "disable", "usage")}
    return {"kernel": os.uname().release, "boot_id": read(Path("/proc/sys/kernel/random/boot_id")),
            "tainted": read(Path("/proc/sys/kernel/tainted")), "modules": read(Path("/proc/modules")),
            "module_versions": {m: read(Path("/sys/module")/m/"version") for m in ("nvidia", "nvidia_uvm")},
            "spectre_v2": read(CPU/"vulnerabilities/spectre_v2"),
            **{k: read(idle/k) for k in ("current_driver", "current_governor", "haltpoll_state_disable_supported")},
            "idle_states": states, "idle_write": write_access(idle/"current_governor"),
            "thp": read(Path("/sys/kernel/mm/transparent_hugepage/enabled"))}


def digest(path):
    h, length = hashlib.sha256(), 0
    with path.open("rb") as f:
        while buf := f.read(MIB):
            h.update(buf)
            length += len(buf)
    return {"bytes": length, "sha256": h.hexdigest()}


def unmeasured():
    result = {**digest(INPUT), "mode": oct(stat.S_IMODE(INPUT.stat().st_mode)),
              "write": write_access(INPUT)}
    if (result["bytes"] < 1024*MIB or result["mode"] != "0o444"
            or result["write"]["errno"] not in ("EROFS", "EACCES", "EPERM")):
        raise ValueError(result)
    return result


def persist():
    seed = os.urandom(32)
    h = hashlib.sha256()
    tmp = PERSIST.with_suffix(".pending")
    try:
        with tmp.open("wb") as out:
            for index in range(256):
                block = hashlib.shake_256(seed + bytes([index])).digest(MIB)
                out.write(block)
                h.update(block)
            out.flush()
            os.fsync(out.fileno())
        tmp.replace(PERSIST)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    fd = os.open(DATA, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    result = digest(PERSIST)
    if result != {"bytes": 256*MIB, "sha256": h.hexdigest()}:
        raise IOError("persistence file readback mismatch")
    return result


def benchmark(name):
    p = subprocess.run([sys.executable, "-B", str(Path(__file__).with_name("benchmarks.py")), name],
                       capture_output=True, timeout=120)
    if p.returncode:
        raise RuntimeError(p.stderr.decode()[-1024:])
    return json.loads(p.stdout)


class Probe(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(30)
        super().setup()

    def handle_probe(self, routes):
        handler = routes.get(self.path)
        if handler is None:
            self.send_error(404)
            return
        try:
            result = handler()
            status = 200
        except Exception as exc:
            result = {"error": str(exc)}
            status = 500
        body = json.dumps(result).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.handle_probe({"/telemetry": telemetry, "/storage": storage, "/unmeasured": unmeasured,
                           "/persist": lambda: digest(PERSIST)})

    def do_POST(self):
        self.handle_probe({"/persist": persist, "/fio": lambda: fio(DATA),
                           **{"/"+n: lambda n=n: benchmark(n) for n in ("network", "cuda", "memory")}})


if __name__ == "__main__":
    # A single HTTP worker keeps disk benchmarks and integrity runs from overlapping.
    with subprocess.Popen(["iperf3", "-s"]) as iperf, HTTPServer(("0.0.0.0", 8080), Probe) as http:
        http.timeout = 1
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        try:
            while iperf.poll() is None:
                http.handle_request()
            raise SystemExit(iperf.returncode or 1)
        finally:
            iperf.terminate()
