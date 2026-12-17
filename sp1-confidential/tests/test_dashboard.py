"""Header integrity, loopback controls and the console's single active request."""
import asyncio
from pathlib import Path
from types import SimpleNamespace
import tempfile
import threading
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

from client import blocks, dashboard


class Headers(TestCase):
    def test_headers(self):
        for n in blocks.BLOCKS:
            block = blocks.load(n)
            self.assertEqual(len(blocks.header(block)), {21740136: 748, 21000000: 753}[n])
            with self.assertRaisesRegex(ValueError, "header hash"):
                blocks.header(block | {"gasUsed": "0x1"})


class Console(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        args = SimpleNamespace(host="127.0.0.1", instance="test/fixture", lan_ip="10.0.0.4", out=Path(tmp.name))
        self.client = TestClient(TestServer(dashboard.application(args)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.headers = {"Host": dashboard.ORIGIN, "Origin": "http://" + dashboard.ORIGIN}

    async def post(self, value, **headers):
        return await self.client.post("/api/prove", json=value, headers=self.headers | headers)

    async def state(self):
        return await (await self.client.get("/api/state", headers=self.headers)).json()

    async def test_no_external_or_arbitrary_jobs(self):
        job = {"block": 21740136}
        self.assertEqual((await self.post(job, Origin="https://example.org")).status, 403)
        self.assertEqual((await self.post(job, Host="example.org")).status, 403)
        for data in ({"block": 5}, {"block": True}, job | {"host": "example.org"}):
            self.assertEqual((await self.post(data)).status, 400)
        self.assertEqual((await self.state())["status"], "idle")

    async def test_one_job_and_no_files_on_error(self):
        release = threading.Event()

        def fail(args, n, out, emit):
            release.wait(3)
            raise ValueError("rejected fixture")

        with patch.object(dashboard.prove, "run", fail):
            response = await self.post({"block": 21740136})
            job = (await response.json())["id"]
            self.assertEqual((await self.post({"block": 21000000})).status, 409)
            release.set()
            for _ in range(100):
                if (await self.state())["status"] == "failed":
                    break
                await asyncio.sleep(0.01)
        self.assertEqual((await self.state())["error"], "rejected fixture")
        for name in ("proof.bin", "caller.key"):
            response = await self.client.get(f"/runs/{job}/{name}", headers=self.headers)
            self.assertEqual(response.status, 404)

    async def test_latest_progress_and_history(self):
        def replay(args, height, folder, emit):
            self.assertEqual(height, "latest")
            emit("pin", {"number": "0x196a208"})
            emit("progress", {"phase": "Reading accounts and storage"})
            emit("fetch", {"accounts": 15})
            folder.mkdir()
        with patch.object(dashboard.prove, "run", replay):
            self.assertEqual((await self.post({"block": "latest"})).status, 200)
            for _ in range(100):
                result = await self.state()
                if result["status"] != "running":
                    break
                await asyncio.sleep(0.01)
        self.assertTrue(result["latest"])
        self.assertEqual(result["status"], "verified")
        self.assertEqual(result["block"], 26649096)
        self.assertEqual([e["name"] for e in result["events"]], ["pin", "fetch"])
        self.assertNotIn("progress", result)
        records = await (await self.client.get("/api/history", headers=self.headers)).json()
        self.assertEqual(records[0]["block"], result["block"])

    async def test_lan_and_loopback(self):
        for host in ["10.0.0.4:8741", "localhost:8741", dashboard.ORIGIN]:
            self.assertEqual((await self.client.get("/api/state", headers={"Host": host})).status, 200)
        for host in ["10.0.0.5:8741", "example.com:8741"]:
            self.assertEqual((await self.client.get("/api/state", headers={"Host": host})).status, 403)
        self.assertEqual((await self.post({}, Host="10.0.0.4:8741")).status, 403)
        self.assertEqual((await self.post({}, Host="10.0.0.4:8741", Origin="http://10.0.0.4:8741")).status, 400)
        for address in ("0.0.0.0", "127.0.0.1", "192.0.2.2"):
            with self.assertRaises(ValueError):
                dashboard.lan_ip(address)
