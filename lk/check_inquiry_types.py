"""Диагностика каталога в контейнере МФЦ. Только чтение, без создания заявок."""
import asyncio
from getpass import getpass

from .config import load
from .onec import OneCError, make_onec
from .onec_studyadditional import InquiryTypeError


async def inspect_types(client, program):
    source = getattr(client, "inquiry_types", None)
    if source is None:
        raise OneCError("Для PortalMfc включите MFC_STUDY_AD_WSDL")
    types = await source.types_for(program)
    print("Типов заявлений в ответе 1С:", len(types))
    if not types:
        print("Проверьте код зачётной книги, состояние студента и ограничения типов заявлений.")
        return
    print("Код 1С | Предопределённое имя | Название | UUID")
    for t in types:
        print(t.code, t.predefined or "—", t.name, t.uid, sep=" | ")
    print("Сопоставления МФЦ")
    for key in source.service_keys():
        try:
            print(key, "→", source.select(key, types))
        except InquiryTypeError as exc:
            print(str(exc))


async def main():
    client = make_onec(load("portal_config.json"))
    try:
        program = getpass("Код зачётной книги (Programs[].Id, ввод скрыт): ").strip()
        await inspect_types(client, program)
    finally:
        await client.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (OneCError, ValueError) as exc:
        raise SystemExit(str(exc)) from None
