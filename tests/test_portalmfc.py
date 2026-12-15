import base64
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from lk.config import load
from lk.gateway_auth import program_for_book
from lk.onec import OneCError, OneCIndeterminate, make_onec
from lk.onec_portalmfc import PortalMfc

TYPE_UID = "8bf56cbd-a262-4b66-a5b6-f112ef934a12"


def adapter(monkeypatch, tmp_path, **operations):
    monkeypatch.setenv("MFC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("MFC_ONEC_TRANSPORT", "soap")
    monkeypatch.setenv("MFC_ONEC_WSDL", "https://example.test/Prof/ws/portalmfc.1cws?wsdl")
    monkeypatch.setenv("MFC_ONEC_SOAP_CONTRACT", "portalmfc")
    monkeypatch.setenv("MFC_ONEC_TYPE_UIDS", '{"study:ecp":"' + TYPE_UID + '"}')
    obj = make_onec(load(tmp_path / "unused.json"))
    assert isinstance(obj, PortalMfc) and obj.configured
    obj._client = SimpleNamespace(service=SimpleNamespace(**operations))
    return obj


@pytest.mark.asyncio
async def test_person_and_orders_match_xdto(monkeypatch, tmp_path):
    get_person = AsyncMock(return_value={"Error": [], "Person": {
        "Id": "PERSON", "Fio": "Тест", "Birth": date(2001, 1, 2),
        "Programs": [{"Id": "p1", "Book": "00125", "Level": "BACHELOR", "Start": date(2023, 9, 1)},
                     {"Id": "p2", "Book": "00126", "Level": "MASTER",
                      "Enroll": {"N": "10", "Date": date(2025, 9, 1)}}],
    }})
    get_orders = AsyncMock(return_value={"Error": [], "Order": [
        {"N": "10", "Date": date(2025, 9, 1), "Type": "Зачисление"},
    ]})
    obj = adapter(monkeypatch, tmp_path, GetMfcPerson=get_person, GetMfcOrders=get_orders)
    p = await obj.person("PERSON")
    get_person.assert_awaited_once_with(PersonId="PERSON")
    assert p["birth"] == "2001-01-02"
    assert p["programs"][0]["start"] == "2023-09-01"
    assert p["programs"][1]["enroll"] == {"n": "10", "date": "2025-09-01"}
    assert program_for_book(p, "00126") == "p2"
    assert await obj.prikazy("PERSON", "p2") == [{"n": "10", "date": "2025-09-01", "type": "Зачисление"}]
    get_orders.assert_awaited_once_with(PersonId="PERSON", Program="p2")


@pytest.mark.asyncio
async def test_sync_and_document(monkeypatch, tmp_path):
    get_requests = AsyncMock(return_value={"Error": [], "Request": [
        {"Id": "1", "Number": "42", "Status": "signed", "Updated": datetime(2026, 12, 10, 9, 30)},
    ]})
    document = AsyncMock(return_value={"Error": [], "Content": b"%PDF", "FileName": "test.pdf"})
    obj = adapter(monkeypatch, tmp_path, GetMfcRequests=get_requests, GetMfcDocument=document)
    result = await obj.requests("2026-12-09T10:30:00")
    get_requests.assert_awaited_once_with(Since="2026-12-09T10:30:00")
    assert result == [{"id": "1", "number": "42", "status": "signed", "comment": "", "updated": "2026-12-10T09:30:00"}]
    assert await obj.document("1") == (b"%PDF", "application/pdf")
    document.assert_awaited_once_with(Id="1")


@pytest.mark.asyncio
async def test_submission_requires_service_uid_and_valid_file(monkeypatch, tmp_path):
    create = AsyncMock(return_value={"Error": [], "Request": {"Id": "1", "Number": "42", "Status": "reg"}})
    obj = adapter(monkeypatch, tmp_path, CreateMfcRequest=create)
    payload = {"lk_id": 23, "person": "PERSON", "program": "p2", "service": "study", "kind": "ecp",
               "files": [{"name": "test.pdf", "content_base64": base64.b64encode(b"%PDF").decode()}]}
    assert (await obj.create_request(payload))["id"] == "1"
    create.assert_awaited_once_with(Request={
        "LkId": 23, "PersonId": "PERSON", "Program": "p2", "Service": "study", "Kind": "ecp",
        "TypeUID": TYPE_UID, "Files": [{"Name": "test.pdf", "Content": b"%PDF"}],
    })
    create.reset_mock()
    with pytest.raises(OneCError, match="TypeUID"):
        await obj.create_request(dict(payload, service="unknown"))
    with pytest.raises(OneCError, match="base64"):
        await obj.create_request(dict(payload, files=[{"name": "test.pdf", "content_base64": "%%%"}]))
    create.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [TimeoutError("response lost"), {"Error": [], "Request": None}])
async def test_indeterminate_create_is_not_a_retryable_queue_failure(monkeypatch, tmp_path, response):
    create = AsyncMock(side_effect=response) if isinstance(response, Exception) else AsyncMock(return_value=response)
    obj = adapter(monkeypatch, tmp_path, CreateMfcRequest=create)
    with pytest.raises(OneCIndeterminate, match="сверка"):
        await obj.create_request({"lk_id": 23, "person": "PERSON", "program": "p2", "service": "study", "kind": "ecp"})
    assert create.await_count == 1


@pytest.mark.asyncio
async def test_logs_can_include_error_code_but_not_person_data(monkeypatch, tmp_path):
    refused = AsyncMock(return_value={"Error": [{"Code": 3, "Description": "личные данные"}]})
    obj = adapter(monkeypatch, tmp_path, GetMfcPerson=refused)
    with pytest.raises(OneCError, match="ошибка 1С 3") as exc:
        await obj.person("PERSON")
    assert "личные данные" not in str(exc.value)


def test_bad_type_uid_table_is_rejected(monkeypatch, tmp_path):
    monkeypatch.setenv("MFC_ONEC_TYPE_UIDS", "[]")
    with pytest.raises(ValueError, match="MFC_ONEC_TYPE_UIDS"):
        load(tmp_path / "unused.json")
