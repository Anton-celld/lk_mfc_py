import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import web
from aiohttp.test_utils import TestServer, make_mocked_request

from lk import dadata_party as provider, web as lk_web
from lk.egrul import Egrul
from lk.orders import Orders
from lk.onec_portalmfc import PortalMfc
from lk.config import DEFAULTS

INN = "7700000016"
MAIN = "770001001"
BRANCH = "540602001"
OGRN = "1234567890123"


def row(kpp=MAIN, status="ACTIVE"):
    branch = kpp != MAIN
    return {"data": {"inn": INN, "ogrn": OGRN, "kpp": kpp,
                     "name": {"short_with_opf": "Тест", "full_with_opf": "Филиал Тест" if branch else "Головная Тест"},
                     "state": {"status": status}, "address": {"value": "Тестовый адрес"},
                     "branch_type": "BRANCH" if branch else "MAIN"}}


class DirectoryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.body = {"suggestions": [row(), row(BRANCH)]}
        self.calls = []
        self.code = 200

        async def handler(req):
            self.calls.append((req.path, await req.json(), req.headers.get("Authorization")))
            return web.json_response(self.body, status=self.code)

        app = web.Application()
        app.router.add_post("/{method}/party", handler)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        self.enterContext(patch.object(provider, "BASE", str(server.make_url("/"))))
        self.client = provider.Directory("test-only")
        self.addAsyncCleanup(self.client.close)

    async def test_names_and_minimal_request(self):
        rows = await self.client.search("   Тест   Москва ")
        self.assertEqual(self.calls, [("/suggest/party", {"query": "Тест Москва", "count": 8}, "Token test-only")])
        self.assertEqual(rows[1]["branch_type"], "BRANCH")

    async def test_inn_and_ogrn(self):
        for query in (INN, OGRN):
            self.assertEqual(len(await self.client.search(query)), 2)
            self.assertEqual(self.calls[-1][0], "/findById/party")
            self.assertEqual(self.calls[-1][1]["query"], query)

    async def test_kpp(self):
        for sep in ("/", " / ", " "):
            self.assertEqual([x["kpp"] for x in await self.client.search(INN+sep+BRANCH)], [BRANCH])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][1]["kpp"], BRANCH)
        selected = await self.client.resolve(INN, BRANCH, OGRN)
        self.assertEqual(selected["full"], "Филиал Тест")
        self.assertNotIn("blocked", selected)
        self.assertEqual((await self.client.resolve(INN, MAIN, OGRN))["kpp"], MAIN)

    async def test_invalid_or_ambiguous(self):
        for choice in [(INN,), (INN, "999999999"), (INN, BRANCH, "1111111111111"),
                       (INN, "bad"), ("xxxx",), (INN, [], OGRN)]:
            with self.assertRaises(provider.InvalidChoice):
                await self.client.resolve(*choice)

    async def test_repeated_kpp(self):
        self.body = {"suggestions": [row(BRANCH), row(BRANCH)]}
        with self.assertRaises(provider.InvalidChoice):
            await self.client.resolve(INN, BRANCH, OGRN)

    async def test_sole_head_legacy(self):
        self.body = {"suggestions": [row()]}
        self.assertEqual((await self.client.resolve(INN))["kpp"], MAIN)

    async def test_ip(self):
        item = row()
        item["data"].update(inn="770000006648", kpp=None, ogrn="123456789012345", branch_type=None)
        self.body = {"suggestions": [item]}
        self.assertEqual((await self.client.resolve("770000006648", "", "123456789012345"))["kpp"], "")

    async def test_blocked(self):
        self.client._ttl = 0
        for item in [row(None)] + [row(MAIN, status) for status in ("LIQUIDATED","BANKRUPT","LIQUIDATING",None)]:
            self.body = {"suggestions": [item]}
            self.assertTrue((await self.client.search(INN))[0]["blocked"])
            with self.assertRaises(provider.InvalidChoice):
                await self.client.resolve(INN, MAIN, OGRN)

    async def test_no_calls(self):
        for q in ["", "т", "123", "12345678901234", "a"*301, INN+"/54"]:
            self.assertEqual(await self.client.search(q), [])
        with self.assertRaises(provider.Unavailable):
            await provider.Directory("").search("тест")
        self.assertFalse(self.calls)

    async def test_empty_vs_errors(self):
        for self.body in [{}, None, {"suggestions": None}, {"suggestions": [{}]}]:
            with self.assertRaises(provider.Unavailable):
                await self.client.search(INN)
        self.body = {"suggestions": []}
        self.assertEqual(await self.client.search(INN), [])

    async def test_http_errors_and_cooldown(self):
        for self.code in [503, 429, 200]:
            with self.assertRaises(provider.Unavailable):
                await self.client.search(INN)
        self.assertEqual(len(self.calls), 2)

    async def test_cache(self):
        self.client._capacity = 1
        items, _ = await asyncio.gather(self.client.search(INN), self.client.search(INN))
        items[0]["name"] = "изменено"
        self.assertEqual((await self.client.search(INN))[0]["name"], "Тест")
        self.assertEqual(len(self.calls), 1)
        await self.client.search(OGRN)
        await self.client.search(INN)
        self.assertEqual(len(self.calls), 3)


class LKTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.cfg = {"demo": False, "data_dir": ".", "egrul": {"provider": "dadata", "dadata_token": "fixture"}}
        self.eg = Egrul(self.cfg, None)
        self.addAsyncCleanup(self.eg.close)
        self.eg.directory._request = AsyncMock(return_value=[provider._normalize(row()), provider._normalize(row(BRANCH))])
        st = Mock()
        st.all.return_value = {"limit": 5, "call_reasons": ["Сессия"]}
        st.for_student.return_value = [{"id": s, "t": s} for s in ["call","study"]]
        st.signer.return_value = {"pos": "Директор", "fio": "Тест"}
        self.orders = Orders(self.cfg, None, st, None, self.eg)
        self.orders.program = AsyncMock(return_value=({"fio": "Тест"}, {"id": "p", "level": "bak"}))

    async def test_both_prints_and_payload(self):
        for svc in ("study", "call"):
            p = {"program":"p", "svc":svc, "kind":"gerb", "qty":1, "reason":"Сессия",
                 "from":"2027-01-15", "to":"2027-01-25", "email":"test@example.org",
                 "inn":INN, "kpp":BRANCH, "ogrn":OGRN, "org":{"full":"Подмена"}}
            user = {"person":"test"}
            prepared = await self.orders._prepare(user, p)
            data, title, errors = prepared[-3:]
            self.assertFalse(errors)
            order = dict(id=1, person="test", program="p", svc=svc, title=title, created="2026-12-15", data=data)
            person, prog = prepared[1:3]
            html = (await self.orders.preview(user, p) if svc == "call"
                    else self.orders.render(order, person, prog))
            self.assertIn("Филиал Тест", html)
            self.assertNotIn("Подмена", html)
            out = await self.orders.payload(order)
            self.assertEqual(out["org"]["kpp"], BRANCH)
            self.assertEqual(out["org"]["full"], "Филиал Тест")
            self.assertEqual(set(out["org"]), {"inn","kpp","ogrn","address","status","name","full"})
            soap = PortalMfc(DEFAULTS)
            soap.type_uids = {"study:gerb": "8bf56cbd-a262-4b66-a5b6-f112ef934a12",
                              "call": "8bf56cbd-a262-4b66-a5b6-f112ef934a13"}
            request = await soap._create_payload(out)
            self.assertEqual(request["Org"], {"Inn":INN, "Kpp":BRANCH, "Ogrn":OGRN,
                                              "Name":"Тест", "Full":"Филиал Тест", "Address":"Тестовый адрес"})
            self.assertEqual(request["LkId"], 1)
        self.eg.directory._request.assert_awaited_once()

    async def test_not_applicable(self):
        await self.orders._prepare({"person":"test"}, {"svc":"study","kind":"ecp","inn":INN})
        self.eg.directory._request.assert_not_awaited()

    async def test_errors(self):
        req = make_mocked_request("GET","/mfc/api/orgs")
        for error, code in ((provider.Unavailable,503), (provider.InvalidChoice,422)):
            response = await lk_web.mw(req, AsyncMock(side_effect=error("fixture")))
            self.assertEqual(response.status, code)
            self.assertNotIn("fixture", response.text)

    async def test_demo_isolation(self):
        self.cfg["egrul"]["provider"] = "demo"
        with self.assertRaises(provider.Unavailable):
            await Egrul(self.cfg, None).search("демо")
        self.cfg["demo"] = True
        self.assertTrue(await Egrul(self.cfg, None).search("демо"))


if __name__ == "__main__":
    unittest.main()
