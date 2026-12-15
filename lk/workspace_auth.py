"""Локальная сессия МФЦ поверх существующего обмена билетами ЛК."""
import hashlib
import hmac
import os
import re
from urllib.parse import urlsplit

from aiohttp import ClientError, ClientSession, ClientTimeout

from .gateway_auth import GatewayError, recordbook_key
from .portal_sso import _secret

COOKIE = "mfc_workspace"
BINDING_COOKIE = "mfc_portal_binding"
REF = re.compile(r"[A-Za-z0-9_-]{43}")
MAC = re.compile(r"[a-f0-9]{64}")


class WorkspaceAuth:
    def __init__(self):
        self.secret = _secret()
        url = urlsplit(os.environ.get("MFC_WORKSPACE_BFF_URL", "http://keycloak-auth-service:3000"))
        if (url.scheme not in ("http", "https") or not url.hostname or url.username is not None
                or url.path not in ("", "/") or url.query or url.fragment):
            raise ValueError("MFC_WORKSPACE_BFF_URL must be an internal service origin")
        self.endpoint = url._replace(path="/internal/mfc-workspace/session").geturl()

    def _mac(self, text):
        return hmac.new(self.secret, text.encode("ascii"), hashlib.sha256).hexdigest()

    async def exchange(self, client, ticket, binding):
        reference, _, signature = ticket.partition(".")
        if (not REF.fullmatch(reference) or not MAC.fullmatch(signature)
                or not hmac.compare_digest(signature, self._mac("mfc-workspace-ticket-v1:" + reference))):
            raise GatewayError(401, "Недействительный или просроченный билет входа")
        result = await self._request(client, "redeem", reference, binding)
        cookie, ttl = result.get("cookie"), result.get("ttl")
        if not isinstance(cookie, str) or not REF.fullmatch(cookie) or type(ttl) is not int or ttl <= 0:
            raise GatewayError(503, "Не удалось создать сессию МФЦ")
        return result, cookie, ttl

    async def identity(self, client, reference, binding):
        return await self._request(client, "check", reference, binding)

    async def _request(self, client, action, reference, binding):
        if (not isinstance(reference, str) or not REF.fullmatch(reference)
                or not isinstance(binding, str) or not MAC.fullmatch(binding)):
            raise GatewayError(401, "Сессия МФЦ не найдена. Откройте МФЦ из личного кабинета")
        proof = self._mac(f"mfc-workspace-request-v1:{action}:{reference}:{binding}")
        try:
            async with client.post(self.endpoint, json=dict(action=action, reference=reference, binding=binding),
                                   headers={"Authorization": "Bearer " + proof}, allow_redirects=False) as response:
                if response.status in (401, 403):
                    raise GatewayError(401, "Сессия МФЦ истекла. Откройте МФЦ из личного кабинета")
                if response.status != 200:
                    raise GatewayError(503, "Сервис входа МФЦ сейчас недоступен")
                identity = await response.json()
        except (ClientError, TimeoutError, ValueError):
            raise GatewayError(503, "Сервис входа МФЦ сейчас недоступен") from None
        if not isinstance(identity, dict):
            raise GatewayError(503, "Некорректный ответ сервиса входа МФЦ")
        role, uid, person, identifier = (identity.get(k) for k in ("role", "user_id", "person", "identifier"))
        if (role not in ("student", "staff", "admin") or type(uid) is not int or uid <= 0
                or (role == "student" and (not isinstance(person, str) or not re.fullmatch(r"[\w.-]{1,128}", person)
                                            or not recordbook_key(identifier)))
                or (role != "student" and person != f"portal:{uid}")
                or (role == "staff" and (not isinstance(identifier, str) or not identifier.strip()))):
            raise GatewayError(503, "Некорректный ответ сервиса входа МФЦ")
        return dict(identity, name={"student": "Студент", "staff": "Сотрудник", "admin": "Администратор"}[role])


async def workspace_http(app):
    async with ClientSession(timeout=ClientTimeout(total=6), trust_env=False) as client:
        app["workspace_http"] = client
        yield
