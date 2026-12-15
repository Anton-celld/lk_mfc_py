"""Чтение доступных типов заявлений из MFC_WebStudyAdditional по коду зачётной книги."""
import re
import time
import uuid
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit

from .onec import OneCError
from .onec_soap import OneCSoap


# Справочник ТипыЗаявленийНаПредоставлениеУслуги, Ext/Predefined.xml.
# TypeUID берём у элемента в рабочей базе. GUID из Predefined.xml для этого не подходит.
_STUDY = ("СправкаПодтверждающаяОбучение", "000000001", "Справка, подтверждающая обучение")
_PREDEFINED = {
    "call": ("СправкаВызов", "000000002", "Справка-вызов"),
    "study:ecp": _STUDY,
    "study:gerb": _STUDY,
    "study:umu": _STUDY,
}


class InquiryTypeError(OneCError):
    """Не удалось однозначно выбрать разрешённый тип для этой программы."""


def valid_uid(value):
    try:
        uid = uuid.UUID(str(value).strip())
        if uid.int:
            return str(uid)
    except ValueError:
        pass
    raise InquiryTypeError("GetInquiryTypes: некорректный UUID типа заявления")


@dataclass(frozen=True)
class InquiryType:
    uid: str
    code: str
    predefined: str
    name: str


def parse_types(result):
    """Zeep обычно снимает обёртку return. Пустой XDTO может стать None."""
    if isinstance(result, Mapping) and "return" in result:
        result = result["return"]
    if isinstance(result, Mapping) and "InquiryType" in result:
        result = result["InquiryType"]
    if result is None:
        return ()
    if isinstance(result, Mapping):
        result = [result]
    if not isinstance(result, list):
        raise OneCError("GetInquiryTypes: ожидался список InquiryType")
    types = []
    for item in result:
        ref = item.get("TypeRef") if isinstance(item, Mapping) else None
        if not isinstance(ref, Mapping):
            raise OneCError("GetInquiryTypes: отсутствует InquiryType.TypeRef")
        types.append(InquiryType(
            valid_uid(ref.get("ReferenceUID")),
            str(ref.get("ReferenceId") or "").strip(),
            str(ref.get("PredefinedDataName") or "").strip(),
            str(ref.get("ReferenceName") or "").strip(),
        ))
    return tuple(types)


def _origin(wsdl):
    url = urlsplit(wsdl)
    if url.scheme not in ("https", "http") or not url.hostname or url.username is not None:
        raise ValueError("Для SOAP укажите HTTP(S) WSDL без учётных данных в URL")
    return url.scheme, url.hostname, url.port or (443 if url.scheme == "https" else 80)


class StudyAdditional(OneCSoap):
    """Отдельные WSDL, транспорт и кеш. Запись через старый сервис не предусмотрена."""

    def __init__(self, primary):
        cfg = primary["study_ad"]
        user, password = cfg.get("user"), cfg.get("password")
        origin = _origin(cfg["wsdl"])
        if bool(user) != bool(password):
            raise ValueError("Задайте вместе MFC_STUDY_AD_LOGIN и MFC_STUDY_AD_PASSWORD")
        if not user:
            if origin != _origin(primary["wsdl"]):
                raise ValueError("Для другого сервера задайте MFC_STUDY_AD_LOGIN и MFC_STUDY_AD_PASSWORD")
            user, password = primary.get("user"), primary.get("password")
        soap = primary.get("soap") or {}
        self.codes = soap.get("type_codes") or {}
        self.uids = soap.get("type_uids") or {}
        if not isinstance(self.codes, Mapping) or any(
            not isinstance(v, str) or not v.strip() for v in self.codes.values()
        ):
            raise ValueError("MFC_ONEC_TYPE_CODES: укажите непустые коды строками с ведущими нулями")
        if not isinstance(self.uids, Mapping):
            raise ValueError("MFC_ONEC_TYPE_UIDS должен быть JSON-объектом")
        if self.codes.keys() & self.uids.keys():
            raise ValueError("Для одной услуги задайте только MFC_ONEC_TYPE_CODES или MFC_ONEC_TYPE_UIDS")
        timeout = cfg.get("timeout") if cfg.get("timeout") is not None else primary.get("timeout", 20)
        if float(timeout) <= 0:
            raise ValueError("MFC_STUDY_AD_TIMEOUT должен быть положительным")
        super().__init__({"onec": {
            "wsdl": cfg["wsdl"], "user": user, "password": password,
            "timeout": timeout,
            "ca_file": primary.get("ca_file", ""),
            "soap": {"max_concurrent": soap.get("max_concurrent", 5), "operations": {
                "types": {"method": "GetInquiryTypes", "args": {"UserId": "$program"}},
            }},
        }})
        self._cache = OrderedDict()
        # Подключается веб-слоем: сопоставления администратора хранятся в БД МФЦ.
        self.settings = None

    async def types_for(self, program):
        if not isinstance(program, str) or not program.strip():
            raise OneCError("GetInquiryTypes: не выбран код зачётной книги")
        cached = self._cache.get(program)
        if cached and cached[0] > time.monotonic():
            return cached[1]
        # Не сохраняем поля форм, вложения, ошибки и пустые ответы.
        result, _ = await self._invoke("types", program=program)
        types = parse_types(result)
        if types:
            self._cache[program] = (time.monotonic() + 30, types)
            self._cache.move_to_end(program)
            if len(self._cache) > 256:
                self._cache.popitem(last=False)
        return types

    def select(self, key, types):
        """Тип выбирается только из доступных в ответе 1С для текущей зачётки."""
        overrides = self.settings.db.setting("inquiry_type_uids") if self.settings is not None else None
        if not isinstance(overrides, Mapping):
            overrides = {}
        if key in overrides and overrides[key]:
            uid = valid_uid(overrides[key])
            matches = {t.uid for t in types if t.uid == uid}
        elif key not in overrides and key in self.uids:
            uid = valid_uid(self.uids[key])
            matches = {t.uid for t in types if t.uid == uid}
        elif key not in overrides and key in self.codes:
            code = self.codes[key].strip()
            matches = {t.uid for t in types if t.code and t.code == code}
        elif key in _PREDEFINED:
            predefined, code, name = _PREDEFINED[key]
            matches = {t.uid for t in types if t.predefined == predefined}
            if not matches:
                # Для старых публикаций без PredefinedDataName: сначала код и название.
                matches = {t.uid for t in types if not t.predefined and t.code == code and t.name == name}
            if not matches:
                # В некоторых базах код другой, а название справки совпадает.
                # Сравниваем только полное название, без нечёткого поиска.
                def norm(value):
                    return " ".join(re.sub(r"[^0-9a-zа-я]+", " ", str(value).casefold().replace("ё", "е")).split())
                matches = {t.uid for t in types if (not t.predefined or t.predefined == predefined)
                           and norm(t.name) == norm(name)}
        else:
            raise InquiryTypeError(f"GetInquiryTypes: не настроено соответствие для услуги {key!r}")
        if not matches:
            raise InquiryTypeError(f"GetInquiryTypes: тип услуги {key!r} недоступен для выбранной программы")
        if len(matches) != 1:
            raise InquiryTypeError(f"GetInquiryTypes: для услуги {key!r} найдено несколько UUID")
        return matches.pop()

    async def resolve(self, program, service, kind=None, pinned=None):
        key = f"{service}:{kind}" if kind else service
        uid = self.select(key, await self.types_for(program))
        if pinned is not None and valid_uid(pinned) != uid:
            raise InquiryTypeError(f"GetInquiryTypes: изменился тип услуги {key!r}, требуется сверка")
        return uid

    def service_keys(self):
        return sorted(self.uids.keys() | self.codes.keys() | _PREDEFINED.keys())

    async def close(self):
        self._cache.clear()
        await super().close()
