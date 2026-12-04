#!/usr/bin/env python3
"""Fail-closed HF weight verifier and SGLang supervisor for Qwen4-35B-A3B-FP8 (Option A).

Security split:
- /opt/venv (read-only measured container image on Option-A boot disk): holds
  the SHA-256 hash-locked PyTorch cu130 + FlashInfer + TileLang + SGLang Qwen4 venv.
- /cache (small TPM-encrypted disk bound to baseimage + workload, rwx): holds
  executable JIT caches (Triton, FlashInfer, TileLang, Torch C++ extensions) and
  writable CUDA driver lib symlinks.
- /models (unencrypted persistent disk, rw only): holds public Qwen/Qwen4-35B-A3B-FP8
  weights; every boot re-verifies all 46 files against the measured model-manifest.json
  by exact byte size and streaming SHA-256 before SGLang launches in strict offline mode.
"""

from __future__ import annotations

import concurrent.futures
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request


CHUNK_BYTES = 4 * 1024 * 1024


def canonical_manifest_sha256(manifest: dict) -> str:
    canonical = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return "0x" + hashlib.sha256(canonical).hexdigest()


def sha256_file(path: Path) -> tuple[int, str]:
    h = hashlib.sha256()
    total = 0
    with path.open("rb") as f:
        while True:
            buf = f.read(CHUNK_BYTES)
            if not buf:
                break
            h.update(buf)
            total += len(buf)
    return total, h.hexdigest()


def query_gpu_info() -> dict:
    """Query GPU name, memory, and driver version via libnvidia-ml.so.1 (CDI-mounted)."""
    try:
        import ctypes

        nvml = ctypes.CDLL("libnvidia-ml.so.1")
        if nvml.nvmlInit_v2() != 0:
            return {}
        try:
            handle = ctypes.c_void_p()
            if nvml.nvmlDeviceGetHandleByIndex_v2(0, ctypes.byref(handle)) != 0:
                return {}
            name_buf = ctypes.create_string_buffer(96)
            drv_buf = ctypes.create_string_buffer(80)
            nvml.nvmlDeviceGetName(handle, name_buf, len(name_buf))
            nvml.nvmlSystemGetDriverVersion(drv_buf, len(drv_buf))

            class _Mem(ctypes.Structure):
                _fields_ = [("total", ctypes.c_ulonglong), ("free", ctypes.c_ulonglong), ("used", ctypes.c_ulonglong)]

            mem = _Mem()
            nvml.nvmlDeviceGetMemoryInfo(handle, ctypes.byref(mem))
            return {
                "name": name_buf.value.decode("utf-8", "replace"),
                "memory_total_mib": int(mem.total // (1024 * 1024)),
                "memory_used_mib": int(mem.used // (1024 * 1024)),
                "driver_version": drv_buf.value.decode("utf-8", "replace"),
            }
        finally:
            nvml.nvmlShutdown()
    except Exception:
        return {}


class RuntimeState:
    def __init__(self, manifest: dict, manifest_sha256: str) -> None:
        self._lock = threading.Lock()
        self.data = {
            "phase": "initializing",
            "model_id": manifest["model_id"],
            "served_model_name": manifest["served_model_name"],
            "precision": manifest["precision"],
            "hf_revision": manifest["hf_revision"],
            "weights_manifest_sha256": manifest_sha256,
            "file_count": manifest["file_count"],
            "total_bytes": manifest["total_bytes"],
            "downloaded_bytes": 0,
            "verified_files": 0,
            "verified_bytes": 0,
            "verified_at_unix": None,
            "runtime_ready": False,
            "sglang_ready": False,
            "gpu": query_gpu_info(),
            "error": None,
            "last_logs": [],
            "started_at_unix": int(time.time()),
        }

    def append_log(self, line: str) -> None:
        with self._lock:
            logs = self.data["last_logs"]
            logs.append(line[-500:])
            if len(logs) > 80:
                del logs[:-80]

    def update(self, **kwargs) -> None:
        with self._lock:
            self.data.update(kwargs)

    def add_progress(self, downloaded_delta: int = 0, verified_files_delta: int = 0, verified_bytes_delta: int = 0) -> None:
        with self._lock:
            self.data["downloaded_bytes"] += downloaded_delta
            self.data["verified_files"] += verified_files_delta
            self.data["verified_bytes"] += verified_bytes_delta

    def snapshot(self) -> dict:
        with self._lock:
            snap = dict(self.data)
        gpu = query_gpu_info()
        if gpu:
            snap["gpu"] = gpu
        return snap


def start_status_server(state: RuntimeState, port: int) -> ThreadingHTTPServer:
    class StatusHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:
            if self.path not in ("/status", "/health"):
                self.send_error(404)
                return
            body = json.dumps(state.snapshot()).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("0.0.0.0", port), StatusHandler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return server


def ensure_runtime_venv(lock_path: Path | None, runtime_root: Path, state: RuntimeState) -> Path:
    """Use the baked measured /opt/venv when present, or install hash-locked wheels."""
    baked = os.environ.get("BAKED_VENV_PYTHON", "").strip()
    if baked and Path(baked).is_file():
        print(f"[runtime] using baked measured SGLang venv ({baked})", flush=True)
        state.update(runtime_ready=True)
        return Path(baked)
    if lock_path is None or not lock_path.is_file():
        state.update(runtime_ready=True)
        return Path(sys.executable)

    _, lock_sha = sha256_file(lock_path)
    venv_dir = runtime_root / "venv"
    venv_python = venv_dir / "bin" / "python"
    stamp = venv_dir / ".installed-sha256"

    if venv_python.is_file() and stamp.is_file() and stamp.read_text("utf-8").strip() == lock_sha:
        print(f"[runtime] reusing verified SGLang venv ({lock_sha[:16]})", flush=True)
        state.update(runtime_ready=True)
        return venv_python

    state.update(phase="installing_runtime", runtime_ready=False)
    runtime_root.mkdir(parents=True, exist_ok=True)
    uv_cache = runtime_root / "uv-cache"
    tmp_dir = runtime_root / "tmp"
    uv_cache.mkdir(parents=True, exist_ok=True)
    tmp_dir.mkdir(parents=True, exist_ok=True)

    if venv_dir.exists():
        shutil.rmtree(venv_dir)

    env = os.environ.copy()
    env.update({"UV_CACHE_DIR": str(uv_cache), "TMPDIR": str(tmp_dir)})

    print(f"[runtime] creating venv and installing hash-locked wheels ({lock_sha[:16]})...", flush=True)
    subprocess.run(["uv", "venv", "--python", sys.executable, str(venv_dir)], env=env, check=True)
    subprocess.run(
        [
            "uv",
            "pip",
            "install",
            "--python",
            str(venv_python),
            "--require-hashes",
            "--extra-index-url",
            "https://download.pytorch.org/whl/cu130",
            "--extra-index-url",
            "https://flashinfer.ai/whl/cu130",
            "--index-strategy",
            "unsafe-best-match",
            "-r",
            str(lock_path),
        ],
        env=env,
        check=True,
    )
    shutil.rmtree(uv_cache, ignore_errors=True)
    stamp.write_text(lock_sha + "\n", encoding="utf-8")
    state.update(runtime_ready=True)
    print(f"[runtime] hash-locked SGLang venv ready ({lock_sha[:16]})", flush=True)
    return venv_python


def download_and_verify_file(
    *,
    repo: str,
    revision: str,
    entry: dict,
    model_dir: Path,
    hf_endpoint: str,
    hf_token: str | None,
    state: RuntimeState,
    max_attempts: int = 5,
) -> None:
    rel_path = entry["path"]
    if "/" in rel_path or "\\" in rel_path or rel_path in (".", ".."):
        raise ValueError(f"unsafe manifest path: {rel_path!r}")

    expected_size = int(entry["size"])
    expected_sha256 = entry["sha256"].lower()
    dest = model_dir / rel_path

    if dest.exists() and not dest.is_symlink() and dest.stat().st_size == expected_size:
        actual_size, actual_sha = sha256_file(dest)
        if actual_size == expected_size and actual_sha == expected_sha256:
            state.add_progress(downloaded_delta=expected_size)
            print(f"[weights] cached & verified: {rel_path} ({expected_size} B)", flush=True)
            return
        print(f"[weights] hash mismatch on cached {rel_path}; re-downloading", flush=True)
        dest.unlink(missing_ok=True)
    elif dest.exists() or dest.is_symlink():
        dest.unlink(missing_ok=True)

    url = f"{hf_endpoint.rstrip('/')}/{repo}/resolve/{revision}/{rel_path}"
    headers = {"User-Agent": "atakit-sglang-cvm/1.0"}
    if hf_token:
        headers["Authorization"] = f"Bearer {hf_token}"

    part = model_dir / f".{rel_path}.part"
    last_err: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        part.unlink(missing_ok=True)
        written = 0
        try:
            req = urllib.request.Request(url, headers=headers)
            h = hashlib.sha256()
            with urllib.request.urlopen(req, timeout=180) as resp, part.open("wb") as out:
                while True:
                    chunk = resp.read(CHUNK_BYTES)
                    if not chunk:
                        break
                    out.write(chunk)
                    h.update(chunk)
                    written += len(chunk)
                    state.add_progress(downloaded_delta=len(chunk))
                out.flush()
                os.fsync(out.fileno())
            actual_sha = h.hexdigest()
            if written != expected_size or actual_sha != expected_sha256:
                raise ValueError(
                    f"download integrity mismatch for {rel_path}: "
                    f"size={written}/{expected_size} sha256={actual_sha}/{expected_sha256}"
                )
            os.replace(part, dest)
            print(f"[weights] downloaded & verified: {rel_path} ({written} B)", flush=True)
            return
        except Exception as exc:
            last_err = exc
            if written:
                state.add_progress(downloaded_delta=-written)
            part.unlink(missing_ok=True)
            print(f"[weights] attempt {attempt}/{max_attempts} failed for {rel_path}: {exc}", flush=True)
            if attempt < max_attempts:
                time.sleep(min(30, 2 ** attempt))

    raise RuntimeError(f"failed to download verified file {rel_path}: {last_err}")


def verify_directory_strict(manifest: dict, model_dir: Path, state: RuntimeState) -> None:
    """Fail-closed full directory verification before SGLang loads weights."""
    expected = {e["path"]: (int(e["size"]), e["sha256"].lower()) for e in manifest["files"]}

    for child in list(model_dir.iterdir()):
        if child.is_symlink() or child.is_dir() or child.name not in expected:
            print(f"[weights] removing unexpected path in model dir: {child.name}", flush=True)
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child)
            else:
                child.unlink()

    actual_names = {c.name for c in model_dir.iterdir()}
    if actual_names != set(expected.keys()):
        missing = sorted(set(expected.keys()) - actual_names)
        extra = sorted(actual_names - set(expected.keys()))
        raise RuntimeError(f"model directory mismatch: missing={missing} extra={extra}")

    state.update(phase="verifying", verified_files=0, verified_bytes=0)
    for rel_path, (exp_size, exp_sha) in sorted(expected.items()):
        target = model_dir / rel_path
        if target.is_symlink() or not target.is_file():
            raise RuntimeError(f"invalid file type for {rel_path}")
        act_size, act_sha = sha256_file(target)
        if act_size != exp_size or act_sha != exp_sha:
            raise RuntimeError(
                f"strict verification failed for {rel_path}: "
                f"size={act_size}/{exp_size} sha256={act_sha}/{exp_sha}"
            )
        state.add_progress(verified_files_delta=1, verified_bytes_delta=act_size)

    state.update(verified_at_unix=int(time.time()))


def prepare_weights(manifest: dict, model_dir: Path, state: RuntimeState) -> None:
    model_dir.mkdir(parents=True, exist_ok=True)
    hf_endpoint = os.environ.get("HF_ENDPOINT", "https://huggingface.co")
    hf_token = os.environ.get("HF_TOKEN") or None
    workers = max(1, min(8, int(os.environ.get("DOWNLOAD_WORKERS", "4"))))

    state.update(phase="downloading", downloaded_bytes=0)
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [
            pool.submit(
                download_and_verify_file,
                repo=manifest["model_id"],
                revision=manifest["hf_revision"],
                entry=entry,
                model_dir=model_dir,
                hf_endpoint=hf_endpoint,
                hf_token=hf_token,
                state=state,
            )
            for entry in manifest["files"]
        ]
        for f in concurrent.futures.as_completed(futs):
            f.result()

    verify_directory_strict(manifest, model_dir, state)


def build_cuda_env(venv_python: Path, cache_root: Path) -> dict[str, str]:
    env = os.environ.copy()
    venv_dir = venv_python.parent.parent
    extra_bins = [str(venv_dir / "bin")]
    extra_libs = []
    cuda_home = None

    site_pkgs = list(venv_dir.glob("lib/python*/site-packages"))
    for sp in site_pkgs:
        for pat in ("nvidia/*/bin",):
            for bdir in sorted(sp.glob(pat)):
                if bdir.is_dir():
                    extra_bins.append(str(bdir))
                    if (bdir / "nvcc").is_file() and cuda_home is None:
                        cuda_home = str(bdir.parent)
        for pat in ("nvidia/*/lib", "nvidia_cutlass_dsl/cu13/lib", "torch/lib", "torchaudio/lib"):
            for ldir in sorted(sp.glob(pat)):
                if ldir.is_dir():
                    extra_libs.append(str(ldir))

    # CDI mounts libcuda.so.1 at /usr/lib/x86_64-linux-gnu/libcuda.so.1 at container start,
    # after the image's static /etc/ld.so.cache was built. Expose unversioned .so symlinks
    # for both libcuda and wheel-packaged CUDA runtime libs (e.g. libcudart.so.13 -> libcudart.so)
    # on the writable /runtime disk so Triton & FlashInfer JIT (c++ -lcudart -lcuda) link cleanly.
    cuda_drv_dir = cache_root / "cuda-driver-libs"
    cuda_drv_dir.mkdir(parents=True, exist_ok=True)
    cdi_libcuda = Path("/usr/lib/x86_64-linux-gnu/libcuda.so.1")
    if cdi_libcuda.exists():
        for link_name in ("libcuda.so.1", "libcuda.so"):
            link_path = cuda_drv_dir / link_name
            if link_path.is_symlink() or link_path.exists():
                link_path.unlink()
            link_path.symlink_to(cdi_libcuda)
        env["TRITON_LIBCUDA_PATH"] = str(cuda_drv_dir)

    for ldir_str in list(extra_libs):
        ldir = Path(ldir_str)
        # Ensure $CUDA_HOME/lib64 exists (wheels install to lib/, while flashinfer passes -L$CUDA_HOME/lib64).
        if ldir.name == "lib":
            lib64 = ldir.parent / "lib64"
            if not lib64.exists() and not lib64.is_symlink():
                try:
                    lib64.symlink_to(ldir)
                except OSError:
                    pass
        for so in ldir.glob("lib*.so.*"):
            base_so = so.name.split(".so.", 1)[0] + ".so"
            link_path = cuda_drv_dir / base_so
            if not link_path.exists() and not link_path.is_symlink():
                link_path.symlink_to(so)

    extra_libs.insert(0, str(cuda_drv_dir))
    extra_libs.insert(1, "/usr/lib/x86_64-linux-gnu")
    prev_libpath = env.get("LIBRARY_PATH", "")
    env["LIBRARY_PATH"] = ":".join([str(cuda_drv_dir)] + ([prev_libpath] if prev_libpath else []))

    env["PATH"] = ":".join(extra_bins + [env.get("PATH", "")])
    if extra_libs:
        prev_ld = env.get("LD_LIBRARY_PATH", "")
        env["LD_LIBRARY_PATH"] = ":".join(extra_libs + ([prev_ld] if prev_ld else []))
    if cuda_home:
        env["CUDA_HOME"] = cuda_home

    env.update(
        {
            "HOME": str(cache_root / "home"),
            "XDG_CACHE_HOME": str(cache_root / "xdg-cache"),
            "XDG_CONFIG_HOME": str(cache_root / "xdg-config"),
            "PYTHONDONTWRITEBYTECODE": "1",
            "HF_HUB_OFFLINE": "1",
            "TRANSFORMERS_OFFLINE": "1",
            "HF_HOME": str(cache_root / "hf"),
            "TMPDIR": str(cache_root / "tmp"),
            "TORCH_HOME": str(cache_root / "torch"),
            "TORCHINDUCTOR_CACHE_DIR": str(cache_root / "inductor"),
            "TORCH_EXTENSIONS_DIR": str(cache_root / "torch_ext"),
            "FLASHINFER_WORKSPACE_BASE": str(cache_root / "flashinfer"),
            "FLASHINFER_USE_CUDA_NORM": "1",
            "TRITON_CACHE_DIR": str(cache_root / "triton"),
            "CUDA_CACHE_PATH": str(cache_root / "cuda"),
            "NUMBA_CACHE_DIR": str(cache_root / "numba"),
        }
    )
    for d in (
        cache_root / "home",
        cache_root / "xdg-cache",
        cache_root / "xdg-config",
        cache_root / "torch",
        cache_root / "inductor",
        cache_root / "cuda",
        cache_root / "numba",
    ):
        d.mkdir(parents=True, exist_ok=True)
    return env


def build_sglang_cmd(venv_python: Path, manifest: dict, model_dir: Path, port: int) -> list[str]:
    cmd = [
        str(venv_python),
        "-m",
        "sglang.launch_server",
        "--model-path",
        str(model_dir),
        "--served-model-name",
        manifest["served_model_name"],
        "--host",
        "0.0.0.0",
        "--port",
        str(port),
        "--tp",
        "1",
        "--kv-cache-dtype",
        os.environ.get("SGLANG_KV_CACHE_DTYPE", "auto"),
        "--qsa-indexer-dtype",
        os.environ.get("SGLANG_QSA_INDEXER_DTYPE", "fp8_e4m3"),
        "--linear-attn-prefill-backend",
        os.environ.get("SGLANG_LINEAR_ATTN_PREFILL_BACKEND", "flashinfer"),
        "--linear-attn-decode-backend",
        os.environ.get("SGLANG_LINEAR_ATTN_DECODE_BACKEND", "flashinfer"),
        "--mamba-ssm-dtype",
        os.environ.get("SGLANG_MAMBA_SSM_DTYPE", "bfloat16"),
        "--mem-fraction-static",
        os.environ.get("SGLANG_MEM_FRACTION_STATIC", "0.80"),
        "--chunked-prefill-size",
        os.environ.get("SGLANG_CHUNKED_PREFILL_SIZE", "8192"),
        "--max-prefill-tokens",
        os.environ.get("SGLANG_MAX_PREFILL_TOKENS", "8192"),
        "--reasoning-parser",
        os.environ.get("SGLANG_REASONING_PARSER", "qwen4"),
        "--tool-call-parser",
        os.environ.get("SGLANG_TOOL_CALL_PARSER", "qwen4"),
        "--trust-remote-code",
    ]
    ple_offload = os.environ.get("SGLANG_PLE_OFFLOAD_EMBEDDING", "0").strip().lower()
    if ple_offload in ("1", "true", "yes"):
        cmd.append("--ple-offload-embedding")
    else:
        cmd.append("--no-ple-offload-embedding")

    if os.environ.get("SGLANG_ENABLE_MTP", "0").strip().lower() in ("1", "true", "yes"):
        cmd += [
            "--speculative-algorithm",
            "NEXTN",
            "--speculative-num-steps",
            "3",
            "--speculative-eagle-topk",
            "1",
            "--speculative-num-draft-tokens",
            "4",
        ]

    ctx_len = os.environ.get("SGLANG_CONTEXT_LENGTH", "").strip()
    if ctx_len:
        cmd += ["--context-length", ctx_len]
    return cmd


def poll_sglang_health(port: int, state: RuntimeState, stop_event: threading.Event) -> None:
    url = f"http://127.0.0.1:{port}/health"
    while not stop_event.is_set():
        try:
            with urllib.request.urlopen(url, timeout=3) as resp:
                if resp.status == 200:
                    state.update(phase="ready", sglang_ready=True)
                else:
                    state.update(sglang_ready=False)
        except Exception:
            if state.snapshot().get("phase") == "ready":
                state.update(phase="loading_gpu", sglang_ready=False)
        stop_event.wait(2.0)


def main() -> int:
    manifest_path = Path(os.environ.get("MODEL_MANIFEST_PATH", "/opt/sglang-cvm/model-manifest.json"))
    lock_env = os.environ.get("REQUIREMENTS_LOCK_PATH", "").strip()
    lock_path = Path(lock_env) if lock_env else None
    cache_storage_root = Path(
        os.environ.get("CACHE_STORAGE_ROOT")
        or os.environ.get("RUNTIME_STORAGE_ROOT")
        or "/cache"
    )
    storage_root = Path(os.environ.get("MODEL_STORAGE_ROOT", "/models"))
    sglang_port = int(os.environ.get("SGLANG_PORT", "30000"))
    status_port = int(os.environ.get("STATUS_PORT", "30001"))

    manifest = json.loads(manifest_path.read_text("utf-8"))
    manifest_sha256 = canonical_manifest_sha256(manifest)
    state = RuntimeState(manifest, manifest_sha256)
    start_status_server(state, status_port)

    # Executable JIT caches (FlashInfer, Triton, Torch C++ extensions) stay on the TPM-encrypted
    # /cache disk (mounted rwx); /models stays data-only (rw, noexec).
    cache_root = cache_storage_root / "cache"
    for sub in ("tmp", "flashinfer", "triton", "torch_ext", "hf"):
        (cache_root / sub).mkdir(parents=True, exist_ok=True)

    safe_repo = manifest["model_id"].replace("/", "--")
    model_dir = storage_root / safe_repo / manifest["hf_revision"]

    try:
        venv_python = ensure_runtime_venv(lock_path, cache_storage_root, state)
        prepare_weights(manifest, model_dir, state)
    except Exception as exc:
        state.update(phase="error", error=str(exc))
        print(f"[sglang-cvm] FATAL: {exc}", file=sys.stderr, flush=True)
        return 1

    env = build_cuda_env(venv_python, cache_root)
    cmd = build_sglang_cmd(venv_python, manifest, model_dir, sglang_port)
    print(f"[sglang] launching verified model ({manifest_sha256}): {' '.join(cmd)}", flush=True)
    state.update(phase="loading_gpu", sglang_ready=False)

    proc = subprocess.Popen(
        cmd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    stop_event = threading.Event()
    poller = threading.Thread(target=poll_sglang_health, args=(sglang_port, state, stop_event), daemon=True)
    poller.start()

    def pump_logs() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            text = line.rstrip("\r\n")
            if text:
                state.append_log(text)
            print(f"[sglang] {text}", flush=True)

    log_thread = threading.Thread(target=pump_logs, daemon=True)
    log_thread.start()

    def handle_signal(signum, _frame):
        print(f"[sglang] received signal {signum}, shutting down child", flush=True)
        stop_event.set()
        if proc.poll() is None:
            proc.terminate()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    rc = proc.wait()
    log_thread.join(timeout=5)
    stop_event.set()
    if rc != 0:
        state.update(phase="error", sglang_ready=False, error=f"sglang exited with code {rc}")
        # Keep status server alive briefly so operators/dashboard can inspect last_logs before restart.
        time.sleep(90)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
