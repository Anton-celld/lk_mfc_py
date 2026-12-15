import copy
import hashlib
import hmac
import os
import secrets
import tempfile
import unittest
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from lk.config import DEFAULTS
from portal_run import build_app


SECRET = secrets.token_hex(32)
ORIGIN = "https://portal.example.test"
BINDING = "0" * 64


def mac(value):
    return hmac.new(SECRET.encode(), value.encode(), hashlib.sha256).hexdigest()


class OneC:
    configured = True

    async def person(self, pid):
        assert pid == "P10"
        return {"programs": [{"id": "A", "book": "TEST-1"}, {"id": "B", "book": "TEST-2"}]}

    async def requests(self, since):
        return []

    async def close(self):
        pass


class TestWorkspaceSso(unittest.IsolatedAsyncioTestCase):
    async def test_old_proxy_ticket_protocol_and_role_switch(self):
        pending = {}
        current = {}

        async def auth(request):
            payload = await request.json()
            action, ref, binding = (payload[k] for k in ("action", "reference", "binding"))
            self.assertEqual(binding, BINDING)
            self.assertEqual(request.headers["Authorization"], "Bearer " + mac(f"mfc-workspace-request-v1:{action}:{ref}:{binding}"))
            if action == "redeem":
                identity = pending.pop(ref, None)
                if identity is None:
                    return web.Response(status=401)
                cookie = secrets.token_urlsafe(32)
                current.clear()
                current[cookie] = identity
                return web.json_response(dict(identity, cookie=cookie, ttl=3600))
            identity = current.get(ref)
            return web.json_response(identity) if identity else web.Response(status=401)

        bff = web.Application()
        bff.router.add_post("/internal/mfc-workspace/session", auth)
        async with TestServer(bff) as server:
            env = {"MFC_PORTAL_SSO_SECRET": SECRET, "MFC_WORKSPACE_BFF_URL": str(server.make_url("/"))}
            with tempfile.TemporaryDirectory() as data_dir, patch.dict(os.environ, env), patch("lk.web.make_onec", return_value=OneC()):
                cfg = copy.deepcopy(DEFAULTS)
                cfg.update(data_dir=data_dir, base_path="/mfc", public_url=ORIGIN, workspace_sso=True)
                cfg["portal"]["enabled"] = True
                app = build_app(cfg)
                db = app._subapps[0]["db"]
                for program in ("A", "B"):
                    db.x("""INSERT INTO orders(person,program,svc,title,data,status,hist,sync,created,updated)
                            VALUES('P10',?,'study','Справка','{}','work','[]','sent','2026-01-01','2026-01-01')""", (program,))
                async with TestClient(TestServer(app)) as client:
                    binding_header = "mfc_portal_binding=" + BINDING

                    async def exchange(role, person, identifier):
                        ref = secrets.token_urlsafe(32)
                        pending[ref] = dict(role=role, person=person, identifier=identifier, user_id=10)
                        ticket = ref + "." + mac("mfc-workspace-ticket-v1:" + ref)
                        headers = {"Authorization": "Bearer " + ticket, "Cookie": binding_header,
                                   "Origin": ORIGIN, "X-Requested-With": "lk-chat"}
                        url = "/mfc/portal-exchange"
                        self.assertEqual((await client.post(url, headers=dict(headers, Origin="https://other.example.test"))).status, 403)
                        response = await client.post(url, json={}, headers=headers)
                        self.assertEqual(response.status, 200, await response.text())
                        self.assertEqual((await client.post(url, headers=headers)).status, 401)
                        cookie = response.cookies["mfc_workspace"]
                        self.assertTrue(cookie["secure"] and cookie["httponly"])
                        self.assertEqual(cookie["path"], "/mfc/")
                        return {"Cookie": binding_header + "; mfc_workspace=" + cookie.value}

                    self.assertEqual((await client.get("/mfc/health")).status, 200)
                    self.assertEqual((await client.get("/mfc/api/orders", headers={"X-Service-Token": "fake"})).status, 401)
                    student = await exchange("student", "P10", "TEST-1")
                    response = await client.get("/mfc/api/orders", headers=student)
                    self.assertEqual(response.status, 200)
                    self.assertEqual([o["program"] for o in (await response.json())["items"]], ["A"])
                    self.assertEqual((await client.get("/mfc/api/orders/2", headers=student)).status, 403)
                    self.assertEqual((await client.get("/mfc/api/orders?program=B", headers=student)).status, 403)
                    self.assertEqual((await client.get("/mfc/staff", headers=student)).status, 403)
                    self.assertEqual((await client.get("/mfc/portal-enter", headers=student)).status, 404)
                    endpoint = "/mfc/api/staff/dadata"
                    self.assertEqual((await client.get(endpoint, headers=student)).status, 403)
                    staff = await exchange("staff", "portal:10", "001")
                    self.assertEqual((await client.get("/mfc/", headers=staff, allow_redirects=False)).headers["Location"], "./staff")
                    self.assertEqual((await client.get("/mfc/admin", headers=staff)).status, 403)
                    self.assertEqual((await client.get("/mfc/api/orders", headers=student)).status, 401)
                    self.assertEqual((await client.get(endpoint, headers=staff)).status, 403)
                    for action in ("/check", "/save"):
                        res = await client.post(endpoint + action, json={}, headers={**staff, "X-LK":"1"})
                        self.assertEqual(res.status, 403)
                    admin = await exchange("admin", "portal:10", None)
                    self.assertEqual((await client.get("/mfc/admin", headers=admin)).status, 200)
                    self.assertEqual((await client.get(endpoint, headers=admin)).status, 200)
                    self.assertEqual((await client.get(endpoint, headers=staff)).status, 401)
                    await exchange("student", "P10", "TEST-1")
                    self.assertEqual((await client.get(endpoint, headers=admin)).status, 401)
