"""Контракт двух WSDL и очередь. Сетевые обращения к рабочей 1С не нужны."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from lk.catalog import Settings
from lk.config import load
from lk.db import DB
from lk.onec import OneCError, OneCIndeterminate, OneCUnavailable, make_onec
from lk.onec_studyadditional import InquiryTypeError
from lk.orders import Denied, Orders


CALL = "e671ad77-f86f-4143-b3cf-f43e07135d76"
STUDY = "fb7fd2b5-87cc-4de9-9019-7bc9b2b84aa0"
CUSTOM = "74dca85e-6cc1-4c98-926a-fa7ab6caf033"
BOOK = "00001234"
PAYLOAD = {"lk_id": 42, "person": "p1", "program": BOOK, "service": "call"}
USER = {"role": "student", "person": "p1"}
FORM = {"program": BOOK, "svc": "study", "kind": "umu", "qty": 1, "email": "test@example.org"}


def item(uid=CALL, name="СправкаВызов", code="000000002", title="Справка-вызов"):
    return {"TypeRef": {"ReferenceUID": uid, "ReferenceId": code, "PredefinedDataName": name,
                        "ReferenceName": title}, "DocumentTypes": [{"TypeRef": {"ReferenceUID": CUSTOM}}]}


@pytest.fixture
def config(monkeypatch, tmp_path):
    for key, value in {
        "MFC_DATA_DIR": str(tmp_path), "MFC_ONEC_TRANSPORT": "soap", "MFC_ONEC_SOAP_CONTRACT": "portalmfc",
        "MFC_ONEC_WSDL": "https://svc.test/Prof/ws/portalmfc.1cws?wsdl",
        "MFC_STUDY_AD_WSDL": "https://svc.test/Prof/ws/studyadditional.1cws?wsdl",
        "MFC_ONEC_LOGIN": "primary", "MFC_ONEC_PASSWORD": "test", "MFC_ONEC_TYPE_UIDS": "",
        "MFC_STUDY_AD_LOGIN": "", "MFC_STUDY_AD_PASSWORD": "", "MFC_ONEC_TYPE_CODES": "",
    }.items():
        monkeypatch.setenv(key, value)
    return load(tmp_path / "unused.json")


def adapter(config):
    obj = make_onec(config)
    response = {"Error": [], "Request": {"Id": "R1", "Number": "42", "Status": "reg"}}
    portal = SimpleNamespace(
        CreateMfcRequest=AsyncMock(return_value=response), UpdateMfcRequest=AsyncMock(return_value=response),
        GetMfcRequests=AsyncMock(return_value=None),
        GetMfcPerson=AsyncMock(return_value={"Error": [], "Person": {
            "Id": "p1", "Programs": [{"Id": BOOK, "Book": "display-only", "Level": "bak"}],
        }}),
    )
    legacy = SimpleNamespace(GetInquiryTypes=AsyncMock(return_value={"InquiryType": [
        item(STUDY, "СправкаПодтверждающаяОбучение", "000000001", "Новое название"), item(),
    ]}), CreateInquiry=AsyncMock())
    obj._client = SimpleNamespace(service=portal)
    obj.inquiry_types._client = SimpleNamespace(service=legacy)
    return obj, portal, legacy


@pytest.mark.asyncio
async def test_call_and_study_use_real_program_and_correct_service(config):
    obj, portal, legacy = adapter(config)
    assert obj.inquiry_types.c["user"] == "primary"
    assert obj.inquiry_types.c["wsdl"] != obj.c["wsdl"]
    await obj.create_request(dict(PAYLOAD, TypeUID=CUSTOM))
    assert portal.CreateMfcRequest.await_args.kwargs["Request"]["TypeUID"] == CALL
    for kind in ("gerb", "umu", "ecp"):
        await obj.update_request("R1", dict(PAYLOAD, service="study", kind=kind))
        req = portal.UpdateMfcRequest.await_args.kwargs["Request"]
        assert (req["TypeUID"], req["Kind"], req["Program"]) == (STUDY, kind, BOOK)
    legacy.GetInquiryTypes.assert_awaited_once_with(UserId=BOOK)
    legacy.CreateInquiry.assert_not_called()
    assert await obj.requests() == []
    await obj.close()
    assert obj._client is None and obj.inquiry_types._client is None


@pytest.mark.asyncio
async def test_isolated_books_and_no_first_fuzzy_or_dpo_match(config):
    obj, portal, legacy = adapter(config)
    legacy.GetInquiryTypes.side_effect = [
        {"return": {"InquiryType": item(name="")}},
        {"InquiryType": [item(CUSTOM, "СправкаПодтверждающаяОбучениеДПО", "000000003")]},
        {"InquiryType": [item(name="", title="Справка-вызов (другая)")]},
        {"InquiryType": [item(), item(CUSTOM)]},
    ]
    await obj.create_request(PAYLOAD)
    for book in ("00002", "00003", "00004"):
        with pytest.raises(InquiryTypeError):
            await obj.create_request(dict(PAYLOAD, program=book))
    assert [c.kwargs["UserId"] for c in legacy.GetInquiryTypes.await_args_list] == [BOOK, "00002", "00003", "00004"]
    assert portal.CreateMfcRequest.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [None, {"InquiryType": []}, {"InquiryType": [item("bad")]},
                                      {"InquiryType": [item("0" * 32)]}, {"InquiryType": [{}]}, {"Error": []}])
async def test_bad_or_empty_catalog_never_falls_back_to_static_uid(config, response):
    config["onec"]["soap"]["type_uids"] = {"call": CALL}
    obj, portal, legacy = adapter(config)
    legacy.GetInquiryTypes.side_effect = [response, {"InquiryType": item()}]
    with pytest.raises(OneCError):
        await obj.create_request(PAYLOAD)
    portal.CreateMfcRequest.assert_not_called()
    await obj.create_request(PAYLOAD)
    assert legacy.GetInquiryTypes.await_count == 2


@pytest.mark.asyncio
async def test_explicit_mapping_and_pinned_uuid(config):
    config["onec"]["soap"].update(type_uids={"study:ecp": CUSTOM}, type_codes={"income": "0100"})
    obj, portal, legacy = adapter(config)
    legacy.GetInquiryTypes.return_value = [item(), item(CUSTOM, "", "0100", "Локальный тип")]
    await obj.create_request(dict(PAYLOAD, service="income"))
    assert portal.CreateMfcRequest.await_args.kwargs["Request"]["TypeUID"] == CUSTOM
    await obj.create_request(dict(PAYLOAD, service="study", kind="ecp"))
    assert portal.CreateMfcRequest.await_args.kwargs["Request"]["TypeUID"] == CUSTOM
    with pytest.raises(InquiryTypeError, match="изменился"):
        await obj.update_request("R1", dict(PAYLOAD, _type_uid=STUDY))
    with pytest.raises(InquiryTypeError, match="не настроено"):
        await obj.create_request(dict(PAYLOAD, service="income2"))
    portal.UpdateMfcRequest.assert_not_called()


@pytest.mark.asyncio
async def test_only_timeout_after_write_is_indeterminate(config):
    obj, portal, legacy = adapter(config)
    legacy.GetInquiryTypes.side_effect = [TimeoutError(), [item()]]
    with pytest.raises(OneCUnavailable):
        await obj.create_request(PAYLOAD)
    assert await obj.requests() == []
    portal.CreateMfcRequest.assert_not_called()
    portal.CreateMfcRequest.side_effect = TimeoutError()
    with pytest.raises(OneCIndeterminate):
        await obj.create_request(PAYLOAD)
    assert portal.CreateMfcRequest.await_count == 1


def test_config_and_credentials(config, monkeypatch, tmp_path):
    monkeypatch.setenv("MFC_STUDY_AD_WSDL", "https://other.test/studyadditional.1cws?wsdl")
    with pytest.raises(ValueError, match="другого сервера"):
        make_onec(load(tmp_path / "unused.json"))
    monkeypatch.setenv("MFC_STUDY_AD_LOGIN", "reader")
    monkeypatch.setenv("MFC_STUDY_AD_PASSWORD", "test2")
    monkeypatch.setenv("MFC_STUDY_AD_TIMEOUT", "12")
    monkeypatch.setenv("MFC_ONEC_TYPE_CODES", '{"income":"001"}')
    obj = make_onec(load(tmp_path / "unused.json"))
    assert obj.inquiry_types.c["user"] == "reader" and obj.c["user"] == "primary"
    assert obj.inquiry_types.c["timeout"] == 12
    assert obj.inquiry_types.codes["income"] == "001"
    monkeypatch.setenv("MFC_ONEC_TYPE_CODES", '{"income":1}')
    with pytest.raises(ValueError, match="строками"):
        load(tmp_path / "unused.json")


@pytest.mark.asyncio
async def test_orders_verify_owner_and_reject_unavailable_types_before_insert(config):
    obj, portal, legacy = adapter(config)
    db = DB(config["data_dir"])
    orders = Orders(config, db, Settings(db), obj, None)
    with pytest.raises(Denied):
        await orders.create(USER, dict(FORM, program="foreign"))
    legacy.GetInquiryTypes.assert_not_called()
    legacy.GetInquiryTypes.return_value = {"InquiryType": [item()]}
    with pytest.raises(Denied):
        await orders.create(USER, dict(FORM, _type_uid=CALL))
    assert db.q("SELECT id FROM orders") == []
    portal.CreateMfcRequest.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("outage", [False, True])
async def test_orders_persist_verified_uuid_and_preserve_queue(config, outage):
    obj, portal, legacy = adapter(config)
    db = DB(config["data_dir"])
    orders = Orders(config, db, Settings(db), obj, None)
    if outage:
        legacy.GetInquiryTypes.side_effect = [TimeoutError(), legacy.GetInquiryTypes.return_value]
    result = await orders.create(USER, dict(FORM, _type_uid=CUSTOM, TypeUID=CUSTOM))
    assert "_type_uid" not in result["data"]
    if outage:
        assert result["sync"] == "queued"
        portal.CreateMfcRequest.assert_not_called()
        assert await orders.sync() == (1, 0)
    persisted = orders._get(result["id"])
    assert persisted["sync"] == "sent" and persisted["data"]["_type_uid"] == STUDY
    assert portal.CreateMfcRequest.await_count == 1
    await orders.update(USER, result["id"], dict(FORM, qty=2))
    assert portal.UpdateMfcRequest.await_args.kwargs["Request"]["TypeUID"] == STUDY
    assert legacy.GetInquiryTypes.await_count == 1 + int(outage)


@pytest.mark.asyncio
async def test_manual_and_scheduled_sync_do_not_submit_twice(config):
    obj, portal, legacy = adapter(config)
    db = DB(config["data_dir"])
    orders = Orders(config, db, Settings(db), obj, None)
    started, proceed = asyncio.Event(), asyncio.Event()

    async def create(**kwargs):
        started.set()
        await proceed.wait()
        return {"Error": [], "Request": {"Id": "R1"}}

    portal.CreateMfcRequest.side_effect = create
    task = asyncio.create_task(orders.create(USER, FORM))
    try:
        await asyncio.wait_for(started.wait(), timeout=3)
        assert await orders.sync() == (0, 0)
    finally:
        proceed.set()
        await task
    assert portal.CreateMfcRequest.await_count == 1


@pytest.mark.asyncio
async def test_read_only_diagnostic(config, capsys):
    from lk.check_inquiry_types import inspect_types

    obj, portal, legacy = adapter(config)
    await inspect_types(obj, BOOK)
    output = capsys.readouterr().out
    assert "call → " + CALL in output and "study:gerb → " + STUDY in output
    assert BOOK not in output and CUSTOM not in output
    legacy.GetInquiryTypes.assert_awaited_once_with(UserId=BOOK)
    portal.CreateMfcRequest.assert_not_called()
    portal.UpdateMfcRequest.assert_not_called()


@pytest.mark.asyncio
async def test_no_cached_approval_after_expiry(config, monkeypatch):
    obj, portal, legacy = adapter(config)
    clock = SimpleNamespace(monotonic=lambda: 1)
    monkeypatch.setattr("lk.onec_studyadditional.time", clock)
    assert await obj.inquiry_types.resolve(BOOK, "call") == CALL
    clock.monotonic = lambda: 32
    legacy.GetInquiryTypes.return_value = {"InquiryType": []}
    with pytest.raises(InquiryTypeError, match="недоступен"):
        await obj.create_request(dict(PAYLOAD, _type_uid=CALL))
    portal.CreateMfcRequest.assert_not_called()
    assert legacy.GetInquiryTypes.await_count == 2
