"""Справочник работодателей для студенческого ЛК."""
from .dadata_party import Directory, InvalidChoice, Unavailable
from .rules import inn_ok

DEMO = [
    {"inn": "7700000016", "name": "ООО «Агрохолдинг Пример»", "full": "Общество с ограниченной ответственностью «Агрохолдинг Пример»",
     "address": "г. Москва, ул. Тестовая, д. 1", "status": "ACTIVE"},
    {"inn": "7700000023", "name": "АО «Демо-Банк»", "full": "Акционерное общество «Демо-Банк»", "address": "г. Москва, Образцовый пер., д. 5",
     "status": "ACTIVE"},
    {"inn": "7700000030", "name": "Военный комиссариат (демо)", "full": "Военный комиссариат Тимирязевского района г. Москвы (демо-запись)",
     "address": "г. Москва, ул. Примерная, д. 10", "status": "ACTIVE"},
    {"inn": "7700000062", "name": "ООО «Закрытая Демо-Фирма»", "full": "Общество с ограниченной ответственностью «Закрытая Демо-Фирма»",
     "address": "г. Москва", "status": "LIQUIDATED"},
    {"inn": "770000006648", "name": "ИП Примеров С.В.", "full": "Индивидуальный предприниматель Примеров Сергей Викторович",
     "address": "г. Москва", "status": "ACTIVE"},
]


class Egrul:
    def __init__(self, cfg, db):
        c = cfg["egrul"]
        self.demo = cfg.get("demo") and c["provider"] == "demo"
        self.directory = Directory(c.get("dadata_token") if c["provider"] == "dadata" else "")

    async def close(self):
        await self.directory.close()

    async def search(self, q):
        if not self.demo:
            return await self.directory.search(q)
        q = q.strip().casefold()
        if len(q) < 2:
            return []
        return [dict(o, blocked=None if o["status"] == "ACTIVE" else "Деятельность прекращена")
                for o in DEMO if o["inn"].startswith(q) or q in (o["name"] + " " + o["full"]).casefold()]

    async def by_inn(self, inn, kpp="", ogrn=""):
        if not isinstance(inn, str) or not inn_ok(inn):
            raise InvalidChoice()
        if self.demo:
            return next((o.copy() for o in DEMO if o["inn"] == inn and o["status"] == "ACTIVE"), None)
        return await self.directory.resolve(inn, kpp, ogrn)
