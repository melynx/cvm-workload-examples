"""One bounded public SP1 job at a time. No external program uploads."""
import http.server
import os
from pathlib import Path
import signal
import subprocess
import tempfile


def prove(data, live):
    # Fresh, private directory for SP1's native runner. Keep proofs in RAM.
    with tempfile.TemporaryDirectory(dir="/runner") as scratch, tempfile.TemporaryDirectory(dir="/run") as ram:
        out = Path(ram) / "proof"
        if live:
            witness = Path(ram) / "witness"
            witness.write_bytes(data)
            args = ["cuda-live", str(witness)]
        else:
            args = ["cuda", str(int.from_bytes(data, "big"))]
        with tempfile.TemporaryFile(dir=ram) as log, subprocess.Popen(
            ["sp1-fib", *args, str(out)],
            env=dict(os.environ, TMPDIR=scratch), start_new_session=True, stdout=log, stderr=log
        ) as proc:
            try:
                if proc.wait(timeout=1200):
                    # Diagnostic output for public inputs only.
                    log.seek(max(0, log.tell() - 3072))
                    detail = log.read().decode("utf-8", "replace")
                    raise RuntimeError(f"SP1 exit {proc.returncode}: {detail}")
            finally:
                # A timeout must also stop the child CUDA server.
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        if not 0 < out.stat().st_size <= 64 << 20:
            raise ValueError("unexpected proof size")
        return out.read_bytes()


class Worker(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        self.connection.settimeout(10)
        live = self.path == "/prove/ethereum"
        length = self.headers.get("Content-Length", "")
        if not length.isdecimal() or len(length) > 8 or self.headers.get("Transfer-Encoding"):
            return self.send_error(400)
        size = int(length)
        if live:
            if not 0 < size <= 64 << 20:
                return self.send_error(400)
        elif self.path != "/prove" or size != 4:
            return self.send_error(400)
        data = self.rfile.read(size)
        if len(data) != size:
            return self.send_error(400)
        if not live:
            n = int.from_bytes(data, "big")
            if n > 1000 and n not in (21740136, 21000000):
                return self.send_error(400)
        try:
            proof = prove(data, live)
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
            message = f"{type(exc).__name__}: {exc}".encode()[:4096]
            self.send_response(502)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(message)))
            self.end_headers()
            return self.wfile.write(message)
        self.send_response(200)
        self.send_header("Content-Length", str(len(proof)))
        self.end_headers()
        self.wfile.write(proof)


if __name__ == "__main__":
    print("SP1 6.10.0 CUDA worker ready")
    http.server.HTTPServer(("0.0.0.0", 8080), Worker).serve_forever()
