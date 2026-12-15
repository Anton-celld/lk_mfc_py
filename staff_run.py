"""Отдельный кабинет сотрудников. Не заменяет portal_run.py."""
import argparse
import logging
from pathlib import Path
from aiohttp import web
from lk.config import load
from portal_run import build_app

def main():
    parser = argparse.ArgumentParser(description="Внутренний кабинет сотрудников МФЦ")
    parser.add_argument("--config", required=True, help="Отдельный файл конфигурации")
    args = parser.parse_args()
    if not Path(args.config).is_file():
        parser.error("Конфигурационный файл не найден")
    cfg = load(args.config)
    cfg.setdefault("portal", {})["enabled"] = False
    cfg["staff_only"] = True
    cfg["demo"] = False
    if not cfg.get("public_url", "").startswith("https://") and cfg["host"] not in ("127.0.0.1", "::1", "localhost"):
        parser.error("Без HTTPS разрешён только loopback")
    logging.basicConfig(level=logging.INFO)
    web.run_app(build_app(cfg), host=cfg["host"], port=cfg["port"], access_log=None)

if __name__ == "__main__":
    main()
