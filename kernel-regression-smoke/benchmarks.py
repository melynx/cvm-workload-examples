import ctypes as ct
import hashlib
import json
import mmap
import multiprocessing as mp
import os
from pathlib import Path
import socket
import struct
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor

MIB = 1024**2


def network():
    """Send a file over TCP, splice the received bytes through a pipe to TCP."""
    size = 8 * MIB
    payload = hashlib.shake_256(b"TCP regression").digest(size)
    expected = hashlib.sha256(payload).hexdigest()
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(2)
        address = listener.getsockname()
        with socket.create_connection(address) as src, listener.accept()[0] as relay_in, \
                socket.create_connection(address) as relay_out, listener.accept()[0] as dst:
            for sock in (src, relay_in, relay_out, dst):
                # sendfile and splice use the file descriptors directly.
                timeout = struct.pack("@ll", 30, 0)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVTIMEO, timeout)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDTIMEO, timeout)
            def send():
                with os.fdopen(os.memfd_create("sendfile"), "wb") as f:
                    f.write(payload)
                    f.flush()
                    offset = 0
                    while offset < size:
                        n = os.sendfile(src.fileno(), f.fileno(), offset, size - offset)
                        if not n:
                            raise IOError("short sendfile")
                        offset += n
                src.shutdown(socket.SHUT_WR)

            def relay():
                rd, wr = os.pipe()
                try:
                    while count := os.splice(relay_in.fileno(), wr, 65536):
                        while count:
                            n = os.splice(rd, relay_out.fileno(), count)
                            if not n:
                                raise IOError("short splice")
                            count -= n
                finally:
                    os.close(rd)
                    os.close(wr)
                    relay_out.shutdown(socket.SHUT_WR)

            with ThreadPoolExecutor(2) as pool:
                sender, forwarder = pool.submit(send), pool.submit(relay)
                digest, total = hashlib.sha256(), 0
                while buf := dst.recv(65536):
                    digest.update(buf)
                    total += len(buf)
                sender.result()
                forwarder.result()
    if total != size or digest.hexdigest() != expected:
        raise IOError("TCP length or SHA-256 mismatch")
    return {"bytes": total, "sha256": expected}


def memory_worker(index, barrier):
    page = mmap.PAGESIZE
    pages = 2048
    for cycle in range(4):
        with mmap.mmap(-1, page * pages, flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS) as buf:
            for i in range(pages):
                word = bytes([index, cycle]) + i.to_bytes(2, "little")
                buf[i*page:(i+1)*page] = word * (page // len(word))
            barrier.wait(timeout=30)
            for i in range(pages):
                expected = bytes([index, cycle]) + i.to_bytes(2, "little")
                if buf[i*page:(i+1)*page] != expected * (page // len(expected)):
                    raise ValueError(f"worker {index} round {cycle} page {i}")
            barrier.wait(timeout=30)


def memory():
    ctx = mp.get_context("spawn")
    barrier = ctx.Barrier(4)
    workers = [ctx.Process(target=memory_worker, args=(i, barrier)) for i in range(4)]
    deadline = time.monotonic() + 60
    try:
        for p in workers:
            p.start()
        for p in workers:
            p.join(max(0, deadline - time.monotonic()))
            if p.exitcode != 0:
                raise RuntimeError(f"memory worker {p.pid} exit {p.exitcode}")
    finally:
        for p in workers:
            if p.is_alive():
                p.kill()
                p.join()
    return {"workers": 4, "rounds": 4, "pages_per_worker_per_round": 2048,
            "page_bytes": mmap.PAGESIZE, "mismatches": 0}


def storage():
    devices = {}
    for node in sorted(Path("/sys/block").glob("*")):
        if node.name.startswith(("loop", "ram")):
            continue
        info = {"slaves": sorted(p.name for p in (node / "slaves").glob("*"))}
        for field in ("queue/scheduler", "dm/name", "dm/uuid", "md/level", "md/raid_disks"):
            try:
                info[field] = (node / field).read_text().strip()
            except (FileNotFoundError, PermissionError):
                pass
        devices[node.name] = info
    return {"devices": devices, "mdstat": Path("/proc/mdstat").read_text()
            if Path("/proc/mdstat").exists() else None,
            "data_mount": [line for line in Path("/proc/self/mountinfo").read_text().splitlines()
                           if line.split()[4] == "/data"]}


def fio(directory):
    path = directory / "fio-test.bin"
    jobs = []
    for rw, bs, depth, count in (("write", "1M", 16, 1), ("read", "1M", 16, 1),
                                 ("randread", "4k", 32, 4), ("randwrite", "4k", 32, 4),
                                 ("write", "4k", 1, 1)):
        durable = bs == "4k" and rw == "write"
        args = ["fio", "--output-format=json", "--name=" + ("fdatasync" if durable else rw),
                "--filename=" + str(path), "--rw=" + rw, "--bs=" + bs, "--direct=1",
                "--ioengine=" + ("psync" if durable else "libaio"), f"--iodepth={depth}",
                f"--numjobs={count}", f"--size={512 // count}M", f"--offset_increment={512 // count}M",
                "--group_reporting", "--randrepeat=1", "--percentile_list=99"]
        # Fill every measured range first. Later jobs use the same initialized file.
        if jobs:
            args += ["--time_based", "--runtime=15", "--ramp_time=2"]
        if durable:
            args += ["--fdatasync=1"]
        proc = subprocess.run(args, capture_output=True, timeout=180)
        if proc.returncode:
            raise IOError(f"fio {rw} exit {proc.returncode}: {proc.stderr.decode()[-400:]}")
        report = json.loads(proc.stdout)
        job, = report["jobs"]
        io = job["read" if "read" in rw else "write"]
        if job["error"] or io["io_bytes"] == 0:
            raise IOError(f"fio job failed: {job['jobname']}, error {job['error']}")
        jobs.append({"name": job["jobname"], "fio_version": report["fio version"],
                     "options": job["job options"], "io_bytes": io["io_bytes"],
                     "runtime_ms": io["runtime"], "MiB_s": io["bw_bytes"] / MIB,
                     "iops": io["iops"], "completion_p99_ms": io["clat_ns"]["percentile"]["99.000000"] / 1e6,
                     "fdatasync_p99_ms": job["sync"]["lat_ns"]["percentile"]["99.000000"] / 1e6
                     if durable else None, "error": job["error"]})
    return {"jobs": jobs, **storage()}


def cuda():
    """Use the driver library mounted by the GPU grant. The caller is a short-lived process."""
    driver = ct.CDLL("libcuda.so.1")
    def call(name, *args):
        rc = getattr(driver, name)(*args)
        if rc:
            raise RuntimeError(f"{name} returned CUDA error {rc}")
    dev, ctx, gpu = ct.c_int(), ct.c_void_p(), ct.c_uint64()
    call("cuInit", 0)
    call("cuDeviceGet", ct.byref(dev), 0)
    call("cuDevicePrimaryCtxRetain", ct.byref(ctx), dev)
    call("cuCtxSetCurrent", ctx)
    n = ct.c_size_t(8*MIB)
    src, dst = ct.c_void_p(), ct.c_void_p()
    call("cuMemAlloc_v2", ct.byref(gpu), n)
    for addr in (src, dst):
        call("cuMemHostAlloc", ct.byref(addr), n, 0)
    payload = hashlib.shake_256(b"cuda").digest(n.value)
    ct.memmove(src, payload, n.value)
    result = {}
    for label, func, args in (("H2D", "cuMemcpyHtoD_v2", (gpu, src)),
                              ("D2H", "cuMemcpyDtoH_v2", (dst, gpu))):
        start = time.monotonic()
        for _ in range(64):
            call(func, *args, n)
        call("cuCtxSynchronize")
        result[label + "_MiB_s"] = 64 * n.value / MIB / (time.monotonic() - start)
    readback = ct.string_at(dst, n.value)
    if readback != payload:
        raise IOError("CUDA readback mismatch")
    for addr in (src, dst):
        call("cuMemFreeHost", addr)
    call("cuMemFree_v2", gpu)
    call("cuDevicePrimaryCtxRelease_v2", dev)
    return {**result, "bytes_per_direction": 64 * n.value,
            "readback_bytes": len(readback), "readback_sha256": hashlib.sha256(readback).hexdigest()}


if __name__ == "__main__":
    import sys
    print(json.dumps({"cuda": cuda, "network": network, "memory": memory}[sys.argv[1]]()))
