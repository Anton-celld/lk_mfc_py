"""Smoke tests for staff/admin route boundaries; no external 1C required."""
import copy
import tempfile
import unittest
from aiohttp.test_utils import TestClient, TestServer
from lk.config import DEFAULTS
from lk.web import make_app

class TestStaffPages(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        cfg = copy.deepcopy(DEFAULTS)
        cfg.update(data_dir=self.tmp.name, staff_only=True)
        self.app = make_app(cfg)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.tmp.cleanup()

    def headers(self, role):
        token = self.app["auth"].start({"person": role, "role": role, "name": role})
        return {"Cookie": "lk_s=" + token, "X-LK": "1"}

    async def test_pages(self):
        response = await self.client.get("/staff")
        self.assertEqual(response.status, 200)
        self.assertIn("Вход для сотрудников", await response.text())
        self.assertEqual((await self.client.get("/admin")).status, 401)
        self.assertEqual((await self.client.get("/admin", headers=self.headers("staff"))).status, 403)
        self.assertEqual((await self.client.get("/admin", headers=self.headers("admin"))).status, 200)
        self.assertEqual((await self.client.get("/static/staff.js")).status, 200)
        self.assertEqual((await self.client.get("/static/staff.css")).status, 200)

    async def test_role_boundaries(self):
        self.assertEqual((await self.client.get("/api/staff/orders")).status, 401)
        self.assertEqual((await self.client.get("/api/staff/orders", headers=self.headers("student"))).status, 403)
        self.assertEqual((await self.client.get("/api/staff/orders", headers=self.headers("staff"))).status, 200)
        self.assertEqual((await self.client.post("/api/staff/settings", headers=self.headers("staff"), json={"key":"limit","value":2})).status, 403)
        self.assertEqual((await self.client.post("/api/staff/settings", headers=self.headers("admin"), json={"key":"limit","value":2})).status, 200)
        self.assertEqual((await self.client.get("/api/orders", headers=self.headers("student"))).status, 403)

    async def test_portal_remains_student_only(self):
        with tempfile.TemporaryDirectory() as path:
            cfg = copy.deepcopy(DEFAULTS)
            cfg.update(data_dir=path, staff_only=True)
            cfg["portal"]["enabled"] = True
            async with TestClient(TestServer(make_app(cfg))) as client:
                self.assertEqual((await client.get("/staff")).status, 404)
                self.assertEqual((await client.get("/admin")).status, 404)
                self.assertEqual((await client.get("/api/staff/orders")).status, 404)
