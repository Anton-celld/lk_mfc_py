"""Локальная настройка DaData для одного экземпляра сервиса МФЦ."""
import asyncio
import os
from pathlib import Path
import re
import tempfile

from .dadata_party import Directory, Unavailable


class SettingsError(Exception):
    """Сообщение без содержимого запроса, пригодное для показа администратору."""


class DaDataSettings:
    def __init__(self, cfg, egrul):
        self.eg = egrul
        self.path = Path(cfg["data_dir"]) / "secrets" / "dadata.token"
        self.lock = asyncio.Lock()
        self.source = "server" if self.eg.directory.configured else "none"
        try:
            token = self.path.read_text(encoding="ascii").strip()
        except FileNotFoundError:
            return
        except (OSError, UnicodeError):
            self.source = "error"
            return
        if self.valid(token):
            self.activate(token)
        else:
            self.source = "error"

    @staticmethod
    def valid(token):
        return isinstance(token, str) and bool(re.fullmatch(r"[A-Za-z0-9._~-]{16,256}", token))

    def status(self):
        return {"configured": self.eg.directory.configured, "source": self.source}

    def activate(self, token):
        self.eg.directory.set_token(token)
        self.eg.demo = False
        self.source = "cabinet"

    def persist(self, token):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False) as f:
            tmp = Path(f.name)
            try:
                f.write(token.encode("ascii"))
                f.flush()
                os.fsync(f.fileno())
                f.close()
                os.replace(tmp, self.path)
            finally:
                tmp.unlink(missing_ok=True)

    async def verify(self, candidate, save):
        if not isinstance(candidate, str):
            raise SettingsError("Проверьте формат API-ключа.")
        token = candidate.strip()
        if not token and (save or not self.eg.directory.configured):
            raise SettingsError("Введите API-ключ DaData.")
        if token and not self.valid(token):
            raise SettingsError("Вставьте API-ключ без префикса Token и пробелов.")
        async with self.lock:
            try:
                # Обе операции обходят кэш и не используют сведения о студентах.
                await self.eg.directory.probe(token)
            except Unavailable as exc:
                if exc.args and exc.args[0] in (401, 403):
                    raise SettingsError("DaData отказала в доступе. Проверьте ключ и суточный лимит.") from None
                if exc.args and exc.args[0] == 429:
                    raise SettingsError("Слишком много запросов. Повторите проверку позже.") from None
                raise SettingsError("Нет ответа от DaData или не найдена контрольная организация.") from None
            if save:
                try:
                    self.persist(token)
                except OSError:
                    raise SettingsError("Проверка пройдена, но записать ключ на сервер не удалось.") from None
                self.activate(token)
        return self.status()
