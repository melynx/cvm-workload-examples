"""Public Ethereum mainnet input for the pinned upstream RSP executable."""
import csv
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import urllib.request

if __package__:
    from . import blocks
else:
    import blocks

RSP = Path(__file__).resolve().parents[1] / ".runtime" / "rsp"
LIMIT = 64 << 20


def rpc(method, params):
    # Keep provider credentials out of the process list, logs, and browser.
    payload = json.dumps(dict(jsonrpc="2.0", id=1, method=method, params=params)).encode()
    try:
        req = urllib.request.Request(os.environ["RPC_1"], payload, {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=25) as response:
            result = json.loads(response.read(4 << 20))["result"]
            if result is None:
                raise ValueError()
            return result
    except (OSError, ValueError, KeyError, TypeError):
        raise ValueError(f"Ethereum RPC failed during {method}. Check RPC_1 and provider limits.") from None


def read_block(tag):
    if rpc("eth_chainId", []) != "0x1":
        raise ValueError("Expected Ethereum mainnet on RPC_1.")
    block = rpc("eth_getBlockByNumber", [tag, False])
    height = int(block["number"], 16)
    if tag != "latest" and height != int(tag, 16):
        raise ValueError("Ethereum RPC returned the wrong height.")
    blocks.validate_hash(block)
    block["transactionCount"] = len(block.pop("transactions"))
    return block


def recheck(block):
    if read_block(block["number"])["hash"] != block["hash"]:
        raise ValueError("The mainnet block changed at this height. Start a new proof.")


def execute(block, emit):
    height = int(block["number"], 16)
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        # The non-arena RSP cache contains exactly the one input used by SP1Stdin.write_vec.
        witness = folder / "input" / "1" / f"{height}.bin"
        cmd = [str(RSP), "--chain-id", "1", "--block-number", str(height),
               "--cache-dir", tmp, "--report-path", str(folder / "report.csv")]
        env = dict(os.environ, SP1_PROVER="cpu", NO_COLOR="1", RUST_LOG="info,rsp_rpc_db=debug")
        accounts = slots = 0
        phase = "Starting upstream RSP"
        updated = 0
        archive_required = False
        matched = False
        sent = False
        with subprocess.Popen(cmd, env=env, cwd=tmp, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, errors="replace") as proc:
            timeout = threading.Timer(3600, proc.kill)
            timeout.start()
            try:
                for line in proc.stdout:
                    # Do not expose raw RPC errors. They may include an authenticated URL.
                    if "archive requests require" in line.lower():
                        archive_required = True
                    previous = phase
                    if "fetching account info for address" in line:
                        phase = "Reading accounts and storage"
                        accounts += 1
                    if "fetching storage value at address" in line:
                        slots += 1
                    if "fetching storage proofs" in line:
                        phase = "Collecting state proofs"
                    if "verifying the state root" in line:
                        phase = "Checking state root"
                    if "successfully executed block:" in line:
                        if block["hash"] not in line:
                            raise ValueError("RSP executed a different block. Start a new proof.")
                        emit("fetch", dict(accounts=accounts, slots=slots, stateRoot=block["stateRoot"]))
                        sent = True
                        phase = "Local SP1 replay"
                    if "Execution successful" in line and block["hash"] in line:
                        matched = True
                    if not sent and (phase != previous or time.monotonic() - updated >= 1):
                        updated = time.monotonic()
                        emit("progress", dict(phase=phase, accounts=accounts, slots=slots))
                code = proc.wait()
                if code != 0 and archive_required:
                    raise ValueError("The Ethereum provider requires archive access for this block. "
                                     "The chain advanced during preparation. Set RPC_1 on the dashboard host "
                                     "to a node with historical state and eth_getProof, then restart the client.")
                if not timeout.is_alive():
                    raise ValueError("RSP exceeded the one-hour time limit.")
                if sent and (code != 0 or not matched):
                    raise ValueError("SP1 replay did not confirm the pinned block hash.")
                if code != 0 or not sent:
                    raise ValueError(f"RSP failed during {phase.lower()}. Check mainnet RPC access, "
                                     "eth_getProof support and provider limits.")
            finally:
                timeout.cancel()
                if proc.poll() is None:
                    proc.kill()
        if not 0 < witness.stat().st_size <= LIMIT:
            raise ValueError("RSP witness must fit in 64 MiB.")
        data = witness.read_bytes()
        with (folder / "report.csv").open() as report:
            row, = csv.DictReader(report)
        if (int(row["chain_id"]), int(row["block_number"]), int(row["tx_count"]), int(row["gas_used"])) != (
                1, height, block["transactionCount"], int(block["gasUsed"], 16)):
            raise ValueError("The RSP execution report differs from the pinned block.")
        emit("execute", dict(cycles=int(row["total_cycles_count"]), bytes=len(data),
                             witness=hashlib.sha256(data).hexdigest(), hash=block["hash"]))
        return data
