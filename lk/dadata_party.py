"""Асинхронный поиск работодателя. Данные заявлений в DaData не передаются."""
import asyncio
import re
from collections import OrderedDict
from time import monotonic

import aiohttp


BASE = "https://suggestions.dadata.ru/suggestions/api/4_1/rs/"
FIND = "findById/party"
SUGGEST = "suggest/party"
PAIR = re.compile(r"([0-9]{10})\s*[/ ]\s*([0-9]{4}[A-Z0-9]{2}[0-9]{3})")
KPP = re.compile(r"[0-9]{4}[A-Z0-9]{2}[0-9]{3}")
REJECT = {
    "LIQUIDATED": "Деятельность прекращена",
    "LIQUIDATING": "Идёт ликвидация",
    "BANKRUPT": "Банкротство",
}


class Unavailable(Exception):
    """Отказ сервиса, пропущенная настройка или некорректный ответ."""


class InvalidChoice(Exception):
    """Выбранная строка не подтверждается в справочнике."""


def parse_query(text):
    q = " ".join(text.split())
    if not 2 <= len(q) <= 300:
        return None
    pair = PAIR.fullmatch(q.upper())
    if pair:
        return FIND, {"query": pair[1], "kpp": pair[2]}
    if re.fullmatch(r"[0-9]+", q):
        if len(q) not in (10, 12, 13, 15):
            return None
        return FIND, {"query": q}
    if re.match(r"^[0-9]+\s*/", q):
        return None
    return SUGGEST, {"query": q}


def _text(value):
    return value.strip() if isinstance(value, str) else ""


def _normalize(item):
    d = item["data"]
    name = d.get("name") or {}
    inn, kpp, ogrn = (_text(d.get(k)) for k in ("inn", "kpp", "ogrn"))
    status = _text((d.get("state") or {}).get("status"))
    branch = _text(d.get("branch_type"))
    full = _text(name.get("full_with_opf"))
    short = _text(name.get("short_with_opf")) or _text(item.get("value")) or full
    blocked = REJECT.get(status)
    if status not in {"ACTIVE", "REORGANIZING"} and not blocked:
        blocked = "Не удалось подтвердить статус"
    if not full or not re.fullmatch(r"[0-9]{10}|[0-9]{12}", inn):
        blocked = "Неполные реквизиты"
    elif len(inn) == 10:
        if not KPP.fullmatch(kpp) or not re.fullmatch(r"[0-9]{13}", ogrn):
            blocked = "Не удалось подтвердить КПП или ОГРН"
    elif kpp or not re.fullmatch(r"[0-9]{15}", ogrn):
        blocked = "Не удалось подтвердить реквизиты ИП"
    return dict(inn=inn, kpp=kpp, ogrn=ogrn, name=short, full=full,
                address=_text((d.get("address") or {}).get("value")),
                status=status, branch_type=branch, blocked=blocked)


class Directory:
    """Один экземпляр на приложение. В кэше хранятся только поля для формы."""

    def __init__(self, token, *, ttl=300, capacity=256):
        self._token = _text(token)
        self._ttl = ttl
        self._capacity = capacity
        self._cache = OrderedDict()
        self._session = None
        self._revision = 0
        self._locks = [asyncio.Lock() for _ in range(32)]
        self._retry_after = 0

    @property
    def configured(self):
        return bool(self._token)

    def set_token(self, token):
        self._revision += 1
        self._cache.clear()
        self._retry_after = 0
        self._token = token

    async def probe(self, candidate=""):
        probe = Directory(candidate or self._token)
        try:
            for method in (FIND, SUGGEST):
                rows = await probe._request(method, {"query": "7707083893", "count": 5})
                if not any(row["inn"] == "7707083893" and not row["blocked"] for row in rows):
                    raise Unavailable()
        finally:
            await probe.close()

    async def close(self):
        if self._session:
            await self._session.close()
        self._cache.clear()

    async def _request(self, method, params):
        if not self._token or monotonic() < self._retry_after:
            raise Unavailable()
        if self._session is None:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=6, connect=3),
                connector=aiohttp.TCPConnector(limit=8),
                headers={"Accept": "application/json"},
            )
        revision = self._revision
        headers = {"Authorization": "Token " + self._token}
        try:
            async with self._session.post(BASE + method, json=params, headers=headers, allow_redirects=False) as resp:
                if revision == self._revision and resp.status in (401, 403, 429):
                    self._retry_after = monotonic() + 60
                if resp.status != 200:
                    raise Unavailable(resp.status)
                items = (await resp.json())["suggestions"]
                if not isinstance(items, list):
                    raise Unavailable()
                return [_normalize(row) for row in items]
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, TypeError,
                KeyError, AttributeError) as exc:
            raise Unavailable() from exc

    async def _lookup(self, method, params):
        key = (method, tuple(sorted(params.items())))
        async with self._locks[hash(key) % len(self._locks)]:
            expiry, rows = self._cache.get(key, (0, ()))
            if monotonic() < expiry:
                self._cache.move_to_end(key)
            else:
                revision = self._revision
                rows = await self._request(method, dict(params, count=20 if method == FIND else 8))
                if revision != self._revision:
                    raise Unavailable()
                ttl = self._ttl if rows else min(self._ttl, 30)
                self._cache[key] = monotonic() + ttl, rows
                self._cache.move_to_end(key)
                if len(self._cache) > self._capacity:
                    self._cache.popitem(last=False)
            return [row.copy() for row in rows]

    async def search(self, text):
        parsed = parse_query(text)
        if not parsed:
            return []
        method, params = parsed
        rows = await self._lookup(method, params)
        if method == FIND:
            key = "ogrn" if len(params["query"]) > 12 else "inn"
            rows = [r for r in rows if r[key] == params["query"]
                    and ("kpp" not in params or r["kpp"] == params["kpp"])]
        return rows

    async def resolve(self, inn, kpp="", ogrn=""):
        """Повторно сверяем выбор. В 1С сохраняем исходный набор полей ЛК."""
        if not all(isinstance(s, str) for s in (inn, kpp, ogrn)):
            raise InvalidChoice()
        if not re.fullmatch(r"[0-9]{10}|[0-9]{12}", inn):
            raise InvalidChoice()
        if kpp and (len(inn) != 10 or not KPP.fullmatch(kpp)):
            raise InvalidChoice()
        if ogrn and not re.fullmatch(r"[0-9]{13}" if len(inn) == 10 else r"[0-9]{15}", ogrn):
            raise InvalidChoice()
        params = {"query": inn if kpp else (ogrn or inn)}
        if kpp:
            params["kpp"] = kpp
        rows = await self._lookup(FIND, params)
        matches = [r for r in rows if r["inn"] == inn and (not kpp or kpp == r["kpp"])
                   and (not ogrn or ogrn == r["ogrn"])]
        if len(matches) != 1 or matches[0]["blocked"]:
            raise InvalidChoice()
        selected = matches[0]
        if len(inn) == 10 and not kpp and selected["branch_type"] != "MAIN":
            raise InvalidChoice()
        return {k: selected[k] for k in ("inn", "kpp", "ogrn", "name", "full", "address", "status")}
