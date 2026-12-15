"""Regression tests: 1C type picker and printable pages never bypass user/role checks."""
import copy
import tempfile
import unittest
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestClient, TestServer

from lk.config import DEFAULTS
from lk.onec_studyadditional import InquiryType, InquiryTypeError
from lk.web import make_app


CALL = "11111111-2222-4333-8444-555555555555"
STUDY = "22222222-3333-4444-8555-666666666666"


class TestInquiryAdminAndPrinting(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        cfg = copy.deepcopy(DEFAULTS)
        cfg["data_dir"] = self.tmp.name
        cfg["onec"]["transport"] = "soap"
        cfg["onec"]["wsdl"] = "https://svc.test/Prof/ws/portalmfc.1cws?wsdl"
        cfg["onec"]["soap"]["contract"] = "portalmfc"
        cfg["onec"]["study_ad"] = {"wsdl": "https://svc.test/Prof/ws/studyadditional.1cws?wsdl"}
        self.app = make_app(cfg)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        source = self.app["onec"].inquiry_types
        source.types_for = AsyncMock(return_value=(
            InquiryType(CALL, "99", "", "Справка вызов"),
            InquiryType(STUDY, "88", "", "Справка, подтверждающая обучение"),
        ))

    async def asyncTearDown(self):
        await self.client.close()
        self.tmp.cleanup()

    def headers(self, role):
        token = self.app["auth"].start({"person": role, "role": role, "name": role})
        return {"Cookie": "lk_s=" + token, "X-LK": "1"}

    async def test_admin_can_select_only_uid_returned_by_1c(self):
        source = self.app["onec"].inquiry_types
        admin = self.headers("admin")
        result = await self.client.get("/api/staff/inquiry-types?program=0000123", headers=admin)
        assert result.status == 200
        data = await result.json()
        assert len(data["items"]) == 2
        assert data["recommended"]["call"] == CALL
        assert (await self.client.get("/api/staff/inquiry-types", headers=self.headers("student"))).status == 403
        bad = await self.client.post("/api/staff/inquiry-types", headers=admin, json={
            "program": "0000123", "service": "call", "uid": "44444444-5555-4666-8777-888888888888"})
        assert bad.status == 422
        assert self.app["db"].setting("inquiry_type_uids") is None
        good = await self.client.post("/api/staff/inquiry-types", headers=admin, json={
            "program": "0000123", "service": "call", "uid": STUDY})
        assert good.status == 200
        assert source.select("call", await source.types_for("0000123")) == STUDY
        assert (await self.client.post("/api/staff/inquiry-types", headers=admin, json={
            "program": "0000123", "service": "call", "uid": ""})).status == 200
        assert source.select("call", await source.types_for("0000123")) == CALL

    async def test_print_preview_is_authenticated_and_belongs_to_student(self):
        self.app["orders"].preview = AsyncMock(return_value="<p>Проверочный бланк</p>")
        headers = self.headers("student")
        created = await self.client.post("/api/preview", headers=headers, json={"svc": "call"})
        assert created.status == 200
        url = "/" + (await created.json())["print_url"]
        printed = await self.client.get(url, headers=headers)
        assert printed.status == 200
        html = await printed.text()
        assert "Проверочный бланк" in html and "print-trigger" in html
        assert "no-store" in printed.headers["Cache-Control"]
        other = await self.client.get(url, headers=self.headers("other"))
        assert other.status == 404
        assert (await self.client.get(url)).status == 401

    async def test_saved_document_print_view(self):
        self.app["orders"].blank = AsyncMock(return_value="<p>Справка-вызов</p>")
        student = self.headers("student")
        response = await self.client.get("/api/print/orders/12", headers=student)
        assert response.status == 200
        assert "Справка-вызов" in await response.text()
        self.app["orders"].blank.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
