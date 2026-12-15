"""Проверки через сессию портала и локальный имитатор DaData."""
import copy
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from lk import dadata_party
from lk.config import DEFAULTS
from lk.web import make_app
from portal_run import build_app


class AdminSettingsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "secrets" / "dadata.token"
        self.cfg = copy.deepcopy(DEFAULTS)
        self.cfg.update(data_dir=self.tmp.name, public_url="https://test.invalid/mfc/", base_path="/mfc")
        self.calls = []
        self.good = "fixture-test-"+("a"*20)
        self.other = "fixture-test-"+("b"*20)

        async def handler(request):
            self.calls.append((request.path, request.headers["Authorization"], await request.json()))
            if request.headers["Authorization"] not in ("Token "+self.good, "Token "+self.other):
                return web.json_response({}, status=403)
            return web.json_response({"suggestions": [{"data": {
                "inn": "7707083893", "kpp": "770001001", "ogrn": "1234567890123",
                "state": {"status":"ACTIVE"}, "name":{"full_with_opf":"Тест"},
                "branch_type":"MAIN"}}]})

        fake = web.Application()
        fake.router.add_post("/{method}/party", handler)
        server = TestServer(fake)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        self.enterContext(patch.object(dadata_party, "BASE", str(server.make_url("/"))))
        self.app = build_app(self.cfg)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.url = "/mfc/api/staff/dadata"

    async def login(self, role):
        user = {"person":"test", "role":role, "name":"Тест"}
        token = self.app._subapps[0]["auth"].start(user)
        return {"Cookie":"lk_s="+token, "X-LK":"1"}

    async def test_access(self):
        self.assertEqual((await self.client.get(self.url)).status, 401)
        ordinary = await self.login("staff")
        for url in (self.url, "/mfc/admin"):
            self.assertEqual((await self.client.get(url, headers=ordinary)).status, 403)
        for action in ("/check","/save"):
            response = await self.client.post(self.url+action, json={"token": self.good}, headers=ordinary)
            self.assertEqual(response.status, 403)
        admin = await self.login("admin")
        self.assertEqual((await self.client.get("/mfc/admin", headers=admin)).status, 200)
        del admin["X-LK"]
        response = await self.client.post(self.url+"/save", json={"token":self.good}, headers=admin)
        self.assertEqual(response.status, 403)
        self.assertFalse(self.calls)

    async def test_check_is_temporary(self):
        admin = await self.login("admin")
        response = await self.client.post(self.url+"/check", json={"token":self.good}, headers=admin)
        self.assertEqual(response.status, 200)
        self.assertFalse((await response.json())["configured"])
        self.assertFalse(self.path.exists())
        self.assertEqual([x[0] for x in self.calls], ["/findById/party", "/suggest/party"])
        for _, _, params in self.calls:
            self.assertEqual(params, {"query":"7707083893", "count":5})

    async def test_save_reload_and_rotate(self):
        admin = await self.login("admin")
        for token in (self.good, self.other):
            response = await self.client.post(self.url+"/save", json={"token":token}, headers=admin)
            self.assertEqual(response.status, 200)
            self.assertEqual(await response.json(), {"configured":True,"source":"cabinet"})
            self.assertEqual(self.path.read_text(encoding="ascii"), token)
            # В Windows st_mode не отражает права доступа ACL. В контейнере проверяем 0600.
            if os.name == "posix":
                self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
            result = await self.client.get("/mfc/api/orgs?q=7707083893", headers=admin)
            self.assertEqual(result.status, 200)
            self.assertEqual(self.calls[-1][1], "Token "+token)
            self.assertEqual(self.calls[-1][2]["count"], 20)
        await self.client.close()
        app = make_app(self.cfg)
        new = TestClient(TestServer(app))
        await new.start_server()
        self.addAsyncCleanup(new.close)
        response = await new.get("/api/staff/dadata", headers=admin)
        self.assertEqual(await response.json(), {"configured":True,"source":"cabinet"})
        response = await new.post("/api/staff/dadata/check", json={}, headers=admin)
        self.assertEqual(response.status, 200)
        self.assertEqual(self.calls[-1][1], "Token "+self.other)
        for record in app["db"].q("SELECT * FROM audit"):
            self.assertNotIn("fixture-test-", str(dict(record)))

    async def test_bad_key_preserves_active(self):
        admin = await self.login("admin")
        await self.client.post(self.url+"/save", json={"token":self.good}, headers=admin)
        for key in ("", "bad", "x"*32, ["test"], "z"*30+"\nheader"):
            response = await self.client.post(self.url+"/save", json={"token":key}, headers=admin)
            self.assertEqual(response.status, 422)
            self.assertNotIn("x"*32, await response.text())
        self.assertEqual(self.path.read_text(), self.good)
        response = await self.client.post(self.url+"/check", json={}, headers=admin)
        self.assertEqual(response.status, 200)
        self.assertEqual(self.calls[-1][1], "Token "+self.good)

    async def test_write_error(self):
        admin = await self.login("admin")
        with patch("lk.dadata_settings.os.replace", side_effect=OSError):
            response = await self.client.post(self.url+"/save", json={"token":self.good}, headers=admin)
        self.assertEqual(response.status, 422)
        self.assertFalse(any(self.path.parent.iterdir()))
        self.assertFalse((await (await self.client.get(self.url, headers=admin)).json())["configured"])

    async def test_role_boundaries(self):
        cfg = copy.deepcopy(self.cfg)
        cfg["portal"]["enabled"] = False
        app = make_app(cfg)
        other = TestClient(TestServer(app))
        await other.start_server()
        self.addAsyncCleanup(other.close)
        for role, status in (("admin",200), ("staff",403), ("student",403)):
            session = app["auth"].start(dict(role=role, person="A1", name="Тест"))
            result = await other.get("/api/staff/dadata", headers={"Cookie":"lk_s="+session})
            self.assertEqual(result.status, status)

    async def test_old_portal_has_no_admin_api(self):
        cfg = copy.deepcopy(self.cfg)
        cfg["portal"]["enabled"] = True
        async with TestClient(TestServer(make_app(cfg))) as client:
            self.assertEqual((await client.get("/api/staff/dadata")).status, 404)
            self.assertEqual((await client.post("/api/staff/dadata/save", headers={"X-LK":"1"})).status, 404)
