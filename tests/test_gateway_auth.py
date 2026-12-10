import base64
import copy
import hashlib
import hmac
import json
import os
import tempfile
import time
import unittest
from unittest.mock import patch
from aiohttp.test_utils import TestClient, TestServer
from lk.config import DEFAULTS
from lk.gateway_auth import GatewayAuth, GatewayError, program_for_book
from portal_run import build_app

SECRET="test-only-"+ "x"*40
def signed(**changes):
    p=dict(userId=10,userRoles=["student","svc-mfc"],activeRole="student",identifierType="recordbook",identifier="TEST-1",targetService="mfc",serviceName="api-gateway",mfcPersonId="P10",exp=int(time.time())+299)
    p.update(changes)
    def b(x):return base64.urlsafe_b64encode(x).decode().rstrip("=")
    msg=b(b'{"alg":"HS256","typ":"JWT"}')+"."+b(json.dumps(p).encode())
    return msg+"."+b(hmac.new(SECRET.encode(),msg.encode(),hashlib.sha256).digest())

RULES = [
    {"active_role": "aup", "grant": "mfc-staff-access", "role": "staff", "identifier_type": "tabnum"},
    {"active_role": "service_admin", "grant": "mfc-staff-admin", "role": "admin", "identifier_type": None},
    {"active_role": "service_admin", "grant": "mfc-staff-admin", "role": "admin", "identifier_type": "tabnum"},
]
STUDENT = {"programs": [{"id": "A", "book": "№ Test-1"}, {"id": "B", "book": "TEST-2"}]}


class TestGateway(unittest.TestCase):
    def test_signed_context(self):
        with patch.dict(os.environ, {"SERVICE_TOKEN_SECRET": SECRET}):
            auth = GatewayAuth({"target_service": "mfc", "staff_rules": RULES})
            self.assertEqual(auth.identity(signed())["person"], "P10")
            self.assertEqual(auth.identity(signed(activeRole="aup",userRoles=["aup","svc-mfc","mfc-staff-access"],identifierType="tabnum",identifier="001"))["role"], "staff")
            for kind, identifier in [(None, None), ("tabnum", "001")]:
                self.assertEqual(auth.identity(signed(activeRole="service_admin",userRoles=["service_admin","svc-mfc","mfc-staff-admin"],identifierType=kind,identifier=identifier))["role"], "admin")
            for token, status in [
                (None, 401), (signed(targetService="wrong"), 401), (signed(serviceName="wrong"), 401),
                (signed(exp=1), 401), (signed(activeRole=None), 409), (signed(mfcPersonId=None), 409),
                (signed(userRoles=["student","svc-mfc","no-svc-mfc"]), 403),
                (signed(activeRole="administrator",userRoles=["administrator","svc-mfc"],identifierType=None,identifier=None), 403),
            ]:
                with self.subTest(status=status):
                    with self.assertRaises(GatewayError) as err:
                        auth.identity(token)
                    self.assertEqual(err.exception.status, status)

    def test_program_is_unique_and_keeps_leading_zeros(self):
        self.assertEqual(program_for_book(STUDENT, "TEST-1"), "A")
        self.assertEqual(program_for_book(STUDENT, "TEST-2"), "B")
        for person, book in [
            (STUDENT, "TEST-3"),
            ({"programs": STUDENT["programs"] + [{"id": "C", "book": "test-1"}]}, "TEST-1"),
            ({"programs": STUDENT["programs"] + [{"id": "A", "book": "TEST-3"}]}, "TEST-1"),
            ({"programs": [{"id": "A", "book": "001"}]}, "1"),
        ]:
            with self.assertRaises(GatewayError):
                program_for_book(person, book)


class FakeOneC:
    configured = True
    async def person(self, pid):
        return STUDENT if pid == "P10" else None
    async def requests(self, since):
        return []
    async def close(self):
        pass


class TestGatewayRoutes(unittest.IsolatedAsyncioTestCase):
    async def test_one_prefix_and_no_cross_book_access(self):
        with tempfile.TemporaryDirectory() as data_dir, patch.dict(os.environ, {"SERVICE_TOKEN_SECRET": SECRET}), patch("lk.web.make_onec", return_value=FakeOneC()):
            cfg = copy.deepcopy(DEFAULTS)
            cfg.update(data_dir=data_dir, base_path="/mfc", gateway={"enabled": True, "target_service": "mfc", "staff_rules": RULES})
            app = build_app(cfg)
            db = app._subapps[0]["db"]
            for program in ("A", "B"):
                db.x("""INSERT INTO orders(person,program,svc,title,data,status,hist,sync,created,updated)
                        VALUES('P10',?,'study','Справка','{}','work','[]','sent','2026-01-01','2026-01-01')""", (program,))
            async with TestClient(TestServer(app)) as client:
                student = {"X-Service-Token": signed()}
                employee = {"X-Service-Token": signed(activeRole="aup",userRoles=["aup","svc-mfc","mfc-staff-access"],identifierType="tabnum",identifier="001")}
                admin = {"X-Service-Token": signed(activeRole="service_admin",userRoles=["service_admin","svc-mfc","mfc-staff-admin"],identifierType=None,identifier=None)}
                self.assertEqual((await client.get("/mfc/api/orders")).status, 401)
                response = await client.get("/mfc/api/orders", headers=student)
                self.assertEqual(response.status, 200)
                self.assertEqual([o["program"] for o in (await response.json())["items"]], ["A"])
                self.assertEqual((await client.get("/mfc/api/orders/2", headers=student)).status, 403)
                self.assertEqual((await client.get("/mfc/api/orders?program=B", headers=student)).status, 403)
                self.assertEqual((await client.get("/mfc/api/orders", headers={"X-Service-Token": signed(identifier="TEST-3")})).status, 409)
                self.assertEqual((await client.get("/mfc/", headers=employee, allow_redirects=False)).headers["Location"], "./staff")
                self.assertEqual((await client.get("/mfc/staff", headers=student)).status, 403)
                self.assertEqual((await client.get("/mfc/admin", headers=employee)).status, 403)
                self.assertEqual((await client.get("/mfc/admin", headers=admin)).status, 200)
