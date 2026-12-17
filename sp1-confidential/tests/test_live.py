"""Network-free tests for latest block pinning and upstream RSP."""
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from client import blocks, live, prove


class Live(unittest.TestCase):
    def setUp(self):
        self.block = blocks.load(21740136)

    def test_wrong_chain(self):
        with patch.object(live, "rpc", return_value="0xaa36a7"), self.assertRaisesRegex(ValueError, "mainnet"):
            live.read_block("latest")

    def test_wrong_height_or_hash(self):
        with patch.object(live, "rpc", side_effect=["0x1", self.block]), self.assertRaisesRegex(ValueError, "height"):
            live.read_block("0x42")
        with patch.object(live, "rpc", side_effect=["0x1", self.block | dict(requestsHash="0x" + "00"*32)]), \
                self.assertRaisesRegex(ValueError, "header hash"):
            live.read_block("latest")

    def test_reorganization(self):
        with patch.object(live, "read_block", return_value=dict(hash="0xchanged")) as fetch, \
                self.assertRaisesRegex(ValueError, "changed"):
            live.recheck(self.block)
        fetch.assert_called_once_with(self.block["number"])

    def test_replay_mismatch_aborts_before_attestation(self):
        process = MagicMock()
        process.stdout = io.StringIO("successfully executed block: block_number=21740136, block_hash=0xchanged\n")
        with tempfile.TemporaryDirectory() as tmp, patch.object(live, "read_block", return_value=self.block), \
                patch.object(live.subprocess, "Popen") as launch, patch.object(prove, "attest") as attest, \
                self.assertRaisesRegex(ValueError, "different block"):
            launch.return_value.__enter__.return_value = process
            prove.run(None, "latest", Path(tmp)/"output")
        attest.assert_not_called()

    def test_replay_report(self):
        def rsp(cmd, **kwargs):
            self.assertIn("--chain-id", cmd)
            self.assertEqual(cmd[cmd.index("--block-number")+1], "21740136")
            folder = Path(kwargs["cwd"])
            (folder/"input/1").mkdir(parents=True)
            (folder/"input/1/21740136.bin").write_bytes(b"witness")
            (folder/"report.csv").write_text(
                "chain_id,block_number,tx_count,gas_used,total_cycles_count\n"
                f"1,21740136,88,{int(self.block['gasUsed'], 16)},100\n")
            output = "fetching account info for address\nfetching storage value at address\n"
            output += "successfully executed block: block_hash=" + self.block["hash"] + "\n"
            output += "Execution successful executed_block_hash=" + self.block["hash"] + "\n"
            result = MagicMock()
            proc = result.__enter__.return_value
            proc.stdout = io.StringIO(output)
            proc.wait.return_value = 0
            return result
        events = {}
        with patch.object(live.subprocess, "Popen", side_effect=rsp):
            self.assertEqual(live.execute(self.block, events.__setitem__), b"witness")
        self.assertEqual(events["fetch"]["accounts"], 1)
        self.assertEqual(events["execute"]["cycles"], 100)

    def test_archive_access_error(self):
        process = MagicMock()
        process.stdout = io.StringIO("HTTP error 403: Archive requests require a personal token. secret-url\n")
        process.wait.return_value = 1
        with patch.object(live.subprocess, "Popen") as launch, self.assertRaisesRegex(ValueError, "archive access") as error:
            launch.return_value.__enter__.return_value = process
            live.execute(self.block, lambda *args: None)
        self.assertNotIn("secret-url", str(error.exception))
